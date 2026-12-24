<?php

namespace App\Console\Commands;

use App\Enums\UserType;
use App\Models\AuditLog;
use App\Models\ClientReputation;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgeCell;
use App\Models\EdgePool;
use App\Models\NotificationChannel;
use App\Models\Operation;
use App\Models\PlatformRuleset;
use App\Models\SecurityEvent;
use App\Models\UsageRollup;
use App\Models\User;
use App\Support\DnsRecordData;
use App\Support\IpListData;
use App\Support\RequestRuleData;
use App\Support\SecurityRuleData;
use Illuminate\Console\Command;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Hash;
use Illuminate\Support\Str;

/**
 * Fills the local development stack with many items, so lists, filters, paging, and maps can be tried with real amounts.
 *
 * The items look alive on the panels and take no part in serving. Every demo PoP has a revoked identity, which keeps it out
 * of placement, purges, and edge tasks. Domains use `.demo.invalid` names, their nameserver checks are far in the future,
 * and they have no pool placement. No model event runs, so creating them starts no job.
 */
class SeedDevelopmentDemo extends Command
{
    protected $signature = 'cdnf:development:demo {--domains=150 : How many domains, 10 to 1000} {--user-id= : Also assign every third domain to this existing domain user} {--heartbeat : Only keep the demo PoPs that report current} {--list : Print the demo domains and PoPs as JSON} {--remove : Remove every demo item}';

    protected $description = 'Fill the local development stack with many labelled demo items that never serve traffic';

    public const LABEL = 'Development demo';

    public const ZONE = '.demo.invalid';

    /** Region, country, continent, city names. The first city also holds the hub of the region. */
    private const REGIONS = [
        ['ap-southeast', 'SG', 'AS', ['singapore-a', 'singapore-b', 'singapore-c', 'singapore-d']],
        ['ap-northeast', 'JP', 'AS', ['tokyo-a', 'tokyo-b', 'osaka-a']],
        ['eu-central', 'DE', 'EU', ['frankfurt-a', 'frankfurt-b', 'berlin-a', 'munich-a']],
        ['eu-west', 'GB', 'EU', ['london-a', 'london-b', 'manchester-a']],
        ['us-east', 'US', 'NA', ['ashburn-a', 'ashburn-b', 'new-york-a', 'miami-a']],
        ['us-west', 'US', 'NA', ['san-jose-a', 'los-angeles-a', 'seattle-a']],
        ['sa-east', 'BR', 'SA', ['sao-paulo-a', 'sao-paulo-b']],
        ['oceania', 'AU', 'OC', ['sydney-a']],
    ];

    private const SITES = ['shop', 'blog', 'media', 'games', 'news', 'bank', 'travel', 'school', 'clinic', 'music', 'maps', 'cloud', 'mail', 'forum', 'video', 'recipes'];

    private const BRANDS = ['northwind', 'blue-river', 'silver-oak', 'bright-lane', 'green-field', 'red-harbor', 'quiet-hill', 'open-sky', 'old-mill', 'fast-lane'];

