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

/**
 * Aggregates of the selected domain's request logs, the same tables the Request logs and Analytics drill-downs show:
 * counts by path, status, cache result and origin error, never single requests, client addresses or hostnames.
 */
final readonly class InspectAssistantRequestLogs implements Tool
{
    public const MAX_HOURS = 6;

    private const ROWS = 10;

    /** Columns that name a host or a client are dropped; the model sees paths, statuses, countries and counts. */
    private const HIDDEN_COLUMNS = ['hostname', 'edge_id'];

    /** Tables grouped only by hostname or edge mean nothing once those are hidden. */
    private const PER_HOST_TABLES = ['hostnames', 'edges', 'failures', 'slowest'];

    public function __construct(private AssistantScope $scope, private AnalyticsStore $analytics) {}

    public function description(): string
    {
        return 'Read aggregates of the selected domain\'s recent request logs. view "origin": origin error reasons and the paths that returned 5xx. '
            .'view "cache": cache results and the paths that miss or bypass the cache. view "traffic": status codes, countries and the busiest paths, optionally only "4xx" or "5xx". '
            .'Path tables cover the last 1 to 6 hours; the other tables cover the last 24 hours.';
    }

    public function handle(Request $request): string
    {
        $validated = Validator::validate(['arguments' => $request->all()], [
            'arguments' => ['required', 'array:view,status,hours'],
            'arguments.view' => ['required', 'string', 'in:origin,cache,traffic'],
            'arguments.status' => ['sometimes', 'nullable', 'string', 'in:4xx,5xx'],
            'arguments.hours' => ['sometimes', 'integer', 'between:1,'.self::MAX_HOURS],
        ]);
        $domain = $this->scope->domain();
        if ($domain === null) {
            return '{"availability":"unavailable"}';
        }

        $arguments = $validated['arguments'];
        $now = CarbonImmutable::now('UTC')->startOfMinute();
        $to = $now->startOfHour();
        $range = ['from' => $to->subDay(), 'to' => $to, 'raw' => false];
        $raw = ['from' => $now->subHours((int) ($arguments['hours'] ?? self::MAX_HOURS)), 'to' => $now, 'raw' => true];
        try {
            $tables = $this->analytics->withinWidgetBudget()->investigation($domain, $range, $raw, $arguments['view'], $arguments['view'] === 'traffic' ? ($arguments['status'] ?? null) : null);
        } catch (AnalyticsUnavailableException) {
            return '{"availability":"unavailable","reason":"analytics_unavailable"}';
        }

        $hidden = array_flip(self::HIDDEN_COLUMNS);
        $result = [];
        foreach ($tables as $table) {
            if (in_array($table['key'], self::PER_HOST_TABLES, true)) {
                continue;
            }
            $result[] = [
                'table' => $table['title'],
                'covers' => $table['description'],
                'rows' => array_map(fn (array $row): array => array_diff_key($row, $hidden), array_slice($table['rows'], 0, self::ROWS)),
            ];
        }

        return json_encode([
            'availability' => 'available',
            'view' => $arguments['view'],
            'status' => $arguments['status'] ?? null,
            'tables' => $result,
            'limits' => 'Counts, not single requests. A table with no rows saw no matching requests in its period.',
        ], JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
    }

    public function schema(JsonSchema $schema): array
    {
        return [
            'view' => $schema->string()->enum(['origin', 'cache', 'traffic'])->required(),
            'status' => $schema->string()->enum(['4xx', '5xx']),
            'hours' => $schema->integer()->min(1)->max(self::MAX_HOURS),
        ];
    }
}
