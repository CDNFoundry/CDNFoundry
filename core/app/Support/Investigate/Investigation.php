<?php

namespace App\Support\Investigate;

use App\Exceptions\AnalyticsUnavailableException;
use App\Models\AuditLog;
use App\Models\ClientReputation as ReputationRow;
use App\Models\Domain;
use App\Models\IpList;
use App\Models\SecurityRule;
use App\Models\User;
use App\Support\AnalyticsStore;
use App\Support\GeoIpClassifier;
use App\Support\IpListData;
use App\Support\PlatformSettings;
use App\Support\RawRequestRows;
use App\Support\SecurityRuleData;
use App\Support\ThreatLists\ThreatLists;
use Carbon\CarbonImmutable;
use Illuminate\Http\Exceptions\ThrottleRequestsException;
use Illuminate\Support\Facades\RateLimiter;

/**
 * One report about one subject, from the platform's own data: stored request events, firewall rules, IP lists and the
 * shadow client reputation. It reads a bounded window, changes nothing and contacts nothing outside the platform.
 */
final class Investigation
{
    public const WINDOWS = ['1h' => 'Last hour', '24h' => 'Last 24 hours', '7d' => 'Last 7 days'];

    private const WINDOW_SECONDS = ['1h' => 3600, '24h' => 86400, '7d' => 7 * 86400];

    /** IP list entries and firewall rules one report compares; what is left over is reported as not checked. */
    private const MAXIMUM_LIST_ENTRIES = 100000;

    private const MAXIMUM_RULES = 2000;

    private const MATCHES_LISTED = 20;

    public function __construct(private readonly PlatformSettings $settings, private readonly AnalyticsStore $store, private readonly GeoIpClassifier $geo) {}

    /** Why a report covers less time than was asked for, said to the reader as it is. */
    public const SHORTENED = 'A search of all domains for a network or an AS number covers at most the last 24 hours, because a longer one can run past the query time limit.';

    /**
     * The range a report reads. A network or AS number searched over every domain matches too much to read a week of it
     * within the limits, so it is cut to a day. A single address, a request ID and anything read within domains keep a week.
     *
     * @return array{0: string, 1: ?string} the window, and why it is shorter than asked
     */
    public static function window(Subject $subject, bool $allDomains, ?string $asked): array
    {
        $window = isset(self::WINDOW_SECONDS[$asked]) ? $asked : self::defaultWindow($subject);
        if ($window === '7d' && $allDomains && ($subject->type === 'network' || $subject->type === 'asn')) {
            return ['24h', self::SHORTENED];
        }

        return [$window, null];
    }

    public static function enabled(): bool
    {
        return app(PlatformSettings::class)->valueOrDefault('investigate', 'enabled') === true;
    }

    public static function requireEnabled(): void
    {
        abort_unless(self::enabled(), 403, 'Investigate is turned off by the administrator.');
    }

    public static function defaultWindow(Subject $subject): string
    {
        return $subject->type === 'request' ? '7d' : '24h';
    }