    public function handle(): int
    {
        if (! app()->environment('local')) {
            $this->error('Demo items require APP_ENV=local.');

            return self::FAILURE;
        }
        if ($this->option('heartbeat')) {
            $this->heartbeat();

            return self::SUCCESS;
        }
        if ($this->option('list')) {
            $this->line(json_encode([
                'domains' => $this->domains()->whereIn('lifecycle_state', ['active', 'disabled'])->orderBy('id')->get(['id', 'name'])->toArray(),
                'edges' => $this->edges()->where('kind', Edge::KIND_POP)->where('capacity->demo', 'live')->orderBy('name')->get(['id', 'name', 'region', 'country_code', 'continent_code'])->toArray(),
            ], JSON_THROW_ON_ERROR));

            return self::SUCCESS;
        }
        $count = filter_var($this->option('domains'), FILTER_VALIDATE_INT, ['options' => ['min_range' => 10, 'max_range' => 1000]]);
        $userId = $this->option('user-id');
        $user = $userId !== null && User::isIntegerRouteKey($userId) ? User::query()->where('type', UserType::User)->find($userId) : null;
        if ($count === false || ($userId !== null && $user === null)) {
            $this->error($count === false ? 'Give --domains as a number from 10 to 1000.' : 'Give --user-id as the numeric ID of an existing domain user.');

            return self::INVALID;
        }
        // The items of an earlier run are replaced, so the command can be repeated with another amount.
        DB::transaction(fn () => Model::withoutEvents(function () use ($count, $user): void {
            $this->remove();
            if (! $this->option('remove')) {
                $this->create($count, $user);
            }
        }));
        $this->info($this->option('remove') ? 'Every demo item is removed.' : "Created {$count} demo domains, {$this->edges()->count()} PoPs and hubs, and their users, rules, events, and history.");

        return self::SUCCESS;
    }

    /** @return Builder<Domain> */
    private function domains(): Builder
    {
        return Domain::query()->where('display_name', 'like', self::LABEL.'%')->where('name', 'like', '%'.self::ZONE);
    }

    /** @return Builder<Edge> */
    private function edges(): Builder
    {
        return Edge::withHubs()->where('name', 'like', 'demo-%')->whereNotNull('identity_revoked_at');
    }

    private function heartbeat(): void
    {
        $this->edges()->where('capacity->demo', 'live')->update(['last_heartbeat_at' => now(), 'change_log_source_reported_at' => now(), 'runtime_versions_reported_at' => now()]);
    }

    private function remove(): void
    {
        $domains = $this->domains()->withTrashed()->pluck('id');
        $users = User::query()->where('email', 'like', 'customer-%@demo.invalid')->pluck('id');
        foreach ($domains->chunk(200) as $ids) {
            Operation::query()->whereIn('domain_id', $ids)->delete();
            UsageRollup::query()->whereIn('domain_id', $ids)->delete();
            Domain::withTrashed()->whereIn('id', $ids)->forceDelete();
        }
        PlatformRuleset::query()->where('name', 'like', self::LABEL.':%')->delete();
        NotificationChannel::query()->where('name', 'like', self::LABEL.':%')->delete();
        ClientReputation::query()->where('client_key', 'like', 'demo-%')->delete();
        EdgeCell::query()->whereIn('edge_id', $this->edges()->pluck('id'))->delete();
        $this->edges()->delete();
        EdgePool::query()->where('name', 'like', 'demo-%')->delete();
        User::query()->whereKey($users)->delete();
    }

