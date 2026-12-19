<?php

namespace App\Ai\Tools;

use App\Ai\AssistantScope;
use App\Exceptions\AnalyticsUnavailableException;
use App\Support\AnalyticsStore;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\JsonSchema\JsonSchema;
use Illuminate\Support\Facades\Validator;
use Laravel\Ai\Contracts\Tool;
use Laravel\Ai\Tools\Request;

/** Hour by hour traffic of the selected domain from the hourly rollups, so a change can be placed in time. */
final readonly class InspectAssistantDomainTrafficByHour implements Tool
{
    public const MAX_HOURS = 24;

    public function __construct(private AssistantScope $scope, private AnalyticsStore $analytics) {}

    public function description(): string
    {
        return 'Read the selected domain\'s traffic hour by hour for the last 1 to 24 complete UTC hours: requests, 4xx and 5xx responses, cache hits, origin errors, and average origin response time. Use it to find when a change started.';
    }

    public function handle(Request $request): string
    {
        $validated = Validator::validate(['arguments' => $request->all()], [
            'arguments' => ['present', 'array:hours'],
            'arguments.hours' => ['sometimes', 'integer', 'between:1,'.self::MAX_HOURS],
        ]);
        $domain = $this->scope->domain();
        if ($domain === null) {
            return '{"availability":"unavailable"}';
        }

        $hours = (int) ($validated['arguments']['hours'] ?? self::MAX_HOURS);
        $to = CarbonImmutable::now('UTC')->startOfHour();
        $range = ['from' => $to->subHours($hours), 'to' => $to, 'raw' => false];
        try {
            $rows = $this->analytics->withinWidgetBudget()->operationalTrafficSeries($domain, $range);
        } catch (AnalyticsUnavailableException) {
            return '{"availability":"unavailable","reason":"analytics_unavailable"}';
        }
        $metadata = $this->analytics->metadata($range);

        return json_encode([
            'availability' => 'available',
            'from' => $metadata['from'],
            'to' => $metadata['to'],
            'partial' => $metadata['partial'],
            'hours' => array_map(fn (array $row): array => [
                'hour' => CarbonImmutable::parse((string) $row['bucket'], 'UTC')->format('Y-m-d H:i').' UTC',
                'requests' => (int) $row['requests'],
                'responses_4xx' => (int) $row['requests_4xx'],
                'responses_5xx' => (int) $row['requests_5xx'],
                'cache_hits' => (int) $row['cache_hits'],
                'origin_errors' => (int) $row['origin_errors'],
                'origin_response_average_ms' => (int) $row['origin_latency_samples'] > 0
                    ? round((float) $row['origin_latency_sum_ms'] / (int) $row['origin_latency_samples'], 1) : null,
            ], array_slice($rows, 0, self::MAX_HOURS)),
            'limits' => 'Hours without traffic are left out. Response time is an average of requests that reached the origin.',
        ], JSON_THROW_ON_ERROR);
    }

    public function schema(JsonSchema $schema): array
    {
        return ['hours' => $schema->integer()->min(1)->max(self::MAX_HOURS)];
    }
}