    /** @return array<string, mixed> */
    public function report(User $user, Subject $asked, ?string $window = null, ?string $ipAddress = null): array
    {
        self::requireEnabled();
        $this->throttle($user);
        $viewer = new Viewer($user);
        // A viewer of masked logs searches the masked network, never one address of it.
        $subject = $viewer->platform ? $asked : $asked->masked();
        [$window, $shortened] = self::window($subject, $viewer->platform, $window);
        if ($viewer->platform && $subject->narrowerThanMask()) {
            AuditLog::record($user, 'investigate.address_searched', null, ['value' => $subject->value, 'window' => $window], $ipAddress);
        }
        $to = CarbonImmutable::now('UTC')->addSecond();
        $range = ['from' => $to->subSeconds(self::WINDOW_SECONDS[$window] + 1), 'to' => $to];

        // A domain or URL is read in the one domain that serves it; without one there is nothing of the viewer's to read.
        $domain = $subject->host === null ? null : $viewer->domainFor($subject->host);
        $readable = $subject->host === null || $domain !== null;
        $scope = $domain ?? ($readable ? $viewer->scope() : []);

        return [
            'subject' => [
                'type' => $subject->type, 'value' => $subject->value, 'label' => Subject::LABELS[$subject->type],
                'widened_from' => $subject->value === $asked->value ? null : $asked->value,
            ],
            'window' => $window, 'window_note' => $shortened, 'from' => $range['from']->toIso8601String(), 'to' => $range['to']->toIso8601String(),
            'address' => $subject->isNetwork() ? $this->location($subject) : null,
            'domain' => $subject->host === null ? null : ($domain === null ? null : ['id' => (int) $domain->getKey(), 'name' => $domain->name, 'hostname' => $subject->host]),
            ...$this->traffic($scope, $range, $subject, $readable),
            'ip_lists' => $subject->isNetwork() ? $this->ipLists($viewer, $subject) : ($subject->type === 'domain' && $domain !== null ? $this->ownLists($domain) : null),
            'rules' => $this->rules($viewer, $subject, $domain),
            'reputation' => $viewer->platform && $subject->isNetwork() ? $this->reputation($subject) : null,
            'threat_lists' => ThreatLists::matches($subject),
        ];
    }

    private function throttle(User $user): void
    {
        $key = "investigate:{$user->getKey()}";
        $limit = (int) $this->settings->valueOrDefault('investigate', 'searches_per_minute');
        if (RateLimiter::tooManyAttempts($key, $limit)) {
            throw new ThrottleRequestsException('Too many searches. Try again in '.RateLimiter::availableIn($key).' seconds.', null, ['Retry-After' => RateLimiter::availableIn($key)]);
        }
        RateLimiter::hit($key, 60);
    }

    /** @return array{country: ?string, continent: ?string, asn: ?int} */
    private function location(Subject $subject): array
    {
        $address = explode('/', $subject->value)[0];
        $located = $this->geo->classify($address);

        return ['country' => $located['country'], 'continent' => $located['continent'], 'asn' => $this->geo->asn($address)];
    }

    /**
     * The parts that come from stored events. Each says on its own whether it could be read.
     *
     * @param  Domain|array<int, Domain>|null  $scope
     * @return array<string, mixed>
     */
    private function traffic(Domain|array|null $scope, array $range, Subject $subject, bool $readable): array
    {
        if (! $readable || $scope === []) {
            $none = ['state' => 'none'];

            return ['traffic' => $none, 'decisions' => $none, 'requests' => $none, 'dns' => $none, 'sampled' => false];
        }
        $store = $this->store->withinWidgetBudget();
        $part = function (callable $read): array {
            try {
                return ['state' => 'ok', ...$read()];
            } catch (AnalyticsUnavailableException) {
                return ['state' => 'unavailable'];
            }
        };
        $traffic = $part(function () use ($store, $scope, $range, $subject): array {
            $columns = ['domains' => 'domain_id', 'countries' => 'country', 'asns' => 'asn', 'paths' => 'path', 'addresses' => 'client_ip'];
            // A breakdown of the subject's own value would only repeat it.
            $asked = array_values(array_filter($columns, fn (string $column): bool => ! match ($column) {
                'domain_id' => $scope instanceof Domain,
                'asn' => $subject->type === 'asn',
                'path' => $subject->type === 'url',
                'client_ip' => $subject->isNetwork(),
                default => false,
            }));
            ['totals' => $totals, 'breakdowns' => $breakdowns] = $store->subjectTraffic($scope, $range, $subject, $asked);
            $result = ['totals' => $totals];
            foreach ($columns as $name => $column) {
                $result[$name] = $breakdowns[$column] ?? [];
            }
            $names = $this->domainNames(array_column($result['domains'], 'value'));
            $result['domains'] = array_map(fn (array $row): array => ['domain_id' => (int) $row['value'], 'name' => $names[(int) $row['value']] ?? 'Removed domain', 'requests' => $row['requests'], 'blocked' => $row['blocked']], $result['domains']);

            return $result;
        });
        $decisions = $part(fn (): array => ['items' => $this->describeDecisions($store->subjectDecisions($scope, $range, $subject))]);
        $requests = $part(function () use ($store, $scope, $range, $subject): array {
            $items = $store->subjectRequests($scope, $range, $subject);
            $names = $this->domainNames(array_column($items, 'domain_id'));

            return ['items' => array_map(fn (array $row): array => [...$row, 'domain' => $names[$row['domain_id']] ?? 'Removed domain'], $items)];
        });
        $dns = $subject->isNetwork() ? $part(fn (): array => ['queries' => $store->subjectDnsQueries($scope, $range, $subject)]) : ['state' => 'none'];

        return ['traffic' => $traffic, 'decisions' => $decisions, 'requests' => $requests, 'dns' => $dns, 'sampled' => RawRequestRows::anyPartial($scope)];
    }