    private function create(int $count, ?User $assigned): void
    {
        $edges = $this->createEdges();
        $password = Hash::make(Str::random(40));
        $users = collect(range(1, max(10, intdiv($count, 4))))->map(fn (int $n): User => User::query()->create([
            'name' => Str::headline(self::BRANDS[$n % 10])." {$n}", 'email' => sprintf('customer-%03d@demo.invalid', $n), 'type' => UserType::User,
            'password' => $password, 'email_verified_at' => now(), 'disabled_at' => $n % 12 === 0 ? now()->subDays($n) : null,
        ]));
        $domains = collect(range(1, $count))->map(fn (int $n): Domain => $this->createDomain($n, $users[$n % $users->count()], $n % 3 === 0 ? $assigned : null, $edges));

        foreach (['Scanner paths' => true, 'Login abuse' => true, 'Old exploit kits' => false] as $name => $enabled) {
            $ruleset = PlatformRuleset::query()->create(['name' => self::LABEL.": {$name}", 'description' => 'Recorded only, on demo domains', 'enabled' => $enabled, 'applies_to_all' => false, 'rollout_stage' => 'shadow']);
            $ruleset->domains()->attach($domains->take(20)->pluck('id'));
            foreach (['/wp-admin', '/.git', '/xmlrpc.php'] as $i => $path) {
                $conditions = [['field' => 'path', 'operator' => 'starts_with', 'value' => $path]];
                $ruleset->rules()->create(['name' => "Requests to {$path}", 'action' => 'block', 'priority' => ($i + 1) * 10, 'conditions' => $conditions, 'fingerprint' => SecurityRuleData::fingerprint($conditions, 'block')]);
            }
        }
        // Paused, so nothing is ever sent.
        foreach (['Operations chat' => 'telegram', 'Pager' => 'webhook', 'Team room' => 'slack', 'Weekend alerts' => 'discord'] as $name => $type) {
            $channel = new NotificationChannel(['user_id' => null, 'type' => $type, 'name' => self::LABEL.": {$name}", 'destination_hint' => 'Never contacted', 'status' => 'paused', 'paused_reason' => 'A demo channel sends nothing.']);
            $channel->storeSecrets(['webhook_url' => 'https://example.invalid/demo', 'bot_token' => 'demo', 'chat_id' => '1']);
            $channel->save();
        }
        foreach (range(1, 120) as $n) {
            $score = 20 + ($n * 37) % 80;
            ClientReputation::query()->create(['client_key' => 'demo-'.substr(hash('sha256', "client {$n}"), 0, 40), 'score' => $score, 'band' => $score >= 80 ? 'high' : ($score >= 50 ? 'elevated' : 'watch'),
                'events' => $n * 13, 'requests' => $n * 420, 'domain_count' => 1 + $n % 9, 'cell_count' => 1 + $n % 6, 'edge_count' => 1 + $n % 4, 'first_seen_at' => now()->subDays(1 + $n % 6), 'last_seen_at' => now()->subMinutes($n * 7)]);
        }
    }

    /** @return list<Edge> */
    private function createEdges(): array
    {
        $pools = [
            EdgePool::query()->create(['name' => 'demo-shared', 'kind' => 'reserved', 'enabled' => true]),
            EdgePool::query()->create(['name' => 'demo-streaming', 'kind' => 'dedicated', 'enabled' => true, 'cache_profile' => 'streaming']),
            EdgePool::query()->create(['name' => 'demo-retired', 'kind' => 'reserved', 'enabled' => false]),
        ];
        $created = [];
        $number = 0;
        foreach (self::REGIONS as [$region, $country, $continent, $cities]) {
            $place = ['country_code' => $country, 'continent_code' => $continent, 'region' => $region, 'registered_at' => now()->subDays(200), 'identity_revoked_at' => now()->subDay()];
            $hub = Edge::withHubs()->create([...$place, 'name' => 'demo-hub-'.$cities[0], 'kind' => Edge::KIND_HUB, 'agent_version' => '2.10.0', 'last_heartbeat_at' => now(), 'change_log_verified_sequence' => 120,
                'capacity' => ['demo' => 'live', 'hub' => ['cache_bytes' => 734003200, 'cache_segments' => 38, 'cache_objects' => 4120, 'upstream_errors' => 0, 'reported_at' => now()->toIso8601String()]]]);
            foreach ($cities as $city) {
                $number++;
                // Most report. A few are silent, drained, or disabled, so every state is on the screens.
                $silent = $number % 9 === 4;
                $edge = Edge::query()->create([...$place, 'name' => "demo-{$city}", 'enabled' => $number % 13 !== 5, 'drained' => $number % 11 === 7, 'agent_version' => $number % 5 === 0 ? '2.9.0' : '2.10.0',
                    'last_heartbeat_at' => $silent ? now()->subDays(3) : now(), 'capacity' => ['demo' => $silent ? 'silent' : 'live'], 'cell_slot_count' => 8,
                    'change_log_source' => $number % 6 === 0 ? 'control' : $hub->id, 'change_log_source_reported_at' => $silent ? now()->subDays(3) : now(), 'change_log_verified_sequence' => 120]);
                foreach (range(1, 8) as $slot) {
                    $name = sprintf('cell-%02d', $slot);
                    $pool = $pools[$slot > 6 ? 1 : 0];
                    // Events are off here, so the fields the model fills in on creation are given.
                    EdgeCell::query()->create(['edge_id' => $edge->id, 'edge_pool_id' => $slot === 8 ? null : $pool->id, 'slot' => $slot, 'name' => $name, 'status' => $slot === 8 ? 'unassigned' : ($number % 7 === 3 && $slot === 2 ? 'degraded' : 'ready'), 'capacity' => [],
                        'http_port' => 18080 + $slot, 'https_port' => 18440 + $slot, 'status_port' => 19080 + $slot, 'runtime_path' => "/var/lib/cdnfoundry/runtime/{$name}.json", 'cache_path' => "/var/cache/cdnfoundry/{$name}", 'temporary_path' => "/var/lib/cdnfoundry/tmp/{$name}",
                        'resource_limits' => ['memory_bytes' => 536870912, 'cpu_millis' => 500, 'pids' => 128, 'cache_bytes' => 268435456, 'temporary_bytes' => 67108864, 'log_bytes' => 16777216]]);
                }
                $created[] = $edge;
            }
        }

        return $created;
    }

