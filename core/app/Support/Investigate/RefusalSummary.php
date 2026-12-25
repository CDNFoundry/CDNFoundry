<?php

namespace App\Support\Investigate;

use App\Exceptions\AnalyticsUnavailableException;
use App\Models\Domain;
use App\Models\SecurityRule;
use App\Models\User;
use App\Support\AnalyticsStore;
use App\Support\MitigationRules;
use App\Support\PlatformSettings;
use App\Support\ThreatLists\ThreatLists;
use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Cache;

/**
 * What the Investigate page shows before a search: who and what was blocked or challenged most in the last 24 hours, in the
 * viewer's domains. It is not a search and does not count as one. The answer is kept for a short time for each scope.
 */
final class RefusalSummary
{
    /** How long one answer is kept, and one with a part that could not be read. */
    private const KEPT_SECONDS = 60;

    private const KEPT_INCOMPLETE_SECONDS = 15;

    public function __construct(private readonly AnalyticsStore $store, private readonly PlatformSettings $settings) {}

    /** @return array<string, mixed> each part has a state: ok or unavailable; the whole is none for a viewer without domains */
    public function for(User $user): array
    {
        Investigation::requireEnabled();
        $scope = (new Viewer($user))->scope();
        if ($scope === []) {
            return ['state' => 'none'];
        }
        // The key holds the domains and not the user, so an answer never outlives the right to see a domain in it.
        $key = 'investigate:summary:'.hash('sha256', json_encode([
            $scope === null ? 'platform' : array_map(fn (Domain $domain): int => (int) $domain->getKey(), $scope),
            $this->settings->integer('telemetry', 'ipv4_mask_bits'), $this->settings->integer('telemetry', 'ipv6_mask_bits'),
        ], JSON_THROW_ON_ERROR));
        $kept = Cache::get($key);
        if (is_array($kept)) {
            return $kept;
        }
        $summary = $this->read($scope);
        $complete = collect(['totals', 'networks', 'hostnames', 'as_numbers', 'rules'])->every(fn (string $part): bool => $summary[$part]['state'] === 'ok');
        Cache::put($key, $summary, $complete ? self::KEPT_SECONDS : self::KEPT_INCOMPLETE_SECONDS);

        return $summary;
    }

    /**
     * @param  array<int, Domain>|null  $scope
     * @return array<string, mixed>
     */
    private function read(?array $scope): array
    {
        $to = CarbonImmutable::now('UTC');
        $store = $this->store->withinWidgetBudget();
        $part = function (callable $read): array {
            try {
                return ['state' => 'ok', ...$read()];
            } catch (AnalyticsUnavailableException) {
                return ['state' => 'unavailable'];
            }
        };
        $totals = $part(fn (): array => $store->refusalTotals($scope, $to));
        // Nothing was refused, so there is nothing to rank.
        if ($totals['state'] === 'ok' && $totals['blocked']['now'] + $totals['challenged']['now'] === 0) {
            $empty = ['state' => 'ok', 'items' => []];

            return ['state' => 'ok', 'totals' => $totals, 'networks' => $empty, 'hostnames' => $empty, 'as_numbers' => $empty, 'rules' => $empty];
        }

        // One read ranks all three, so they answer or fail together.
        $refused = $part(fn (): array => $store->refusedRequests($scope, $to));
        $table = fn (string $by, callable $rows): array => $refused['state'] === 'ok' ? ['state' => 'ok', 'items' => $rows($refused[$by])] : $refused;

        return [
            'state' => 'ok', 'totals' => $totals,
            'as_numbers' => $part(fn (): array => ['items' => array_map(fn (array $row): array => [...$row, 'value' => "AS{$row['value']}"], $store->refusedAsNumbers($scope, $to))]),
            'hostnames' => $table('hostname', fn (array $rows): array => $rows),
            'networks' => $table('network', fn (array $rows): array => array_map(fn (array $row): array => [...$row, 'lists' => $this->lists($row['value'])], $rows)),
            'rules' => $table('rule', $this->named(...)),
        ];
    }

    /** @return list<string> the public threat lists that hold any address of a network */
    private function lists(string $network): array
    {
        return $network === 'unknown' ? [] : collect(ThreatLists::matches(Subject::parse($network)))->where('listed', true)->pluck('label')->values()->all();
    }

    /**
     * Names each rule or protection. A domain's own rule also names its domain, where it can be changed.
     *
     * @param  list<array{value: string, blocked: int, challenged: int, domain_id: int}>  $rows
     * @return list<array{label: string, domain_id: ?int, domain: ?string, blocked: int, challenged: int}>
     */
    private function named(array $rows): array
    {
        $own = array_values(array_filter($rows, fn (array $row): bool => preg_match('/^r\d+$/', $row['value']) === 1));
        $domains = Domain::query()->whereKey(array_column($own, 'domain_id'))->get()->keyBy('id');
        $rules = SecurityRule::query()->whereKey(array_map(fn (array $row): int => (int) substr($row['value'], 1), $own))->pluck('domain_id', 'id');

        return array_map(function (array $row) use ($domains, $rules): array {
            $ref = $row['value'];
            $domain = preg_match('/^r\d+$/', $ref) === 1 ? $domains->get($row['domain_id']) : null;
            $label = match (true) {
                $ref === 'rate_limit' => 'Rate limit',
                $ref === 'challenge' => 'Challenge',
                $ref === 'waf', preg_match('/^([rp]\d+|CVE-.+)$/', $ref) === 1 => MitigationRules::describe($domain ?? new Domain, [$ref])[$ref]['label'],
                array_key_exists($ref, ThreatLists::sources()) => 'Listed network: '.ThreatLists::sources()[$ref]['label'],
                default => ucfirst(str_replace('_', ' ', $ref)),
            };
            $exists = $domain !== null && (int) $rules->get((int) substr($ref, 1)) === (int) $domain->getKey();

            return ['label' => $label, 'domain_id' => $exists ? (int) $domain->getKey() : null, 'domain' => $domain?->name, 'blocked' => $row['blocked'], 'challenged' => $row['challenged']];
        }, $rows);
    }
}