    /** @return array<int, string> */
    private function domainNames(array $ids): array
    {
        return Domain::query()->withTrashed()->whereIn('id', array_unique(array_map('intval', $ids)))->pluck('name', 'id')->all();
    }

    /** Adds the domain name and, for a domain's own rule, what the rule tests. */
    private function describeDecisions(array $decisions): array
    {
        $names = $this->domainNames(array_column($decisions, 'domain_id'));
        $ids = [];
        foreach ($decisions as $decision) {
            if (preg_match('/^r(\d+)$/', $decision['rule'], $match) === 1) {
                $ids[] = (int) $match[1];
            }
        }
        $rules = SecurityRule::query()->whereKey($ids)->whereIn('domain_id', array_keys($names))->get()->keyBy('id');

        return array_map(function (array $decision) use ($names, $rules): array {
            $rule = preg_match('/^r(\d+)$/', $decision['rule'], $match) === 1 ? $rules->get((int) $match[1]) : null;

            return [...$decision, 'domain' => $names[$decision['domain_id']] ?? 'Removed domain',
                'description' => $rule !== null && (int) $rule->getAttribute('domain_id') === $decision['domain_id'] ? SecurityRuleData::describe($rule->getAttribute('conditions') ?? []) : null];
        }, $decisions);
    }

    /** IP lists of the viewer's domains that hold the address or any address of the network. */
    private function ipLists(Viewer $viewer, Subject $subject): array
    {
        [$first, $last] = array_map(fn (string $address): string => (string) inet_pton($address), $subject->bounds());
        $items = [];
        $examined = 0;
        $complete = true;
        $query = IpList::query()->with('domain')->whereIn('domain_id', $viewer->domains()->select('domains.id'));
        foreach ($query->lazyById(20) as $list) {
            if ($examined + count($list->entries) > self::MAXIMUM_LIST_ENTRIES || count($items) >= self::MATCHES_LISTED) {
                $complete = false;

                break;
            }
            $examined += count($list->entries);
            foreach ($list->entries as $entry) {
                if (self::overlaps($entry, $first, $last)) {
                    $items[] = ['domain_id' => (int) $list->domain_id, 'domain' => (string) $list->domain?->getAttribute('name'), 'list' => $list->name, 'entry' => $entry, 'used_by_rules' => $list->domain instanceof Domain ? count(IpListData::rulesUsing($list->domain, $list->name)) : 0];

                    break;
                }
            }
        }

        return ['items' => $items, 'complete' => $complete];
    }

    /** The lists of one domain, for a domain's report. */
    private function ownLists(Domain $domain): array
    {
        return ['items' => $domain->ipLists()->orderBy('name')->limit(self::MATCHES_LISTED)->get(['name', 'entry_count'])
            ->map(fn (IpList $list): array => ['domain_id' => (int) $domain->getKey(), 'domain' => $domain->name, 'list' => $list->name, 'entry' => null, 'entries' => $list->entry_count, 'used_by_rules' => count(IpListData::rulesUsing($domain, $list->name))])->all(), 'complete' => true];
    }