    /** @param list<Edge> $edges */
    private function createDomain(int $n, User $owner, ?User $assigned, array $edges): Domain
    {
        $name = self::BRANDS[$n % 10].'-'.self::SITES[$n % 16]."-{$n}".self::ZONE;
        $state = match (true) {
            $n % 10 === 3 => 'pending_verification',
            $n % 17 === 0 => 'disabled',
            default => 'active',
        };
        $verified = $state !== 'pending_verification';
        $created = now()->subDays(3 + ($n * 7) % 300)->subMinutes($n * 11);
        // The check times are not mass assignable, and a missing one would mean a check is due now.
        $domain = (new Domain)->forceFill([
            'name' => $name, 'display_name' => self::LABEL." {$n}", 'lifecycle_state' => $state, 'revision' => 1 + $n % 40, 'revision_changed_at' => $created,
            'nameservers_verified_at' => $verified ? $created : null, 'disabled_at' => $state === 'disabled' ? now()->subDays(2) : null, 'delegation_token' => bin2hex(random_bytes(16)),
            // No certificate is ordered, and no name is looked up: .invalid would fail and take the domain out of service.
            'tls_mode' => 'disabled', 'claim_expires_at' => now()->addYears(10), 'ns_check_next_at' => now()->addYears(10), 'registration_next_check_at' => now()->addYears(10),
            'waf_profile' => ['off', 'monitor', 'balanced', 'strict'][$n % 4], 'security_state' => $n % 19 === 0 ? 'restricted' : 'normal',
            'client_security' => $n % 6 === 0 ? ['maximum_reports_per_minute' => 120, 'baseline_minutes' => 60, 'enabled_at' => now()->subDay()->toIso8601String()] : null,
            'created_at' => $created,
        ]);
        $domain->save();
        $domain->users()->syncWithoutDetaching(array_filter([$owner->id, $assigned?->id]));
        $this->createRecords($domain, $n, $verified);
        if ($verified) {
            $this->createRules($domain, $n);
            $this->createHistory($domain, $n, $owner, $edges);
        }

        return $domain;
    }

