<?php

namespace App\Ai\Tools;

use App\Ai\AssistantScope;
use App\Exceptions\AnalyticsUnavailableException;
use App\Models\DnsRecord;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\GeneratedReport;
use App\Models\User;
use App\Support\AnalyticsStore;
use App\Support\SystemHealth;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\JsonSchema\JsonSchema;
use Illuminate\Database\QueryException;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Queue;
use Illuminate\Validation\ValidationException;
use Laravel\Ai\Contracts\Tool;
use Laravel\Ai\Tools\Request;
use Throwable;

final readonly class InspectAssistantPlatformHealth implements Tool
{
    private const GROUPS = ['dns', 'edge', 'tls', 'cache', 'security', 'telemetry', 'control'];

    private const STATUSES = ['operational', 'degraded', 'outage', 'unknown'];

    /** What each health group covers, so a question about ClickHouse or a queue finds its group. */
    private const GROUP_MEANINGS = [
        'dns' => 'Authoritative DNS clusters, their deployments and drift',
        'edge' => 'Edges, their cells, service pools, capacity, configuration and placements',
        'tls' => 'Certificate orders and expiring certificates',
        'cache' => 'Cache purges and edge tasks',
        'security' => 'Security rule sets and protection state',
        'telemetry' => 'ClickHouse and the Vector pipeline that feeds it',
        'control' => 'PostgreSQL, Valkey, queue workers, the scheduler, failed operations, Fleet rollouts and backups',
    ];

    /** Queue lanes, in the order of the Limits reference. */
    private const QUEUES = ['interactive', 'dns', 'edge', 'verification', 'tls', 'purge', 'bulk_maintenance', 'log_exports', 'assistant', 'default'];

    public function __construct(private AssistantScope $scope) {}

    public function description(): string
    {
        return 'Read the most recent published CDNFoundry service health summary, inventory counts, queue backlog, and platform-wide request, error and average origin response time totals for the last two days with the busiest domains by number.';
    }

    public function handle(Request $request): string
    {
        if ($request->all() !== []) {
            throw ValidationException::withMessages(['arguments' => 'This tool reads the published platform health summary.']);
        }
        if (! $this->scope->administrator || $this->scope->actor() === null) {
            return '{"availability":"unavailable"}';
        }

        try {
            $snapshot = Cache::get(SystemHealth::PUBLIC_CACHE_KEY);
            $operations = Cache::get(SystemHealth::ASSISTANT_CACHE_KEY);
        } catch (Throwable) {
            return '{"availability":"unavailable"}';
        }
        $checkedAt = is_array($snapshot) ? ($snapshot['checked_at'] ?? null) : null;
        $timestamp = is_string($checkedAt) && strlen($checkedAt) <= 35 ? strtotime($checkedAt) : false;
        if ($timestamp === false || abs(now()->timestamp - $timestamp) > SystemHealth::PUBLIC_FRESH_SECONDS
            || ! is_array($snapshot['groups'] ?? null)) {
            return '{"availability":"unavailable"}';
        }

        $groups = [];
        foreach (array_slice($snapshot['groups'], 0, count(self::GROUPS)) as $group) {
            if (is_array($group) && in_array($group['key'] ?? null, self::GROUPS, true)) {
                $status = $group['status'] ?? '';
                $groups[$group['key']] = in_array($status, self::STATUSES, true) ? $status : 'unknown';
            }
        }

        $details = is_array($operations) && ($operations['observed_at'] ?? null) === $checkedAt ? $operations : null;

        return json_encode([
            'availability' => 'available',
            'observed_at' => gmdate(DATE_ATOM, $timestamp),
            'groups' => $groups,
            'operational_details' => $details,
            'group_meanings' => self::GROUP_MEANINGS,
            'latest_operations_report' => $this->latestOperationsReport(),
            'inventory' => $this->inventory(),
            'queue_backlog' => $this->queues(),
            'traffic' => $this->traffic(),
        ], JSON_THROW_ON_ERROR);
    }

    /**
     * Totals across every domain for the last 24 complete UTC hours and the 24 before them. No domain is named.
     *
     * @return array<string, mixed>
     */
    private function traffic(): array
    {
        $to = CarbonImmutable::now('UTC')->startOfHour();
        $periods = [];
        try {
            $store = app(AnalyticsStore::class)->withinWidgetBudget();
            foreach (['last_24_hours' => $to->subDay(), 'previous_24_hours' => $to->subDays(2)] as $name => $from) {
                $rows = $store->operationalTrafficSeries(null, ['from' => $from, 'to' => $from->addDay(), 'raw' => false]);
                $sum = fn (string $field): float => array_sum(array_map(floatval(...), array_column($rows, $field)));
                $samples = $sum('origin_latency_samples');
                $periods[$name] = [
                    'requests' => (int) $sum('requests'),
                    'bytes_out' => (int) $sum('bytes_out'),
                    'cache_hits' => (int) $sum('cache_hits'),
                    'responses_4xx' => (int) $sum('requests_4xx'),
                    'responses_5xx' => (int) $sum('requests_5xx'),
                    'origin_errors' => (int) $sum('origin_errors'),
                    'origin_response_average_ms' => $samples > 0 ? round($sum('origin_latency_sum_ms') / $samples, 1) : null,
                ];
            }
            // Domains are named by their number only: names never leave the platform.
            $busiest = array_map(fn (array $row): array => ['domain_number' => (int) $row['domain_id'], 'requests' => (int) $row['requests']],
                array_slice($store->aggregate(null, ['from' => $to->subDay(), 'to' => $to, 'raw' => false], 'domains'), 0, 5));
        } catch (AnalyticsUnavailableException) {
            return ['availability' => 'unavailable'];
        }

        return [
            'availability' => 'available',
            'until' => $to->toIso8601String(),
            ...$periods,
            'busiest_domains_last_24_hours' => $busiest,
            'limits' => 'Response time is an average of requests that reached an origin. Percentiles and per-edge figures are not included.',
        ];
    }

    /** @return array<string, int>|null */
    private function inventory(): ?array
    {
        try {
            return [
                'domains' => Domain::query()->count(),
                'active_domains' => Domain::query()->where('lifecycle_state', 'active')->count(),
                'domain_users' => User::query()->where('type', 'user')->count(),
                'enabled_edges' => Edge::query()->where('enabled', true)->count(),
                'proxied_records' => DnsRecord::query()->where('mode', 'proxied')->count(),
            ];
        } catch (QueryException) {
            return null;
        }
    }

    /** @return array<string, int>|null jobs waiting in each queue lane */
    private function queues(): ?array
    {
        try {
            $sizes = [];
            foreach (self::QUEUES as $queue) {
                $sizes[$queue] = Queue::connection('redis')->size($queue);
            }

            return $sizes;
        } catch (Throwable) {
            return null;
        }
    }

    /** @return array{period: string, generated_at: ?string}|null */
    private function latestOperationsReport(): ?array
    {
        try {
            $report = GeneratedReport::query()->where('kind', 'operations')->where('format', 'csv')
                ->orderByDesc('period')->first(['period', 'created_at']);
        } catch (QueryException) {
            return null;
        }
        $period = $report?->period;

        return is_string($period) && preg_match('/\A[0-9]{4}-W(?:0[1-9]|[1-4][0-9]|5[0-3])\z/', $period) === 1
            ? ['period' => $period, 'generated_at' => $report?->created_at?->toIso8601String()] : null;
    }

    public function schema(JsonSchema $schema): array
    {
        return [];
    }
}