    /** Enabled and disabled firewall rules that name the subject: its address or network, its ASN, or every rule of the domain. */
    private function rules(Viewer $viewer, Subject $subject, ?Domain $domain): ?array
    {
        if (! $subject->isNetwork() && $subject->type !== 'asn' && $domain === null) {
            return null;
        }
        $query = SecurityRule::query()->with('domain:id,name');
        if ($domain !== null) {
            $query->where('domain_id', $domain->getKey());
        } else {
            $query->whereIn('domain_id', $viewer->domains()->select('domains.id'))
                ->whereRaw('CAST(conditions AS TEXT) LIKE ?', ['%"'.($subject->type === 'asn' ? 'asn' : 'client_ip').'"%']);
        }
        $items = [];
        $examined = 0;
        $complete = true;
        foreach ($query->lazyById(200) as $rule) {
            if (++$examined > self::MAXIMUM_RULES || count($items) >= self::MATCHES_LISTED) {
                $complete = false;

                break;
            }
            $conditions = $rule->getAttribute('conditions') ?? [];
            if ($domain === null && ! collect($conditions)->contains(fn (array $condition): bool => self::names($condition, $subject))) {
                continue;
            }
            $items[] = ['id' => (int) $rule->getKey(), 'domain_id' => (int) $rule->getAttribute('domain_id'), 'domain' => (string) $rule->domain?->getAttribute('name'),
                'name' => $rule->getAttribute('name'), 'description' => SecurityRuleData::describe($conditions), 'action' => $rule->getAttribute('action'), 'enabled' => (bool) $rule->getAttribute('enabled')];
        }

        return ['items' => $items, 'complete' => $complete];
    }

    private static function names(array $condition, Subject $subject): bool
    {
        $values = (array) ($condition['value'] ?? []);
        if ($subject->type === 'asn') {
            return ($condition['field'] ?? null) === 'asn' && in_array($subject->asn, array_map('intval', $values), true);
        }
        if (($condition['field'] ?? null) !== 'client_ip') {
            return false;
        }
        [$first, $last] = array_map(fn (string $address): string => (string) inet_pton($address), $subject->bounds());

        return collect($values)->contains(fn (mixed $value): bool => is_string($value) && self::overlaps($value, $first, $last));
    }

    /** Whether an address or network shares any address with the packed range. */
    private static function overlaps(string $entry, string $first, string $last): bool
    {
        [$address, $prefix] = [...explode('/', $entry, 2), null];
        $packed = @inet_pton($address);
        if ($packed === false || strlen($packed) !== strlen($first)) {
            return false;
        }
        $start = $end = $packed;
        for ($bit = $prefix === null ? strlen($packed) * 8 : (int) $prefix; $bit < strlen($packed) * 8; $bit++) {
            $byte = intdiv($bit, 8);
            $flag = 1 << (7 - ($bit % 8));
            $start[$byte] = chr(ord($start[$byte]) & ~$flag);
            $end[$byte] = chr(ord($end[$byte]) | $flag);
        }

        return strcmp($start, $last) <= 0 && strcmp($end, $first) >= 0;
    }

    /** The shadow reputation of client keys inside the subject. Administrators only: the keys are addresses. */
    private function reputation(Subject $subject): array
    {
        [$first, $last] = array_map(fn (string $address): string => (string) inet_pton($address), $subject->bounds());
        $items = [];
        foreach (ReputationRow::query()->orderByDesc('score')->orderByDesc('id')->limit(5000)->cursor() as $row) {
            if (self::overlaps($row->client_key, $first, $last)) {
                $items[] = ['client' => $row->client_key, 'band' => $row->band, 'score' => $row->score, 'domains' => $row->domain_count, 'last_seen_at' => $row->last_seen_at->toIso8601String()];
                if (count($items) >= self::MATCHES_LISTED) {
                    break;
                }
            }
        }

        return $items;
    }
}