    private function createRecords(Domain $domain, int $n, bool $verified): void
    {
        $address = '198.51.100.'.(1 + $n % 250);
        $records = [['A', '@', $address], ['AAAA', '@', '2001:db8:'.dechex($n).'::10'], ['CNAME', 'www', $domain->name.'.'], ['MX', '@', 'mail.example.net.', 10], ['TXT', '@', 'v=spf1 include:_spf.example.net ~all']];
        // Every eighth domain has a long list, for paging and search.
        foreach (range(1, $n % 8 === 1 ? 60 : 1 + $n % 6) as $i) {
            $records[] = ['A', "host-{$i}", '192.0.2.'.(1 + ($n + $i) % 250)];
        }
        foreach ($records as $record) {
            [$type, $name, $content] = $record;
            $domain->dnsRecords()->create(DnsRecordData::validate(compact('type', 'name', 'content') + ['ttl' => [60, 300, 3600][$n % 3]] + (isset($record[3]) ? ['priority' => $record[3]] : []), $domain->name));
        }
        if ($verified && $n % 3 !== 0) {
            $domain->dnsRecords()->create(DnsRecordData::validate(['type' => 'A', 'name' => 'geo', 'ttl' => 60, 'mode' => 'geo_dns',
                'geo' => ['default' => [$address], 'countries' => ['SG' => ['203.0.113.30'], 'GB' => ['203.0.113.40']], 'continents' => ['EU' => ['203.0.113.20']]]], $domain->name));
            foreach (['cdn', 'static'] as $i => $label) {
                // Written as stored: a documentation address is refused as an origin, and here nothing may ever connect.
                $origin = ['host' => '203.0.113.'.(10 + $i), 'port' => 443, 'scheme' => 'https', 'host_header' => $domain->name, 'sni' => $domain->name, 'verify_tls' => true,
                    'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => ['enabled' => false, 'path' => '/', 'interval_seconds' => 3600]];
                $domain->dnsRecords()->create(['type' => 'A', 'name' => "{$label}.{$domain->name}", 'content' => $origin['host'], 'content_hash' => hash('sha256', json_encode($origin, JSON_THROW_ON_ERROR)), 'mode' => 'proxied', 'ttl' => 60, 'origin' => $origin]);
            }
        }
    }

    private function createRules(Domain $domain, int $n): void
    {
        if ($n % 2 === 0) {
            $entries = IpListData::normalize(['203.0.113.0/24', '2001:db8:abcd::/48', ...array_map(fn (int $i): string => "192.0.2.{$i}", range(1, 5 + $n % 40))]);
            $domain->ipLists()->create(['name' => 'office', 'description' => 'Office and partner networks', 'entries' => $entries, 'entry_count' => count($entries)]);
        }
        foreach ([
            ['Block admin probes', 'block', [['field' => 'path', 'operator' => 'starts_with', 'value' => '/wp-admin']], 'enforce'],
            ['Challenge sign-in posts', 'challenge', [['field' => 'path', 'operator' => 'starts_with', 'value' => '/login'], ['field' => 'method', 'operator' => 'equals', 'value' => 'POST']], 'enforce'],
            ['Log visits from Singapore', 'log', [['field' => 'country', 'operator' => 'equals', 'value' => 'SG']], 'enforce'],
            ['Watch scripted clients', 'block', [['field' => 'user_agent', 'operator' => 'contains', 'value' => 'python-requests']], 'shadow'],
        ] as $i => [$name, $action, $conditions, $mode]) {
            if ($i <= $n % 5) {
                $domain->securityRules()->create(['name' => $name, 'action' => $action, 'mode' => $mode, 'priority' => ($i + 1) * 10, 'enabled' => ($n + $i) % 7 !== 0, 'conditions' => $conditions, 'fingerprint' => SecurityRuleData::fingerprint($conditions, $action)]);
            }
        }
        foreach ([
            ['redirect', 'Move the old documentation', [], ['target' => 'prefix', 'from_prefix' => '/docs/v1', 'to_prefix' => '/guides', 'status_code' => 308, 'preserve_query' => true]],
            ['cache', 'Never cache JSON', [['field' => 'file_extension', 'operator' => 'equals', 'value' => 'json']], ['mode' => 'bypass']],
            ['rewrite', 'Drop the search query', [['field' => 'path', 'operator' => 'starts_with', 'value' => '/search']], ['path' => 'keep', 'query' => 'drop']],
        ] as $i => [$type, $name, $conditions, $action]) {
            if ($i <= $n % 4) {
                $domain->requestRules()->create(RequestRuleData::validate(['type' => $type, 'name' => $name, 'priority' => 10, 'conditions' => $conditions, 'action' => $action, 'enabled' => $i !== 2]));
            }
        }
        if ($n % 6 === 0) {
            foreach (['https://cdn.example.net', 'https://tags.example.com', 'inline'] as $i => $resource) {
                $domain->clientScriptSightings()->create(['kind' => 'script', 'page_path' => ['/', '/checkout', '/cart'][$i], 'resource' => $resource, 'first_seen_at' => now()->subHours(20 - $i), 'last_seen_at' => now()->subHours($i), 'source' => 'reported']);
            }
        }
    }

    /** @param list<Edge> $edges */
    private function createHistory(Domain $domain, int $n, User $owner, array $edges): void
    {
        $reasons = ['waf_block_sqli', 'rate_limit_client', 'origin_timeout', 'geo_block', 'bad_bot', 'waf_block_xss', 'origin_5xx', 'ip_deny'];
        foreach (range(1, 2 + $n % 12) as $i) {
            SecurityEvent::query()->create(['domain_id' => $domain->id, 'edge_id' => $edges[($n + $i) % count($edges)]->id, 'hostname' => "cdn.{$domain->name}", 'reason_code' => $reasons[($n + $i) % 8], 'occurred_at' => now()->subMinutes($n * 3 + $i * 41), 'details' => ['count' => $i * 3]]);
        }
        foreach (range(1, 3 + $n % 3) as $i) {
            $at = now()->subHours($n % 72)->subMinutes($i * 53);
            // Only finished work: an unfinished operation with no job behind it would be reported as stuck.
            $failed = ($n + $i) % 9 === 0;
            Operation::query()->create(['type' => ['dns.zone_reconcile', 'edge.domain_reconcile', 'cache.purge', 'domain.nameservers_verify', 'dns.zone_import'][($n + $i) % 5], 'status' => $failed ? 'failed' : 'succeeded',
                'input' => ['domain_id' => $domain->id], 'domain_id' => $domain->id, 'actor_id' => $owner->id, 'error' => $failed ? 'A demo failure: the PoP refused the revision and kept the previous one.' : null,
                'created_at' => $at, 'started_at' => $at->copy()->addSecond(), 'finished_at' => $at->copy()->addSeconds(2 + $i)]);
            // Written with its past time: an entry is never changed after it is written, or the audit chain reports it.
            AuditLog::query()->forceCreate(['actor_id' => $owner->id, 'action' => ['domain.updated', 'tls.mode_updated', 'cache.purged'][($n + $i) % 3], 'subject_type' => $domain->getMorphClass(),
                'subject_id' => $domain->id, 'metadata' => ['revision' => $i], 'ip_address' => '192.0.2.10', 'created_at' => $at]);
        }
        $rows = [];
        foreach (range(1, 60) as $day) {
            $start = now()->utc()->startOfDay()->subDays($day);
            $requests = (1 + $n * 7919 % 97) * (400 + ($day * 131) % 300);
            $rows[] = ['domain_id' => $domain->id, 'interval_start' => $start, 'interval_end' => $start->copy()->addDay(), 'granularity' => 'day', 'requests' => $requests, 'bytes_in' => $requests * 900, 'bytes_out' => $requests * 52000,
                'cache_hits' => intdiv($requests * (60 + $n % 35), 100), 'dns_queries' => intdiv($requests, 4), 'status' => 'finalized', 'source_finalized_at' => $start->copy()->addDay(), 'domain_name' => $domain->name, 'created_at' => now(), 'updated_at' => now()];
        }
        UsageRollup::query()->insert($rows);
    }
}
