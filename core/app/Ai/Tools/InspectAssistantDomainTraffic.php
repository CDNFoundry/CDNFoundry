<?php

namespace App\Ai\Tools;

use App\Ai\AssistantScope;
use App\Exceptions\AnalyticsUnavailableException;
use App\Models\UsageRollup;
use App\Support\AnalyticsStore;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\JsonSchema\JsonSchema;
use Illuminate\Database\QueryException;
use Illuminate\Validation\ValidationException;
use Laravel\Ai\Contracts\Tool;
use Laravel\Ai\Tools\Request;

final readonly class InspectAssistantDomainTraffic implements Tool
{
    public function __construct(private AssistantScope $scope, private AnalyticsStore $analytics) {}

    public function description(): string
    {
        return 'Read aggregate request, DNS, cache, status code, country, origin error and response time, and security counts for the selected domain over the last 24 complete UTC hours, with the 24 hours before them.';
    }

    public function handle(Request $request): string
    {
        if ($request->all() !== []) {
            throw ValidationException::withMessages(['arguments' => 'This tool uses the selected domain and a fixed 24-hour period.']);
        }

        $domain = $this->scope->domain();
        if ($domain === null) {
            return '{"availability":"unavailable"}';
        }

        $to = CarbonImmutable::now('UTC')->startOfHour();
        $range = ['from' => $to->subDay(), 'to' => $to, 'raw' => false];
        try {
            $store = $this->analytics->withinWidgetBudget();
            $totals = $store->summary($domain, $range, includeDiagnostics: true);
            $previous = $store->summary($domain, ['from' => $range['from']->subDay(), 'to' => $range['from'], 'raw' => false]);
            $statuses = array_slice($store->aggregate($domain, $range, 'status-codes'), 0, 8);
            $countries = array_slice($store->aggregate($domain, $range, 'countries'), 0, 5);
            $origin = $store->aggregate($domain, $range, 'origin')[0] ?? [];
        } catch (AnalyticsUnavailableException) {
            return $this->accountingSummary($domain->id, $range['from'], $to);
        }
        $metadata = $this->analytics->metadata($range);

        return json_encode([
            'availability' => 'available',
            'source' => 'analytics',
            'domain' => $domain->name,
            'from' => $metadata['from'],
            'to' => $metadata['to'],
            'partial' => $metadata['partial'],
            'finalized_until' => $metadata['finalized_until'],
            'requests' => (int) ($totals['requests'] ?? 0),
            'dns_queries' => (int) ($totals['dns_queries'] ?? 0),
            'cache_hits' => (int) ($totals['cache_hits'] ?? 0),
            'origin_errors' => (int) ($totals['origin_errors'] ?? 0),
            'responses_502' => (int) ($totals['responses_502'] ?? 0),
            'cache_misses' => (int) ($totals['cache_misses'] ?? 0),
            'cache_expirations' => (int) ($totals['cache_expirations'] ?? 0),
            'cache_bypasses' => (int) ($totals['cache_bypasses'] ?? 0),
            'security_blocks' => (int) ($totals['security_blocks'] ?? 0),
            'bytes_out' => (int) ($totals['bytes_out'] ?? 0),
            'cache_hit_ratio' => (float) ($totals['cache_ratio'] ?? 0),
            'responses_by_status' => array_map(fn (array $row): array => ['status' => (int) $row['status'], 'requests' => (int) $row['requests']], $statuses),
            'top_countries' => array_map(fn (array $row): array => ['country' => (string) $row['country'], 'requests' => (int) $row['requests']], $countries),
            'origin_response_average_ms' => (int) ($origin['latency_samples'] ?? 0) > 0 ? round((float) $origin['average_latency_ms'], 1) : null,
            'previous_24_hours' => [
                'requests' => (int) ($previous['requests'] ?? 0), 'cache_hits' => (int) ($previous['cache_hits'] ?? 0),
                'origin_errors' => (int) ($previous['origin_errors'] ?? 0), 'security_blocks' => (int) ($previous['security_blocks'] ?? 0),
                'bytes_out' => (int) ($previous['bytes_out'] ?? 0),
            ],
            'limits' => 'Totals of the last 24 complete UTC hours and the 24 before them. Response time is an average of requests that reached the origin.',
        ], JSON_THROW_ON_ERROR);
    }

    public function schema(JsonSchema $schema): array
    {
        return [];
    }

    private function accountingSummary(int $domainId, CarbonImmutable $from, CarbonImmutable $to): string
    {
        try {
            $hours = UsageRollup::query()->where('domain_id', $domainId)->where('granularity', 'hour')
                ->where('interval_start', '>=', $from)->where('interval_end', '<=', $to)
                ->whereIn('status', ['finalized', 'corrected', 'reconciled'])
                ->orderBy('interval_start')->limit(24)->get(['requests', 'cache_hits', 'bytes_out', 'source_finalized_at']);
        } catch (QueryException) {
            return '{"availability":"unavailable","reason":"analytics_unavailable"}';
        }

        if ($hours->isEmpty()) {
            return '{"availability":"unavailable","reason":"analytics_unavailable"}';
        }

        return json_encode([
            'availability' => 'available',
            'source' => 'accounting',
            'reason' => 'analytics_unavailable',
            'partial' => true,
            'from' => $from->toIso8601String(),
            'to' => $to->toIso8601String(),
            'accounting_hours' => $hours->count(),
            'last_accounting_finalization' => $hours->max('source_finalized_at')?->toIso8601String(),
            'requests' => (int) $hours->sum('requests'),
            'cache_hits' => (int) $hours->sum('cache_hits'),
            'bytes_out' => (int) $hours->sum('bytes_out'),
        ], JSON_THROW_ON_ERROR);
    }
}
