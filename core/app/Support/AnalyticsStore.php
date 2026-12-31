<?php

namespace App\Support;

use App\Exceptions\AnalyticsUnavailableException;
use App\Models\Domain;
use App\Support\Investigate\Subject;
use Carbon\CarbonImmutable;
use GuzzleHttp\Exception\NetworkTimeoutException;
use GuzzleHttp\Exception\ResponseTimeoutException;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Http\Client\Response;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Log;
use Illuminate\Validation\ValidationException;
use Throwable;

final class AnalyticsStore
{
    use QueriesLogs;

    /**
     * Upper bound for one domain-set query (a user's portfolio). Every scope is one clause on the domain id, so the bound only
     * keeps the query parameters (ids, names and ownership dates) small enough to send.
     */
    public const MAX_SCOPE_DOMAINS = 5000;

    /** The longest rollup range, for the API and the panel alike. */
    public const AGGREGATE_MAX_DAYS = 90;

    /** A late row: at or behind the cursor, and ingested after the previous run's mark and by this run's. */
    private const LATE_WINDOW = '(occurred_at, event_id) <= ({cursorAt:DateTime64(3)}, {cursorId:UUID}) AND ingested_at > {previousMark:DateTime64(3)} AND ingested_at <= {mark:DateTime64(3)}';

    /** Today's owner of an hourly DNS row stored without a domain id, from the served zone it was counted under. */
    private const LEGACY_ZONE_OWNER = "dictGetOrDefault('cdnf.served_zone_dictionary', 'domain_id', tuple(zone), toUInt64(0))";

    private const RAW_MAX_HOURS = 24;

    private const FAILURE_MEMORY_SECONDS = 10;

    private ?int $widgetDeadline = null;

    /** @var array{status?: int, country?: string, hostname?: string, path?: string} */
    private array $dimensions = [];

    /**
     * Narrows the hourly and raw-event queries that carry these columns. Rollups without a column are not narrowed by it, so
     * the caller says which numbers are unfiltered. The values are bound as typed parameters, never joined into SQL.
     *
     * @param  array<string, mixed>  $dimensions  status, country, hostname and path
     */
    public function withDimensions(array $dimensions): self
    {
        $store = clone $this;
        $store->dimensions = array_filter(array_intersect_key($dimensions, array_flip(['status', 'country', 'hostname', 'path'])), fn (mixed $value): bool => $value !== null && $value !== '');

        return $store;
    }

    /** The extra WHERE terms for one source: the hourly rollup has no path, raw events have all four. */
    private function dimensionSql(string $source): string
    {
        $sql = '';
        foreach (['status' => 'UInt16', 'country' => 'String', 'hostname' => 'String', 'path' => 'String'] as $name => $type) {
            if (isset($this->dimensions[$name]) && ($name !== 'path' || $source === 'raw')) {
                $sql .= " AND {$name} = {dim_{$name}:{$type}}";
            }
        }

        return $sql;
    }

    /** @return array<string, int|string> the parameters dimensionSql() names for this source, and no others */
    private function dimensionParameters(string $source): array
    {
        $parameters = [];
        foreach ($this->dimensions as $name => $value) {
            if ($name !== 'path' || $source === 'raw') {
                $parameters["dim_{$name}"] = $value;
            }
        }

        return $parameters;
    }

    public function withinWidgetBudget(): self
    {
        $store = clone $this;
        $store->widgetDeadline = (int) hrtime(true) + (int) (config('services.clickhouse.timeout') * 1_000_000_000);

        return $store;
    }

    #[RequestFields([
        'from' => ['date', 'description:Start of the time range. The default is one day before the end, and one hour for raw logs.'],
        'to' => ['date', 'description:End of the time range. The default is now. A range is at most 90 days, and 24 hours for raw logs.'],
    ])]
    public function range(Request $request, bool $raw = false): array
    {
        try {
            $to = $request->filled('to') ? CarbonImmutable::parse($request->string('to')->toString())->utc() : CarbonImmutable::now('UTC');
            $from = $request->filled('from') ? CarbonImmutable::parse($request->string('from')->toString())->utc() : ($raw ? $to->subHour() : $to->subDay());
        } catch (Throwable) {
            throw ValidationException::withMessages(['from' => 'The time range must use ISO 8601 timestamps.']);
        }
        $maximum = $raw ? self::RAW_MAX_HOURS * 3600 : self::AGGREGATE_MAX_DAYS * 86400;
        if ($from >= $to || abs($to->diffInSeconds($from)) > $maximum || $to->isAfter(CarbonImmutable::now('UTC')->addMinute())) {
            throw ValidationException::withMessages(['from' => $raw ? 'Raw-log ranges must be positive and no longer than 24 hours.' : 'Analytics ranges must be positive and no longer than 90 days.']);
        }

        return $raw ? ['from' => $from, 'to' => $to, 'raw' => $raw] : [...self::coveringHours($from, $to), 'raw' => $raw, 'requested_from' => $from, 'requested_to' => $to];
    }

    /**
     * The one range rule for rollup reads: a range covers every whole hour that overlaps it. The start is rounded down to
     * its hour and the end up to the next one, so the panel, the API and Grafana count the same buckets. Rollup queries
     * read interval_start >= from AND interval_start < to. Raw-event reads keep exact times.
     *
     * @return array{from: CarbonImmutable, to: CarbonImmutable}
     */
    public static function coveringHours(CarbonImmutable $from, CarbonImmutable $to): array
    {
        $from = $from->utc();
        $to = $to->utc();
        $end = $to->startOfHour();

        return ['from' => $from->startOfHour(), 'to' => $end->equalTo($to) ? $end : $end->addHour()];
    }

    /**
     * The one domain a raw-event read is about. Request events are read for one domain and a bounded window only; every view
     * across domains reads a rollup. A set of one domain counts as that domain.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     */
    public static function singleDomain(Domain|array|null $domain): ?Domain
    {
        if ($domain instanceof Domain) {
            return $domain;
        }
        $set = is_array($domain) ? array_values(array_filter($domain, fn (mixed $item): bool => $item instanceof Domain)) : [];

        return count($set) === 1 ? $set[0] : null;
    }

    /** @param  Domain|array<int, Domain>|null  $domain */
    private function requireSingleDomain(Domain|array|null $domain, string $what): Domain
    {
        return self::singleDomain($domain) ?? throw ValidationException::withMessages(['domain_id' => "{$what} are read for one domain at a time. Select one domain."]);
    }

    public function summary(Domain|array|null $domain, array $range, bool $includeDiagnostics = false): array
    {
        $scope = $this->edgeScope($domain);
        $parameters = $this->parameters($range, $domain);
        $diagnostics = $includeDiagnostics
            ? ", sumIf(requests, status = 502) AS responses_502, sumIf(requests, cache_status = 'MISS') AS cache_misses, sumIf(requests, cache_status = 'EXPIRED') AS cache_expirations, sumIf(requests, cache_status = 'BYPASS') AS cache_bypasses"
            : '';
        $edge = $this->query("SELECT sum(requests) AS requests, sum(bytes_in) AS bytes_in, sum(bytes_out) AS bytes_out, sumIf(requests, cache_status = 'HIT') AS cache_hits, sum(origin_errors) AS origin_errors, sum(tls_failures) AS tls_failures, sum(security_blocks) AS security_blocks{$diagnostics} FROM cdnf.edge_hourly WHERE {$scope} AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64}".$this->dimensionSql('hourly'), [...$parameters, ...$this->dimensionParameters('hourly')])[0] ?? [];
        $dnsScope = $this->dnsScopeFor($domain, 'interval_start', true);
        $dns = $this->query("SELECT sum(queries) AS dns_queries FROM cdnf.dns_hourly WHERE {$dnsScope} AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64}", $parameters)[0] ?? [];
        $requests = (int) ($edge['requests'] ?? 0);

        return [...$edge, ...$dns, 'cache_ratio' => $requests === 0 ? 0 : round(((int) ($edge['cache_hits'] ?? 0)) / $requests, 6)];
    }

    public function aggregate(Domain|array|null $domain, array $range, string $view): array
    {
        if (in_array($view, ['security-paths', 'security-agents'], true)) {
            $this->requireSingleDomain($domain, 'Paths and user agents');
        }
        $scope = $this->edgeScope($domain);
        $parameters = $this->parameters($range, $domain);
        // Only these two views read request rows; every other one reads rollups, which are exact.
        $weighted = in_array($view, ['security-paths', 'security-agents'], true) && RawRequestRows::anyPartial($domain);
        [$select, $group, $order, $table] = match ($view) {
            'timeseries', 'traffic' => ['toStartOfHour(interval_start) AS bucket, sum(requests) AS requests, sum(bytes_in) AS bytes_in, sum(bytes_out) AS bytes_out', 'bucket', 'bucket', 'edge_hourly'],
            'status-codes' => ['status, sum(requests) AS requests', 'status', 'sum(requests) DESC, status', 'edge_hourly'],
            'cache' => ['cache_status, sum(requests) AS requests', 'cache_status', 'sum(requests) DESC, cache_status', 'edge_hourly'],
            'countries' => ['country, continent, sum(requests) AS requests, sum(bytes_out) AS bytes_out', 'country, continent', 'sum(requests) DESC, country', 'edge_hourly'],
            'hostnames' => ['hostname, sum(requests) AS requests, sum(bytes_out) AS bytes_out', 'hostname', 'sum(requests) DESC, hostname', 'edge_hourly'],
            'origin' => ['sum(origin_errors) AS errors, sum(origin_latency_sum) AS latency_sum_ms, sum(origin_latency_samples) AS latency_samples, if(latency_samples = 0, 0, latency_sum_ms / latency_samples) AS average_latency_ms', '', 'errors DESC', 'edge_hourly'],
            'edges' => ['edge_id, sum(requests) AS requests, sum(bytes_out) AS bytes_out', 'edge_id', 'sum(requests) DESC, edge_id', 'edge_hourly'],
            'domains' => ["domain_id, sum(requests) AS requests, sum(bytes_in) AS bytes_in, sum(bytes_out) AS bytes_out, sumIf(requests, cache_status = 'HIT') AS cache_hits, sum(origin_errors) AS origin_errors, sum(security_blocks) AS security_blocks", 'domain_id', 'sum(requests) DESC, domain_id', 'edge_hourly'],
            // A sampled domain's rows are a part of its requests, so its totals come from the rollup.
            'compression' => self::singleDomain($domain) !== null && ! RawRequestRows::partial(self::singleDomain($domain))
                ? ['compression_encoding AS encoding, compression_profile AS profile, compression_fallback AS fallback, count() AS requests, sum(bytes_out) AS delivered_bytes, round(sum(bytes_out * compression_ratio)) AS identity_bytes, greatest(identity_bytes - delivered_bytes, 0) AS bytes_saved, if(identity_bytes = 0, 0, round(bytes_saved / identity_bytes, 6)) AS savings_ratio', 'encoding, profile, fallback', 'bytes_saved DESC, encoding, profile, fallback', 'edge_events']
                : ['compression_encoding AS encoding, compression_profile AS profile, compression_fallback AS fallback, sum(requests) AS requests, sum(compressed_bytes) AS delivered_bytes, round(sum(uncompressed_bytes)) AS identity_bytes, greatest(identity_bytes - delivered_bytes, 0) AS bytes_saved, if(identity_bytes = 0, 0, round(bytes_saved / identity_bytes, 6)) AS savings_ratio', 'encoding, profile, fallback', 'bytes_saved DESC, encoding, profile, fallback', 'edge_compression_hourly'],
            'volume-edges' => ['edge_id, sum(requests) AS requests, sum(bytes_in) AS upload_bytes, sum(bytes_sent) AS download_bytes', 'edge_id', 'download_bytes DESC, edge_id', 'edge_volume_hourly'],
            'volume-cells' => ['cell, edge_id, sum(requests) AS requests, sum(bytes_in) AS upload_bytes, sum(bytes_sent) AS download_bytes', 'cell, edge_id', 'download_bytes DESC, cell, edge_id', 'edge_volume_hourly'],
            'volume-domains' => ['domain_id, sum(requests) AS requests, sum(bytes_in) AS upload_bytes, sum(bytes_sent) AS download_bytes', 'domain_id', 'download_bytes DESC, domain_id', 'edge_volume_hourly'],
            'volume-countries' => ['country, sum(requests) AS requests, sum(bytes_in) AS upload_bytes, sum(bytes_sent) AS download_bytes', 'country', 'download_bytes DESC, country', 'edge_volume_hourly'],
            'security-bands' => ['attack_band, sum(requests) AS requests, sumIf(requests, action != \'allowed\') AS mitigated', 'attack_band', 'attack_band', 'security_hourly'],
            'security-actions' => ['action, sum(requests) AS requests, sumIf(requests, action != \'allowed\') AS mitigated', 'action', 'sum(requests) DESC, action', 'security_hourly'],
            'security-countries' => ['country, sum(requests) AS requests, sumIf(requests, action != \'allowed\') AS mitigated', 'country', 'mitigated DESC, sum(requests) DESC, country', 'security_hourly'],
            'security-asns' => ['asn, sum(requests) AS requests, sumIf(requests, action != \'allowed\') AS mitigated', 'asn', 'mitigated DESC, sum(requests) DESC, asn', 'security_hourly'],
            'security-paths' => ['path, '.RawRequestRows::count($weighted).' AS requests, '.RawRequestRows::count($weighted, "security_action = 'block' OR security_rule != ''").' AS mitigated', 'path', 'mitigated DESC, requests DESC, path', 'edge_events'],
            'security-agents' => ['user_agent, '.RawRequestRows::count($weighted).' AS requests, '.RawRequestRows::count($weighted, "security_action = 'block' OR security_rule != ''").' AS mitigated', 'user_agent', 'mitigated DESC, requests DESC, user_agent', 'edge_events'],
            'dns' => ['qtype, rcode, sum(queries) AS queries', 'qtype, rcode', 'sum(queries) DESC, qtype, rcode', 'dns_hourly'],
            default => throw ValidationException::withMessages(['view' => 'The analytics view is invalid.']),
        };
        if ($view === 'dns') {
            $scope = $this->dnsScopeFor($domain, 'interval_start', true);
        }
        $groupSql = $group === '' ? '' : " GROUP BY {$group}";

        $timeColumn = $table === 'edge_events' ? 'occurred_at' : 'interval_start';
        if ($table === 'edge_events' && str_starts_with($view, 'security-')) {
            $scope .= " AND event_type = 'request'";
        }

        $source = "cdnf.{$table} WHERE {$scope} AND {$timeColumn} >= {from:DateTime64} AND {$timeColumn} < {to:DateTime64}";
        $narrowing = match ($table) {
            'edge_hourly' => $this->dimensionSql('hourly'), 'edge_events' => $this->dimensionSql('raw'), default => '',
        };
        if ($narrowing !== '') {
            $source .= $narrowing;
            $parameters = [...$parameters, ...$this->dimensionParameters($table === 'edge_events' ? 'raw' : 'hourly')];
        }
        $settings = [];
        if ($view === 'security-paths') {
            // Ranked by mitigated requests first, so the candidates are the most mitigated paths and the busiest ones.
            $source = $this->amongBusiest($source, 'path', $weighted
                ? ["topKWeightedIf(1000, 3)(path, sample_weight, security_action = 'block' OR security_rule != '')", 'topKWeighted(1000, 3)(path, sample_weight)']
                : ["topKIf(1000, 3)(path, security_action = 'block' OR security_rule != '')", 'topK(1000, 3)(path)']);
            $settings = $this->twoReads();
        }

        return $this->query("SELECT {$select} FROM {$source}{$groupSql} ORDER BY {$order} LIMIT 1000", $parameters, $settings);
    }

    /**
     * Return the bounded hourly evidence used by the administrator operations
     * overview. Percentile latency is read by responseTimes().
     *
     * @return array<int, array<string, mixed>>
     */
    public function operationalTrafficSeries(Domain|array|null $domain, array $range, ?string $edgeId = null, string $bucket = 'hour'): array
    {
        [$bucketSql, $limit] = $bucket === 'day' ? ['toStartOfDay(interval_start)', 100] : ['toStartOfHour(interval_start)', 169];
        $scope = $this->edgeScope($domain);
        if ($edgeId !== null) {
            $scope .= ' AND edge_id = {edge_id:String}';
        }

        return $this->query(
            "SELECT {$bucketSql} AS bucket,
                sum(requests) AS requests,
                sum(bytes_in) AS bytes_in,
                sum(bytes_out) AS bytes_out,
                sumIf(requests, upper(cache_status) = 'HIT') AS cache_hits,
                sumIf(requests, upper(cache_status) = 'MISS') AS cache_misses,
                sumIf(requests, upper(cache_status) = 'BYPASS') AS cache_bypass,
                sumIf(requests, upper(cache_status) = 'STALE') AS cache_stale,
                sumIf(bytes_out, upper(cache_status) = 'HIT') AS cache_bytes_out,
                sumIf(requests, status >= 400 AND status < 500) AS requests_4xx,
                sumIf(requests, status >= 500 AND status < 600) AS requests_5xx,
                sum(origin_errors) AS origin_errors,
                sum(origin_latency_sum) AS origin_latency_sum_ms,
                sum(origin_latency_samples) AS origin_latency_samples
            FROM cdnf.edge_hourly
            WHERE {$scope} AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64}{$this->dimensionSql('hourly')}
            GROUP BY bucket ORDER BY bucket LIMIT {$limit}",
            array_filter([...$this->parameters($range, $domain), ...$this->dimensionParameters('hourly'), 'edge_id' => $edgeId], fn ($value): bool => $value !== null),
        );
    }

    /** @return array<int, array<string, mixed>> */
    public function operationalDnsSeries(Domain|array|null $domain, array $range): array
    {
        $scope = $this->dnsScopeFor($domain, 'interval_start', true);

        return $this->query(
            "SELECT toStartOfHour(interval_start) AS bucket,
                sum(queries) AS queries,
                sumIf(queries, upper(rcode) = 'NOERROR') AS successful,
                sumIf(queries, upper(rcode) = 'SERVFAIL') AS servfail,
                sumIf(queries, upper(rcode) = 'NXDOMAIN') AS nxdomain,
                sumIf(queries, upper(rcode) NOT IN ('NOERROR', 'SERVFAIL', 'NXDOMAIN')) AS other
            FROM cdnf.dns_hourly
            WHERE {$scope} AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64}
            GROUP BY bucket ORDER BY bucket LIMIT 169",
            $this->parameters($range, $domain),
        );
    }

    /**
     * Detail tables behind a dashboard drill-down. Hourly aggregates cover the whole range; the raw
     * event tables are bounded to the raw window the caller passes. Every query has a small LIMIT.
     *
     * Pass no raw window when request details no longer exist for the range; those tables then have no rows.
     *
     * @return list<array{key: string, title: string, description: string, columns: array<string, string>, rows: list<array<string, mixed>>}>
     */
    public function investigation(Domain|array|null $domain, array $range, ?array $rawRange, string $view, ?string $statusFamily = null): array
    {
        $scope = $this->edgeScope($domain);
        $aggregate = fn (string $select, string $group, string $order, string $extra = '1'): array => $this->query(
            "SELECT {$select} FROM cdnf.edge_hourly WHERE {$scope} AND ({$extra}) AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} GROUP BY {$group} ORDER BY {$order} LIMIT 15",
            $this->parameters($range, $domain),
        );
        $weighted = self::singleDomain($domain) !== null && RawRequestRows::partial(self::singleDomain($domain));
        $raw = function (string $select, string $group, string $order, string $extra = '1', string $source = 'edge_events', ?string $sourceScope = null) use ($domain, $rawRange, $scope, $weighted): array {
            if ($rawRange === null || self::singleDomain($domain) === null) {
                return [];
            }
            $events = "cdnf.{$source} WHERE ".($sourceScope ?? $scope)." AND ({$extra}) AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64}";
            $paths = str_contains($group, 'path');

            return $this->query(
                "SELECT {$select} FROM ".($paths ? $this->amongBusiest($events, "({$group})", [$weighted ? "topKWeighted(100, 10)(({$group}), sample_weight)" : "topK(100, 10)(({$group}))"]) : $events)." GROUP BY {$group} ORDER BY {$order} LIMIT 15",
                $this->parameters($rawRange, $domain),
                $paths ? $this->twoReads() : [],
            );
        };
        $status = match ($statusFamily) {
            '4xx' => 'status >= 400 AND status < 500',
            '5xx' => 'status >= 500 AND status < 600',
            default => '1',
        };
        $window = 'the whole range';
        $hours = $rawRange === null ? 0 : max(1, (int) ceil($rawRange['from']->diffInHours($rawRange['to'])));
        $rawWindow = match (true) {
            self::singleDomain($domain) === null => 'request details, which are read for one domain at a time (select one domain)',
            $hours === 0 => 'request details, which are no longer kept for this range',
            $hours === 1 => 'the last hour of the range',
            default => "the last {$hours} hours of the range",
        };
        if ($rawRange !== null && $weighted) {
            $rawWindow .= ', estimated from sampled rows';
        }
        // Cache results are few, so their share of the listed rows is their share of the range.
        $shares = static function (array $rows): array {
            $total = max(1, array_sum(array_column($rows, 'requests')));

            return array_map(fn (array $row): array => [...$row, 'share' => round(100 * $row['requests'] / $total, 1)], $rows);
        };

        $breakdowns = $view === 'traffic' ? $this->trafficBreakdowns($scope, $status, $this->parameters($range, $domain)) : [];

        return match ($view) {
            'traffic' => [
                ['key' => 'hostnames', 'title' => 'Busiest hostnames', 'description' => "Requests and egress by hostname over {$window}.", 'columns' => ['hostname' => 'Hostname', 'requests' => 'Requests', 'bytes_out' => 'Egress bytes'],
                    'rows' => $breakdowns['hostnames']],
                ['key' => 'status_codes', 'title' => 'Status codes', 'description' => "Responses by HTTP status over {$window}.", 'columns' => ['status' => 'Status', 'requests' => 'Requests'],
                    'rows' => $breakdowns['status_codes']],
                ['key' => 'countries', 'title' => 'Countries', 'description' => "Where requests came from over {$window}.", 'columns' => ['country' => 'Country', 'continent' => 'Continent', 'requests' => 'Requests', 'bytes_out' => 'Egress bytes'],
                    'rows' => $breakdowns['countries']],
                ['key' => 'edges', 'title' => 'Edges', 'description' => "Requests served by each edge over {$window}.", 'columns' => ['edge_id' => 'Edge', 'requests' => 'Requests', 'bytes_out' => 'Egress bytes'],
                    'rows' => $breakdowns['edges']],
                ['key' => 'paths', 'title' => 'Most requested paths', 'description' => "Paths by request count in {$rawWindow}.", 'columns' => ['hostname' => 'Hostname', 'path' => 'Path', 'requests' => 'Requests', 'bytes_out' => 'Egress bytes'],
                    'rows' => $raw('hostname, path, '.RawRequestRows::count($weighted).' AS requests, '.RawRequestRows::sum($weighted, 'bytes_out').' AS bytes_out', 'hostname, path', 'requests DESC', "event_type = 'request' AND {$status}")],
            ],
            'cache' => [
                ['key' => 'outcomes', 'title' => 'Cache outcomes', 'description' => "How requests were answered over {$window}.", 'columns' => ['cache_status' => 'Cache result', 'requests' => 'Requests', 'share' => 'Share', 'bytes_out' => 'Bandwidth'],
                    'rows' => $shares($aggregate('cache_status, sum(requests) AS requests, sum(bytes_out) AS bytes_out', 'cache_status', 'sum(requests) DESC'))],
                ['key' => 'hostnames', 'title' => 'Hostnames with the most misses and bypasses', 'description' => "Hostnames that reached the origin most often over {$window}.", 'columns' => ['hostname' => 'Hostname', 'requests' => 'Uncached requests'],
                    'rows' => $aggregate('hostname, sum(requests) AS requests', 'hostname', 'sum(requests) DESC', "hostname != '' AND upper(cache_status) IN ('MISS', 'BYPASS', 'EXPIRED')")],
                ['key' => 'paths', 'title' => 'Paths that miss or bypass the cache', 'description' => "Candidates for a longer cache time in {$rawWindow}.", 'columns' => ['hostname' => 'Hostname', 'path' => 'Path', 'cache_status' => 'Cache result', 'requests' => 'Requests'],
                    'rows' => $raw('hostname, path, cache_status, '.RawRequestRows::count($weighted).' AS requests', 'hostname, path, cache_status', 'requests DESC', "event_type = 'request' AND upper(cache_status) IN ('MISS', 'BYPASS', 'EXPIRED')")],
            ],
            'origin' => [
                ['key' => 'failures', 'title' => 'Origin failures by hostname', 'description' => "Requests that failed at the origin or returned 5xx in {$rawWindow}.", 'columns' => ['hostname' => 'Hostname', 'failures' => 'Failures', 'origin_error' => 'Most common error'],
                    'rows' => $raw('hostname, '.RawRequestRows::count($weighted).' AS failures, topKIf(1)(origin_error, origin_error != \'\')[1] AS origin_error', 'hostname', 'failures DESC', "event_type = 'request' AND (status >= 500 OR origin_error != '')")],
                ['key' => 'reasons', 'title' => 'Origin error reasons', 'description' => "What the edge recorded when the origin failed, in {$rawWindow}.", 'columns' => ['origin_error' => 'Reason', 'requests' => 'Requests'],
                    'rows' => $raw('origin_error, '.RawRequestRows::count($weighted).' AS requests', 'origin_error', 'requests DESC', "origin_error != ''")],
                ['key' => 'slowest', 'title' => 'Slowest origins', 'description' => "Average origin response time per hostname in {$rawWindow}.", 'columns' => ['hostname' => 'Hostname', 'average_ms' => 'Average (ms)', 'samples' => 'Samples'],
                    'rows' => $raw('hostname, round('.($weighted ? 'avgWeighted(origin_latency_ms, sample_weight)' : 'avg(origin_latency_ms)').') AS average_ms, '.RawRequestRows::count($weighted).' AS samples', 'hostname', 'average_ms DESC', 'origin_latency_ms IS NOT NULL')],
                ['key' => 'failed_paths', 'title' => 'Failed paths', 'description' => "Paths with the most 5xx responses in {$rawWindow}.", 'columns' => ['hostname' => 'Hostname', 'path' => 'Path', 'status' => 'Status', 'requests' => 'Requests'],
                    'rows' => $raw('hostname, path, status, '.RawRequestRows::count($weighted).' AS requests', 'hostname, path, status', 'requests DESC', "event_type = 'request' AND status >= 500")],
            ],
            'dns' => [
                ['key' => 'types', 'title' => 'Query types and responses', 'description' => "DNS answers by type and response code over {$window}.", 'columns' => ['qtype' => 'Type', 'rcode' => 'Response', 'queries' => 'Queries'],
                    'rows' => $this->query('SELECT qtype, rcode, sum(queries) AS queries FROM cdnf.dns_hourly WHERE '.$this->dnsScopeFor($domain, 'interval_start', true).' AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} GROUP BY qtype, rcode ORDER BY sum(queries) DESC LIMIT 15', $this->parameters($range, $domain))],
                ['key' => 'names', 'title' => 'Most queried names', 'description' => "Names queried most in {$rawWindow}.", 'columns' => ['qname' => 'Name', 'qtype' => 'Type', 'queries' => 'Queries'],
                    'rows' => $raw('qname, qtype, count() AS queries', 'qname, qtype', 'queries DESC', '1', 'dns_events', $this->dnsScopeFor($domain, 'occurred_at', false))],
                ['key' => 'failing_names', 'title' => 'Failing names', 'description' => "Names answered with SERVFAIL or REFUSED in {$rawWindow}.", 'columns' => ['qname' => 'Name', 'rcode' => 'Response', 'queries' => 'Queries'],
                    'rows' => $raw('qname, rcode, count() AS queries', 'qname, rcode', 'queries DESC', "upper(rcode) IN ('SERVFAIL', 'REFUSED')", 'dns_events', $this->dnsScopeFor($domain, 'occurred_at', false))],
                ['key' => 'resolvers', 'title' => 'Resolver networks', 'description' => "Countries the queries came from in {$rawWindow}.", 'columns' => ['country' => 'Country', 'queries' => 'Queries'],
                    'rows' => $raw('country, count() AS queries', 'country', 'queries DESC', '1', 'dns_events', $this->dnsScopeFor($domain, 'occurred_at', false))],
            ],
            default => throw ValidationException::withMessages(['view' => 'The analytics view is invalid.']),
        };
    }

    /**
     * The four rollup tables of the traffic drill-down from one read of the hours: one grouping set per table, the busiest 15 of
     * each. Four separate queries read the same rows four times.
     *
     * @return array{hostnames: list<array<string, mixed>>, status_codes: list<array<string, mixed>>, countries: list<array<string, mixed>>, edges: list<array<string, mixed>>}
     */
    private function trafficBreakdowns(string $scope, string $status, array $parameters): array
    {
        $columns = [
            'hostnames' => ['hostname', 'requests', 'bytes_out'], 'status_codes' => ['status', 'requests'],
            'countries' => ['country', 'continent', 'requests', 'bytes_out'], 'edges' => ['edge_id', 'requests', 'bytes_out'],
        ];
        // grouping() is 0 for a column of the row's own set. A request without a hostname is left out of the hostname table only.
        $rows = $this->query("SELECT multiIf(grouping(hostname) = 0, 'hostnames', grouping(status) = 0, 'status_codes', grouping(country) = 0, 'countries', 'edges') AS breakdown,
                hostname, status, country, continent, edge_id, sum(requests) AS requests, sum(bytes_out) AS bytes_out
            FROM cdnf.edge_hourly WHERE {$scope} AND ({$status}) AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64}
            GROUP BY GROUPING SETS ((hostname), (status), (country, continent), (edge_id))
            HAVING grouping(hostname) = 1 OR hostname != ''
            ORDER BY breakdown, sum(requests) DESC LIMIT 15 BY breakdown", $parameters);
        $tables = array_fill_keys(array_keys($columns), []);
        foreach ($rows as $row) {
            if (isset($tables[$row['breakdown'] ?? ''])) {
                $tables[$row['breakdown']][] = array_replace(array_fill_keys($columns[$row['breakdown']], null), array_intersect_key($row, array_flip($columns[$row['breakdown']])));
            }
        }

        return $tables;
    }

    /** Breakdowns of response time and the event columns each one groups by. */
    public const RESPONSE_TIME_DIMENSIONS = ['hostname' => ['hostname'], 'path' => ['hostname', 'path'], 'country' => ['country'], 'edge' => ['edge_id']];

    /** Most groups one response time breakdown returns. */
    public const RESPONSE_TIME_ROWS = 100;

    /** The cache results a response time read can be limited to. */
    public const RESPONSE_TIME_CACHE_RESULTS = ['HIT', 'MISS'];

    /**
     * Every response time measure: the label a reader sees, the unit the stored state counts, and where the state lives.
     * `raw` is the sample condition and the value on a raw event, and `slot` the number of the measure in the histograms of the
     * latency rollup pair. The rollup views repeat both in SQL, so a change here belongs in a new migration of the views in
     * docker/clickhouse/migrations/2026_12_31_response_time_histograms.sql too.
     */
    public const RESPONSE_TIME_MEASURES = [
        'total' => ['label' => 'Total time', 'slot' => 0, 'raw' => ["server_protocol != ''", 'request_time_ms']],
        'ttfb' => ['label' => 'TTFB', 'slot' => 1, 'raw' => ['edge_ttfb_ms IS NOT NULL', 'ifNull(edge_ttfb_ms, 0)']],
        'processing' => ['label' => 'Edge processing', 'slot' => 2, 'raw' => ['edge_ttfb_ms IS NOT NULL AND (upstream_connect_ms IS NULL OR upstream_header_ms IS NOT NULL)', 'toUInt32(greatest(toInt64(ifNull(edge_ttfb_ms, 0)) - toInt64(ifNull(upstream_header_ms, 0)), 0))']],
        'waf' => ['label' => 'WAF', 'slot' => 3, 'raw' => ['waf_processing_us > 0', 'waf_processing_us'], 'microseconds' => true],
        'connect' => ['label' => 'Origin connect', 'slot' => 4, 'raw' => ['ifNull(upstream_connect_ms, 0) > 0', 'ifNull(upstream_connect_ms, 0)']],
        'origin_ttfb' => ['label' => 'Origin TTFB', 'slot' => 5, 'raw' => ['upstream_header_ms IS NOT NULL', 'ifNull(upstream_header_ms, 0)']],
        'origin' => ['label' => 'Origin response', 'slot' => 6, 'raw' => ['origin_latency_ms IS NOT NULL', 'ifNull(origin_latency_ms, 0)']],
        'transfer' => ['label' => 'Content transfer', 'slot' => 7, 'raw' => ['edge_ttfb_ms IS NOT NULL', 'toUInt32(greatest(toInt64(request_time_ms) - toInt64(ifNull(edge_ttfb_ms, 0)), 0))']],
    ];

    /**
     * The quantiles that stand for a percentile state in a histogram, and the share of the requests each one stands for, in
     * half percents. They are close together around the median and above the 90th percentile, which the card shows.
     */
    private const STATE_POINTS = ['0.05' => 20, '0.15' => 20, '0.25' => 20, '0.35' => 20, '0.42' => 8, '0.46' => 8, '0.5' => 8, '0.54' => 8, '0.58' => 8, '0.65' => 20, '0.75' => 20, '0.85' => 20,
        '0.9125' => 5, '0.9375' => 5, '0.955' => 2, '0.965' => 2, '0.975' => 2, '0.9825' => 1, '0.9875' => 1, '0.9925' => 1, '0.9975' => 1];

    /** The columns of the latency rollup pair that held each measure before the histograms: its sample count and its percentile state. */
    private const LATENCY_PAIR_COLUMNS = [
        'ttfb' => ['ttfb_samples', 'edge_ttfb_q'], 'processing' => ['processing_samples', 'edge_processing_q'],
        'transfer' => ['transfer_samples', 'content_transfer_q'], 'connect' => ['connect_samples', 'origin_connect_q'],
        'waf' => ['waf_samples', 'waf_q'],
    ];

    /**
     * P50, P95, and P99 of response time measures with the requests each was measured on. Without a breakdown the answer is
     * one row for the whole scope with every measure. With one, each group carries total time, origin response time, and the
     * measure that ranks the groups. Paths are read from raw events, so that range is at most 24 hours; everything else
     * comes from the rollup histograms.
     *
     * The path breakdown measures only the busiest paths, picked as amongBusiest() describes.
     *
     * A total time is recorded only where the event also carries the protocol: the collector stores 0 for a missing timing,
     * which a sub-millisecond response also has. A missing timing is null and never enters a state, so a measure with no
     * sample reports no requests and null percentiles, never 0. The WAF time is stored in microseconds and reported in
     * milliseconds. A cache result limits every measure to HIT or MISS requests.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @param  string  $order  the measure that ranks the groups (a key of RESPONSE_TIME_MEASURES); groups without a sample of it are left out
     * @param  ?string  $cache  HIT or MISS to read only those requests
     * @return list<array<string, int|string|null>>
     */
    public function responseTimes(Domain|array|null $domain, array $range, ?string $by = null, string $order = 'total', ?string $edgeId = null, ?string $cache = null): array
    {
        return $this->readResponseTimes($domain, $range, $by, $order, $edgeId, $cache, false);
    }

    /**
     * The overall figures and one breakdown. One query reads both from the histograms, because reading them is most of the work.
     * Percentile states cost a merge for each measure and row, so a range that still has them is read with two queries.
     *
     * @return array{overall: array<string, mixed>|null, rows: list<array<string, mixed>>}
     */
    public function responseTimesWithBreakdown(Domain|array|null $domain, array $range, string $by, string $order = 'total', ?string $edgeId = null, ?string $cache = null): array
    {
        if ($by === 'path' || $this->hasResponseTimeStates($range)) {
            return ['overall' => $this->responseTimes($domain, $range, null, 'total', $edgeId, $cache)[0] ?? null, 'rows' => $this->responseTimes($domain, $range, $by, $order, $edgeId, $cache)];
        }
        $rows = $this->readResponseTimes($domain, $range, $by, $order, $edgeId, $cache, true);

        return ['overall' => isset($rows[0]) ? array_diff_key($rows[0], array_flip(self::RESPONSE_TIME_DIMENSIONS[$by])) : null, 'rows' => array_slice($rows, 1)];
    }

    /** With $overall, the first row is every request together and each row has every measure. */
    private function readResponseTimes(Domain|array|null $domain, array $range, ?string $by, string $order, ?string $edgeId, ?string $cache, bool $overall): array
    {
        $keys = $by === null ? [] : (self::RESPONSE_TIME_DIMENSIONS[$by] ?? throw ValidationException::withMessages(['by' => 'The response time breakdown is invalid.']));
        if (! array_key_exists($order, self::RESPONSE_TIME_MEASURES)) {
            throw ValidationException::withMessages(['order' => 'The response time measure is invalid.']);
        }
        if ($cache !== null && ! in_array($cache, self::RESPONSE_TIME_CACHE_RESULTS, true)) {
            throw ValidationException::withMessages(['cache' => 'The cache result is invalid.']);
        }
        $measures = $by === null || $overall ? array_keys(self::RESPONSE_TIME_MEASURES) : array_values(array_unique(['total', 'origin', $order]));
        $scope = $this->edgeScope($domain);
        $parameters = $this->edgeParameters($range, $domain);
        // Only the breakdown by path reads request rows.
        $weighted = in_array('path', $keys, true) && self::singleDomain($domain) !== null && RawRequestRows::anyPartial($domain);
        if ($edgeId !== null) {
            $scope .= ' AND edge_id = {edge_id:String}';
            $parameters['edge_id'] = $edgeId;
        }
        if ($cache !== null) {
            $scope .= ' AND cache_status = {cache_result:String}';
            $parameters['cache_result'] = $cache;
        }
        $levels = '(0.5, 0.95, 0.99)';
        $settings = [];
        $select = [];
        if ($by === 'path') {
            $this->requireSingleDomain($domain, 'Paths');
            if ($range['from']->diffInSeconds($range['to']) > self::RAW_MAX_HOURS * 3600) {
                throw ValidationException::withMessages(['from' => 'Path ranges must be no longer than 24 hours.']);
            }
            foreach ($measures as $measure) {
                [$sample, $value] = self::RESPONSE_TIME_MEASURES[$measure]['raw'];
                $quantiles = $weighted ? "quantilesTDigestWeightedIf{$levels}({$value}, sample_weight, {$sample})" : "quantilesTDigestIf{$levels}({$value}, {$sample})";
                $select[] = RawRequestRows::count($weighted, $sample)." AS {$measure}_requests, {$quantiles} AS {$measure}_quantiles";
            }
            $events = "cdnf.edge_events WHERE {$scope} AND event_type != 'tls' AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64}";
            $sample = self::RESPONSE_TIME_MEASURES[$order]['raw'][0];
            $source = $this->amongBusiest($events, '(hostname, path)', [$weighted
                ? 'topKWeightedIf('.self::RESPONSE_TIME_ROWS.", 10)((hostname, path), sample_weight, {$sample})"
                : 'topKIf('.self::RESPONSE_TIME_ROWS.", 10)((hostname, path), {$sample})"]);
            $settings = $this->twoReads();
        } else {
            [$source, $days] = $this->responseTimeSlots($scope, $range, $keys, $measures);
            $parameters = [...$parameters, ...$days];
            // A row holds up to a few hundred counts, so ClickHouse must not wait for 163,840 rows before it uses a second thread.
            $settings = ['merge_tree_min_rows_for_concurrent_read' => 8192, 'merge_tree_min_bytes_for_concurrent_read' => 1_048_576];
            foreach ($measures as $measure) {
                $slot = self::RESPONSE_TIME_MEASURES[$measure]['slot'];
                // The middle of a step stands for its times, so a percentile is at most 10 percent off; a time of zero has a step of its own.
                $select[] = 'toUInt64(round(sumIf(weight, measure = '.$slot.') / '.array_sum(self::STATE_POINTS).")) AS {$measure}_requests, "
                    ."arrayMap(step -> if(step < 1, step * exp2(0.125), exp2((step - 0.5) / 4)), quantilesExactWeightedIf{$levels}(step, weight, measure = {$slot})) AS {$measure}_quantiles";
            }
        }
        $columns = implode(', ', $keys);
        $grouping = match (true) {
            $by === null => '',
            $overall => " GROUP BY GROUPING SETS (({$columns}), ()) HAVING {$order}_requests > 0 OR grouping({$keys[0]}) = 1 ORDER BY grouping({$keys[0]}) DESC, {$order}_requests DESC, {$columns} LIMIT ".(self::RESPONSE_TIME_ROWS + 1),
            default => " GROUP BY {$columns} HAVING {$order}_requests > 0 ORDER BY {$order}_requests DESC, {$columns} LIMIT ".self::RESPONSE_TIME_ROWS,
        };
        $rows = $this->query('SELECT '.($by === null ? '' : "{$columns}, ").implode(', ', $select)." FROM {$source}{$grouping}", $parameters, $settings);

        return array_map(function (array $row) use ($keys, $measures): array {
            $result = array_intersect_key($row, array_flip($keys));
            foreach ($measures as $measure) {
                $requests = (int) ($row["{$measure}_requests"] ?? 0);
                $divisor = (self::RESPONSE_TIME_MEASURES[$measure]['microseconds'] ?? false) ? 1000 : 1;
                $result["{$measure}_requests"] = $requests;
                foreach (['p50', 'p95', 'p99'] as $index => $percentile) {
                    $value = $row["{$measure}_quantiles"][$index] ?? null;
                    $result["{$measure}_{$percentile}_ms"] = $requests > 0 && is_numeric($value) ? (int) round((float) $value / $divisor) : null;
                }
            }

            return $result;
        }, $rows);
    }

    /**
     * Requests by measure and histogram step for a breakdown, as rows of (keys, measure, step, weight). The weight is a request count
     * times the parts of STATE_POINTS.
     *
     * Adding up the histograms of the latency rollup pair answers a month of thousands of domains; merging as many percentile
     * states does not. Days up to the migration that added the histograms have only states, whose quantiles are read as
     * points instead. That part reads nothing once the range starts after the migration.
     *
     * @param  list<string>  $keys
     * @param  list<string>  $measures
     * @return array{0: string, 1: array<string, string>}
     */
    private function responseTimeSlots(string $scope, array $range, array $keys, array $measures): array
    {
        $points = array_sum(self::STATE_POINTS);
        $names = $keys === [] ? '' : implode(', ', $keys).', ';
        $slotsOf = fn (array $of): string => implode(', ', array_map(fn (string $measure): int => self::RESPONSE_TIME_MEASURES[$measure]['slot'], $of));
        $days = [];
        $counted = function (string $scope, array $measures) use ($names, $points, $slotsOf, $range, &$days, $keys): string {
            [$pair, $days] = $this->hourlyAndDaily('edge_latency', "{$names}timings", $scope, $range);
            // Added up first and split into measures and steps after that: splitting every stored row by a hostname as well is four times slower.
            $slots = $keys === []
                ? "SELECT slot, sum(requests) AS requests FROM ({$pair}) ARRAY JOIN mapKeys(timings) AS slot, mapValues(timings) AS requests GROUP BY slot"
                : "SELECT {$names}slot, requests FROM (SELECT {$names}sumMap(timings) AS timings FROM ({$pair}) GROUP BY ".implode(', ', $keys).') ARRAY JOIN mapKeys(timings) AS slot, mapValues(timings) AS requests';

            // The measure decides the weight instead of filtering, because ClickHouse would check a filter for every entry before adding up.
            return "SELECT {$names}intDiv(slot, 256) AS measure, slot % 256 AS step, if(measure IN ({$slotsOf($measures)}), requests * {$points}, 0) AS weight FROM ({$slots})";
        };
        $since = $this->histogramsSince();
        if ($since === null || ! $this->hasResponseTimeStates($range)) {
            $parts = [$counted($scope, $measures)];
        } else {
            $boundary = "toDateTime('".$since->format('Y-m-d H:i:s')."', 'UTC')";
            $parts = [$counted("{$scope} AND interval_start >= {$boundary}", $measures)];
            // The day of the migration has both: the pair holds each request once, but the traffic rollups hold every state of that day.
            $inPair = array_values(array_diff($measures, ['total', 'origin_ttfb', 'origin']));
            if ($inPair !== []) {
                $parts[] = $counted("{$scope} AND interval_start < {$boundary}", $inPair);
            }
            $levels = '('.implode(', ', array_keys(self::STATE_POINTS)).')';
            $states = [];
            foreach ($measures as $measure) {
                [$samples, $quantiles] = match ($measure) {
                    'total' => ["sumIf(requests, protocol != '')", "quantilesTDigestMergeIf{$levels}(edge_latency_q, protocol != '')"],
                    default => ["sum({$measure}_samples)", "quantilesTDigestMerge{$levels}({$measure}_q)"],
                };
                $states[] = '('.self::RESPONSE_TIME_MEASURES[$measure]['slot'].", {$samples}, arrayMap(value -> toFloat64(value), {$quantiles}))";
            }
            $rollup = $this->responseTimeRollup("{$scope} AND interval_start < {$boundary}", $range, $keys, $measures);
            $parts[] = "SELECT {$names}state.1 AS measure, if(point.1 < 1, 0, 1 + floor(4 * log2(point.1))) AS step, state.2 * point.2 AS weight FROM "
                .'(SELECT '.$names.'['.implode(', ', $states)."] AS states FROM {$rollup}".($keys === [] ? '' : ' GROUP BY '.implode(', ', $keys)).') '
                .'ARRAY JOIN states AS state ARRAY JOIN arrayZip(state.3, ['.implode(', ', self::STATE_POINTS).']) AS point WHERE state.2 > 0';
        }

        return ["(SELECT {$names}toUInt16(measure) AS measure, toUInt16(step) AS step, toUInt64(sum(weight)) AS weight FROM (".implode(' UNION ALL ', $parts).") GROUP BY {$names}measure, step)", $days];
    }

    private function hasResponseTimeStates(array $range): bool
    {
        $since = $this->histogramsSince();

        return $since !== null && $range['from'] < $since;
    }

    /**
     * The first full day with histograms, or null for a database that never had percentile states. The date never changes once the
     * migration has run, so it is asked for at most once an hour.
     */
    private function histogramsSince(): ?CarbonImmutable
    {
        $applied = Cache::get('analytics:histograms-applied');
        if (! is_string($applied)) {
            $applied = (string) ($this->query("SELECT toString(toTimeZone(max(applied_at), 'UTC')) AS applied FROM cdnf.schema_migrations "
                ."WHERE name = '2026_12_31_response_time_histograms.sql' HAVING count() > 0", [])[0]['applied'] ?? '');
            Cache::put('analytics:histograms-applied', $applied, $applied === '' ? 60 : 3600);
        }

        return $applied === '' ? null : CarbonImmutable::parse($applied, 'UTC')->startOfDay()->addDay();
    }

    /**
     * The percentile states the rollups kept before the histograms. The traffic rollup and the latency pair are read only for the
     * measures that need them. A measure whose state is in the traffic rollup but whose sample count is in the pair (origin
     * first byte) reads both and merges them by the breakdown keys.
     *
     * @param  list<string>  $keys
     * @param  list<string>  $measures
     */
    private function responseTimeRollup(string $scope, array $range, array $keys, array $measures): string
    {
        // Each column is [name, expression in the traffic rollup, expression in the latency pair]; null means that table has none,
        // so its reads supply an empty value and both reads of a union have the same columns in the same order.
        $empty = "arrayReduce('quantilesTDigestState(0.5, 0.95, 0.99)', CAST([], 'Array(UInt32)'))";
        $columns = [];
        foreach ($measures as $measure) {
            array_push($columns, ...match ($measure) {
                'total' => [['protocol', 'protocol', null, "''"], ['requests', 'requests', null, '0'], ['edge_latency_q', 'edge_latency_q', null, $empty]],
                'origin' => [['origin_samples', 'origin_latency_samples', null, '0'], ['origin_q', 'origin_latency_q', null, $empty]],
                'origin_ttfb' => [['origin_ttfb_q', 'ttfb_q', null, $empty], ['origin_ttfb_samples', null, 'origin_ttfb_samples', '0']],
                default => [["{$measure}_samples", null, self::LATENCY_PAIR_COLUMNS[$measure][0], '0'], ["{$measure}_q", null, self::LATENCY_PAIR_COLUMNS[$measure][1], $empty]],
            });
        }
        $list = fn (int $table): string => implode(', ', [...$keys, ...array_map(fn (array $column): string => ($column[$table] ?? $column[3]).' AS '.$column[0], $columns)]);
        $parts = [];
        if (array_intersect($measures, ['total', 'origin', 'origin_ttfb']) !== []) {
            $parts[] = $this->hourlyAndDaily('edge_traffic', $list(1), $scope, $range)[0];
        }
        if (array_diff($measures, ['total', 'origin']) !== []) {
            $parts[] = $this->hourlyAndDaily('edge_latency', $list(2), $scope, $range)[0];
        }

        return '('.implode(' UNION ALL ', $parts).')';
    }

    /**
     * A read of an hourly rollup and its daily one. The hourly rollup holds the whole range. Past two days the whole UTC days in
     * the middle come from the daily rollup, which has up to 24 times fewer rows, so both ends keep the hourly boundaries.
     *
     * @return array{0: string, 1: array<string, string>}
     */
    private function hourlyAndDaily(string $table, string $select, string $scope, array $range): array
    {
        $within = 'interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64}';
        if ($range['from']->diffInSeconds($range['to']) <= 2 * 86400) {
            return ["SELECT {$select} FROM cdnf.{$table}_hourly WHERE {$scope} AND {$within}", []];
        }
        $days = 'interval_start >= {first_day:DateTime} AND interval_start < {last_day:DateTime}';
        $from = $range['from']->utc();
        $firstDay = $from->equalTo($from->startOfDay()) ? $from : $from->startOfDay()->addDay();

        return ["SELECT {$select} FROM cdnf.{$table}_hourly WHERE {$scope} AND {$within} AND NOT ({$days}) UNION ALL SELECT {$select} FROM cdnf.{$table}_daily WHERE {$scope} AND {$days}",
            ['first_day' => $firstDay->format('Y-m-d H:i:s'), 'last_day' => $range['to']->utc()->startOfDay()->format('Y-m-d H:i:s')]];
    }

    public function topUrls(Domain|array $domain, array $range): array
    {
        $this->requireSingleDomain($domain, 'Paths');
        $weighted = RawRequestRows::anyPartial($domain);
        $events = 'cdnf.edge_events WHERE '.$this->edgeScope($domain).' AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64}'.$this->dimensionSql('raw');

        return $this->query('SELECT path, '.RawRequestRows::count($weighted).' AS requests, '.RawRequestRows::sum($weighted, 'bytes_out').' AS bytes_out FROM '.$this->amongBusiest($events, 'path', [$weighted ? 'topKWeighted(100, 10)(path, sample_weight)' : 'topK(100, 10)(path)']).' GROUP BY path ORDER BY requests DESC, path LIMIT 100', [...$this->parameters($range, $domain), ...$this->dimensionParameters('raw')], $this->twoReads());
    }

    /**
     * Grouping every distinct path of a busy day exceeds the query memory limit. Bounded sketches pick the busiest values
     * first and only their rows are grouped, so the counts of what is listed stay exact.
     *
     * @param  list<string>  $sketches
     */
    private function amongBusiest(string $events, string $key, array $sketches): string
    {
        $busiest = count($sketches) === 1 ? $sketches[0] : 'arrayConcat('.implode(', ', $sketches).')';

        return "{$events} AND {$key} IN (SELECT arrayJoin({$busiest}) FROM {$events})";
    }

    /** The sketch pass reads the window a second time, which must not halve the events a window may hold. */
    private function twoReads(): array
    {
        return ['max_rows_to_read' => 2 * (int) config('services.clickhouse.max_rows_to_read')];
    }

    public function logs(Domain|array|null $domain, array $range, string $stream, ?string $cursor, ?string $statusFamily = null, ?LogFilters $filters = null): array
    {
        $decoded = $this->decodeCursor($cursor);
        $filters ??= LogFilters::none();
        $parameters = [...$this->parameters($range, $domain), ...$filters->parameters(), 'cursor_time' => $decoded['occurred_at'] ?? '9999-12-31 23:59:59.999', 'cursor_id' => $decoded['event_id'] ?? 'ffffffff-ffff-ffff-ffff-ffffffffffff'];
        $scope = $this->edgeScope($domain);
        $cursorSql = '(occurred_at, event_id) < ({cursor_time:DateTime64}, {cursor_id:UUID})';
        if ($stream === 'dns') {
            $scope = $this->dnsScopeFor($domain, 'occurred_at', false);
            $rows = $this->query("SELECT occurred_at, event_id, domain_id, zone, qname, qtype, rcode, client_ip, dns_cluster, country, continent, outcome FROM cdnf.dns_events WHERE {$scope} AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND {$cursorSql} AND {$filters->sql()} ORDER BY occurred_at DESC, event_id DESC LIMIT 101", $parameters);
        } else {
            $filter = match ($stream) {
                'errors' => "status >= 500 OR origin_error != '' OR tls_error != ''",
                'security' => "security_action = 'block' OR waf_action IN ('detect', 'block', 'excluded') OR upload_verdict IN ('detected', 'blocked', 'unsupported', 'timed_out', 'failed')",
                'edges' => "event_type IN ('deployment', 'health')",
                'requests' => "event_type = 'request'",
                default => throw ValidationException::withMessages(['stream' => 'The log stream is invalid.']),
            };
            $statusFilter = match ($statusFamily) {
                null => null,
                '4xx' => 'status >= 400 AND status < 500',
                '5xx' => 'status >= 500 AND status < 600',
                default => throw ValidationException::withMessages(['status_family' => 'The HTTP status family is invalid.']),
            };
            if ($statusFilter !== null) {
                $filter = $stream === 'errors' && $statusFamily === '4xx'
                    ? $statusFilter
                    : "({$filter}) AND {$statusFilter}";
            }
            $weight = RawRequestRows::anyPartial($domain) ? ', sample_weight' : '';
            $rows = $this->query("SELECT occurred_at, event_id, domain_id, hostname, method, path, status, bytes_in, bytes_out, cache_status, origin_latency_ms, origin_error, tls_error, security_action, security_reason, edge_id, client_ip, country, continent, event_type, compression_encoding, compression_ratio, compression_profile, compression_fallback, waf_profile, waf_rule_id, waf_score, waf_action, waf_processing_us, waf_body_limit, waf_exclusion_id, waf_engine, upload_verdict, upload_reason, upload_engine, challenge_stage, challenge_solve_ms{$weight} FROM cdnf.edge_events WHERE {$scope} AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND {$cursorSql} AND ({$filter}) AND {$filters->sql()} ORDER BY occurred_at DESC, event_id DESC LIMIT 101", $parameters);
        }
        $hasMore = count($rows) > 100;
        $rows = array_slice($rows, 0, 100);
        foreach ($rows as &$row) {
            if (isset($row['client_ip'])) {
                $row['client_ip'] = $this->maskAddress((string) $row['client_ip']);
            }
        }
        $last = end($rows);

        return ['items' => $rows, 'next_cursor' => $hasMore && is_array($last) ? $this->encodeCursor($last) : null];
    }

    /** Mitigated requests one page returns; the list pages through the whole window with a cursor. */
    public const MITIGATIONS_PAGE = 100;

    /**
     * Mitigated requests of one domain, newest first: blocked, challenged, or logged by a rule. Only stored request events can be
     * listed, so the list is bounded by the event retention and by the range (24 hours at most). It pages with a cursor over
     * (occurred_at, event_id), so a page costs the same wherever it sits in the window. Every row carries its decision trace.
     *
     * @param  array{action?: ?string, rule?: ?string, reason?: ?string, score_max?: ?int, path?: ?string, country?: ?string, asn?: ?int, user_agent?: ?string, request_id?: ?string, client_key?: ?string}  $filters
     * @return array{items: list<array<string, mixed>>, next_cursor: ?string}
     */
    public function mitigations(Domain $domain, array $range, array $filters, ?string $cursor = null, int $limit = self::MITIGATIONS_PAGE): array
    {
        $limit = max(1, min(self::MITIGATIONS_PAGE, $limit));
        $decoded = $this->decodeCursor($cursor);
        $parameters = [...$this->parameters($range, $domain), 'limit' => $limit + 1,
            'cursor_time' => $decoded['occurred_at'] ?? '9999-12-31 23:59:59.999', 'cursor_id' => $decoded['event_id'] ?? 'ffffffff-ffff-ffff-ffff-ffffffffffff'];
        $where = ["event_type = 'request'", "(security_action = 'block' OR security_rule != '')", '(occurred_at, event_id) < ({cursor_time:DateTime64}, {cursor_id:UUID})'];
        $equals = ['rule' => ['security_rule', 'String'], 'reason' => ['security_reason', 'String'], 'country' => ['country', 'String'], 'request_id' => ['request_id', 'String'], 'client_key' => ['client_key', 'String']];
        foreach ($equals as $name => [$column, $type]) {
            if (filled($filters[$name] ?? null)) {
                $where[] = "{$column} = {{$name}:{$type}}";
                $parameters[$name] = (string) $filters[$name];
            }
        }
        foreach (['path' => 'path', 'user_agent' => 'user_agent'] as $name => $column) {
            if (filled($filters[$name] ?? null)) {
                $where[] = "positionCaseInsensitiveUTF8({$column}, {{$name}:String}) > 0";
                $parameters[$name] = (string) $filters[$name];
            }
        }
        if (filled($filters['asn'] ?? null)) {
            $where[] = 'asn = {asn:UInt32}';
            $parameters['asn'] = (int) $filters['asn'];
        }
        if (filled($filters['score_max'] ?? null)) {
            $where[] = 'attack_score BETWEEN 1 AND {score_max:UInt8}';
            $parameters['score_max'] = (int) $filters['score_max'];
        }
        $where[] = match ($filters['action'] ?? null) {
            'blocked' => "security_action = 'block'",
            'logged' => "security_action != 'block'",
            default => '1',
        };
        $rows = $this->query('SELECT occurred_at, event_id, hostname, method, path, status, security_action, security_reason, security_rule, shadow_rule, request_rule, waf_rule_ids, waf_score, client_key, snapshot_sequence, attack_score, attack_score_sqli, attack_score_xss, attack_score_rce, country, asn, user_agent, request_id, client_ip FROM cdnf.edge_events WHERE '.$this->edgeScope($domain).' AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND '.implode(' AND ', $where).' ORDER BY occurred_at DESC, event_id DESC LIMIT {limit:UInt32}', $parameters);
        $hasMore = count($rows) > $limit;
        $rows = array_slice($rows, 0, $limit);
        foreach ($rows as &$row) {
            $row['client_ip'] = $this->maskAddress((string) ($row['client_ip'] ?? ''));
            $row['trace'] = DecisionTrace::of($row);
        }
        unset($row);
        $last = end($rows);

        return ['items' => $rows, 'next_cursor' => $hasMore && is_array($last) ? $this->encodeCursor($last) : null];
    }

    /** Stored request events one investigation lists, and values in each of its breakdowns. */
    public const SUBJECT_EVENTS = 50;

    private const SUBJECT_TOP = 10;

    /** Columns an investigation breaks its requests down by. */
    public const SUBJECT_BREAKDOWNS = ['domain_id', 'country', 'asn', 'path', 'client_ip'];

    /** Addresses read before they are masked and added together. */
    private const SUBJECT_ADDRESSES = 200;

    /** A grouping of more distinct addresses and paths than this memory holds spills to disk instead of failing. */
    private const SUBJECT_SPILL_BYTES = 67_108_864;

    /**
     * Totals of the requests one investigated subject made or received in one bounded window of stored events, and the most
     * frequent values of the asked columns, from one read of those events. The domains are the viewer's scope: null for the
     * whole platform, an empty list for none. Client addresses are masked before they are returned, and addresses of one
     * masked network are added together.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @param  list<value-of<self::SUBJECT_BREAKDOWNS>>  $columns
     * @return array{totals: array{requests: int, blocked: int, errors: int, bytes_sent: int, addresses: int, first_seen: ?string, last_seen: ?string}, breakdowns: array<string, list<array{value: string, requests: int, blocked: int}>>}
     */
    public function subjectTraffic(Domain|array|null $domain, array $range, Subject $subject, array $columns): array
    {
        abort_unless(array_diff($columns, self::SUBJECT_BREAKDOWNS) === [], 422);
        [$source, $parameters, $weighted] = $this->subjectSource($domain, $range, $subject);
        // One grouping without a column is the totals; a value that belongs to a grouping has its column as the kind.
        $sets = implode(', ', ['()', ...array_map(fn (string $column): string => "({$column})", $columns)]);
        $pick = fn (callable $value): string => $columns === [] ? "''" : 'multiIf('.implode(', ', array_map(fn (string $column): string => "grouping({$column}) = 1, ".$value($column), $columns)).", '')";
        $rows = $this->query('SELECT '.$pick(fn (string $column): string => "'{$column}'").' AS kind, '.$pick(fn (string $column): string => "toString({$column})").' AS value, '
            .RawRequestRows::count($weighted).' AS requests, '.RawRequestRows::count($weighted, "security_action = 'block'").' AS blocked, '.RawRequestRows::count($weighted, 'status >= 500').' AS errors, '
            .RawRequestRows::sum($weighted, 'bytes_sent').' AS sent_bytes, uniq(client_ip) AS addresses, toString(min(occurred_at)) AS first_seen, toString(max(occurred_at)) AS last_seen '
            ."FROM {$source} GROUP BY GROUPING SETS ({$sets}) ORDER BY requests DESC, value LIMIT {limit:UInt16} BY kind",
            [...$parameters, 'limit' => self::SUBJECT_ADDRESSES], ['max_bytes_before_external_group_by' => self::SUBJECT_SPILL_BYTES, 'max_bytes_before_external_sort' => self::SUBJECT_SPILL_BYTES,
                'force_grouping_standard_compatibility' => 0]);

        $totals = ['requests' => 0, 'blocked' => 0, 'errors' => 0, 'bytes_sent' => 0, 'addresses' => 0, 'first_seen' => null, 'last_seen' => null];
        $breakdowns = array_fill_keys($columns, []);
        foreach ($rows as $row) {
            if ((int) $row['requests'] === 0) {
                continue;
            }
            if ($row['kind'] === '') {
                $totals = ['requests' => (int) $row['requests'], 'blocked' => (int) $row['blocked'], 'errors' => (int) $row['errors'], 'bytes_sent' => (int) $row['sent_bytes'],
                    'addresses' => (int) $row['addresses'], 'first_seen' => (string) $row['first_seen'], 'last_seen' => (string) $row['last_seen']];

                continue;
            }
            $value = $row['kind'] === 'client_ip' ? $this->maskAddress((string) $row['value']) : (string) $row['value'];
            $breakdowns[$row['kind']][$value] ??= ['value' => $value, 'requests' => 0, 'blocked' => 0];
            $breakdowns[$row['kind']][$value]['requests'] += (int) $row['requests'];
            $breakdowns[$row['kind']][$value]['blocked'] += (int) $row['blocked'];
        }

        return ['totals' => $totals, 'breakdowns' => array_map(function (array $values): array {
            usort($values, fn (array $a, array $b): int => $b['requests'] <=> $a['requests']);

            return array_slice($values, 0, self::SUBJECT_TOP);
        }, $breakdowns)];
    }

    /**
     * What the edge did to a subject's requests where a rule or a protection spoke: blocks, challenges, logged and shadow matches.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @return list<array{action: string, reason: string, rule: string, domain_id: int, requests: int}>
     */
    public function subjectDecisions(Domain|array|null $domain, array $range, Subject $subject): array
    {
        [$source, $parameters, $weighted] = $this->subjectSource($domain, $range, $subject);
        $rows = $this->query('SELECT security_action, security_reason, security_rule, shadow_rule, domain_id, '.RawRequestRows::count($weighted).' AS requests '
            ."FROM {$source} AND (security_action = 'block' OR security_rule != '' OR shadow_rule != '') "
            .'GROUP BY security_action, security_reason, security_rule, shadow_rule, domain_id ORDER BY requests DESC, security_reason, domain_id LIMIT {limit:UInt16}', [...$parameters, 'limit' => 25]);

        return array_map(fn (array $row): array => ['action' => (string) $row['security_action'], 'reason' => (string) $row['security_reason'],
            'rule' => (string) ($row['security_rule'] !== '' ? $row['security_rule'] : $row['shadow_rule']), 'domain_id' => (int) $row['domain_id'], 'requests' => (int) $row['requests']], $rows);
    }

    /**
     * The newest stored requests of a subject, client addresses masked.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @return list<array<string, mixed>>
     */
    public function subjectRequests(Domain|array|null $domain, array $range, Subject $subject): array
    {
        [$source, $parameters] = $this->subjectSource($domain, $range, $subject);
        if ($domain === null && in_array($subject->type, ['network', 'asn'], true)) {
            // The sorted copies of the events hold no request ID, so the newest rows are found there and then read by the table's key.
            $newest = "(domain_id, occurred_at) GLOBAL IN (SELECT domain_id, occurred_at FROM {$source} ORDER BY occurred_at DESC LIMIT {limit:UInt16} WITH TIES)";
            $source = str_replace('cdnf.edge_events WHERE', "cdnf.edge_events PREWHERE {$newest} WHERE", $source);
        }
        $rows = $this->query('SELECT occurred_at, request_id, domain_id, hostname, method, path, status, security_action, security_reason, security_rule, client_ip, country, asn '
            ."FROM {$source} ORDER BY occurred_at DESC, event_id DESC LIMIT {limit:UInt16}", [...$parameters, 'limit' => self::SUBJECT_EVENTS]);

        return array_map(function (array $row): array {
            $row['client_ip'] = $this->maskAddress((string) $row['client_ip']);
            $row['status'] = (int) $row['status'];
            $row['domain_id'] = (int) $row['domain_id'];
            $row['asn'] = (int) $row['asn'];

            return $row;
        }, $rows);
    }

    /**
     * How many DNS queries an address or network sent to the platform's nameservers, for the viewer's zones.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     */
    public function subjectDnsQueries(Domain|array|null $domain, array $range, Subject $subject): int
    {
        [$match, $matched] = $this->subjectMatch($subject);
        $row = $this->query("SELECT count() AS queries FROM cdnf.dns_events WHERE {$this->dnsScopeFor($domain, 'occurred_at', false)} AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND {$match}",
            [...$this->parameters($range, $domain), ...$matched])[0] ?? [];

        return (int) ($row['queries'] ?? 0);
    }

    /** @return array{0: string, 1: array<string, mixed>, 2: bool} the FROM and WHERE of a subject's requests, its parameters, and whether rows are sampled */
    private function subjectSource(Domain|array|null $domain, array $range, Subject $subject): array
    {
        [$match, $matched] = $this->subjectMatch($subject);
        $scope = $this->edgeScope($domain);
        if ($subject->type === 'domain') {
            $matched['subject_zone'] = (string) self::singleDomain($domain)?->name;
        }

        return ["cdnf.edge_events WHERE {$scope} AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND event_type = 'request' AND {$match}",
            [...$this->parameters($range, $domain), ...$matched], RawRequestRows::anyPartial($domain)];
    }

    /** @return array{0: string, 1: array<string, string|int>} the condition that makes a stored event part of the subject */
    private function subjectMatch(Subject $subject): array
    {
        if ($subject->type === 'address') {
            // Equality keeps the address index usable; a network is compared as numbers.
            return ['client_ip = {subject_address:String}', ['subject_address' => $subject->value]];
        }
        if ($subject->type === 'network') {
            [$first, $last] = $subject->bounds();
            // The stored events have a copy sorted by this expression, in which an IPv4 address is an IPv4-mapped IPv6 one.
            $mapped = $subject->family() === 4 ? '::ffff:' : '';
            $family = $subject->family() === 4 ? "position(client_ip, ':') = 0" : "position(client_ip, ':') > 0";

            return ["({$family} AND toIPv6OrDefault(client_ip) BETWEEN toIPv6({subject_first:String}) AND toIPv6({subject_last:String}))",
                ['subject_first' => $mapped.$first, 'subject_last' => $mapped.$last]];
        }

        return match ($subject->type) {
            'asn' => ['asn = {subject_asn:UInt32}', ['subject_asn' => (int) $subject->asn]],
            'request' => ['request_id = {subject_request:String}', ['subject_request' => $subject->value]],
            'url' => ['hostname = {subject_host:String} AND path = {subject_path:String}', ['subject_host' => (string) $subject->host, 'subject_path' => (string) $subject->path]],
            // The caller scopes to the domain; a name below it narrows to that hostname.
            default => ['({subject_host:String} = {subject_zone:String} OR hostname = {subject_host:String})', ['subject_host' => (string) $subject->host, 'subject_zone' => '']],
        };
    }

    /** Values in each table of the Investigate summary. */
    public const REFUSED_TOP = 5;

    /** What a visitor who was asked for a browser check is recorded with. The edge stores it as a block; the visitor was challenged. */
    private const CHALLENGED = "('challenge_required', 'challenge_invalid', 'challenge_token_limited')";

    /** Reasons that end a request because of the rule named in security_rule. With any other reason, that rule only logged it. */
    private const RULE_REASONS = "('custom_rule_block', 'custom_rule_rate_limited', 'platform_rule_block', 'platform_rule_rate_limited', 'virtual_patch_block', 'listed_network_block', 'waf_block', 'challenge_required', 'challenge_invalid', 'challenge_token_limited')";

    /** The rows one summary query may read: the most the telemetry profile allows. The time limit is the bound that matters. */
    private const REFUSED_MAX_ROWS = 50_000_000;

    /**
     * Requests, blocked and challenged of the last 24 hours, and of the same clock hours a day earlier. Requests let through and
     * refused requests each have a small rollup, so neither the security rollup nor stored events are read. The running hour is
     * compared with the same share of that hour yesterday, so a quiet minute after the hour is not a drop.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @return array{requests: array{now: int, before: int}, blocked: array{now: int, before: int}, challenged: array{now: int, before: int}}
     */
    public function refusalTotals(Domain|array|null $domain, CarbonImmutable $to): array
    {
        $range = self::coveringHours($to->subDay(), $to);
        $share = $to->utc()->startOfHour()->diffInSeconds($to->utc()) / 3600;
        $hours = "{$this->edgeScope($domain)} AND interval_start >= {day_before:DateTime64} AND interval_start < {to:DateTime64}";
        $rows = $this->query('SELECT outcome, sumIf(requests, interval_start >= {from:DateTime64}) AS shown, sumIf(requests, interval_start < {from:DateTime64}) AS earlier, sumIf(requests, interval_start = {from:DateTime64}) AS partial '
            ."FROM (SELECT 'passed' AS outcome, interval_start, requests FROM cdnf.edge_usage_hourly WHERE {$hours} "
            .'UNION ALL SELECT if(reason IN '.self::CHALLENGED.", 'challenged', 'blocked') AS outcome, interval_start, requests FROM cdnf.refused_hourly WHERE {$hours}) GROUP BY outcome",
            [...$this->parameters($range, $domain), 'day_before' => $range['from']->subDay()->format('Y-m-d H:i:s.u')], ['max_rows_to_read' => self::REFUSED_MAX_ROWS]);
        $totals = array_fill_keys(['requests', 'blocked', 'challenged'], ['now' => 0, 'before' => 0]);
        foreach ($rows as $row) {
            foreach (['requests', (string) $row['outcome']] as $name) {
                if (isset($totals[$name])) {
                    $totals[$name]['now'] += (int) $row['shown'];
                    $totals[$name]['before'] += (int) $row['earlier'] + (int) round((int) $row['partial'] * $share);
                }
            }
        }

        return $totals;
    }

    /**
     * The client networks, hostnames, AS numbers and rules with the most blocked or challenged requests of the last 24 hours,
     * from one read of the rollup of refused requests. Client addresses are masked in the query, so the addresses of one
     * network count as one value.
     *
     * A rule is its reference (see rule_ref), 'rate_limit' or 'challenge' where no rule asked for it, else the edge's reason.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @return array{network: list<array{value: string, blocked: int, challenged: int, domain_id: int}>, hostname: list<array{value: string, blocked: int, challenged: int, domain_id: int}>, asn: list<array{value: string, blocked: int, challenged: int, domain_id: int}>, rule: list<array{value: string, blocked: int, challenged: int, domain_id: int}>}
     */
    public function refusedRequests(Domain|array|null $domain, CarbonImmutable $to): array
    {
        $network = "multiIf(isIPv4String(client_ip), toString(tupleElement(IPv4CIDRToRange(toIPv4OrDefault(client_ip), {bits4:UInt8}), 1)), isIPv6String(client_ip), toString(tupleElement(IPv6CIDRToRange(toIPv6OrDefault(client_ip), {bits6:UInt8}), 1)), '')";
        $ruleName = "multiIf(rule != '' AND reason IN ".self::RULE_REASONS.", toString(rule), reason IN ('client_rate_exceeded', 'domain_rate_exceeded', 'client_temporarily_blocked'), 'rate_limit', is_challenge, 'challenge', toString(reason))";
        $settings = app(PlatformSettings::class);
        $rows = $this->query('SELECT tupleElement(entry, 1) AS kind, tupleElement(entry, 2) AS value, sumIf(requests, NOT is_challenge) AS blocked, sumIf(requests, is_challenge) AS challenged, any(domain_id) AS owner '
            .'FROM (SELECT domain_id, requests, reason IN '.self::CHALLENGED." AS is_challenge, arrayJoin([('network', {$network}), ('hostname', hostname), ('asn', if(asn = 0, '', toString(asn))), ('rule', {$ruleName})]) AS entry FROM cdnf.refused_hourly "
            ."WHERE {$this->edgeScope($domain)} AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64}) "
            ."WHERE value != '' GROUP BY kind, value ORDER BY blocked + challenged DESC, value LIMIT {limit:UInt8} BY kind",
            [...$this->parameters(self::coveringHours($to->subDay(), $to), $domain), 'bits4' => $settings->integer('telemetry', 'ipv4_mask_bits'), 'bits6' => $settings->integer('telemetry', 'ipv6_mask_bits'), 'limit' => self::REFUSED_TOP], ['max_rows_to_read' => self::REFUSED_MAX_ROWS]);
        $top = fn (string $kind): array => $this->refusedRows(array_values(array_filter($rows, fn (array $row): bool => $row['kind'] === $kind)));

        return ['network' => array_map(fn (array $row): array => [...$row, 'value' => $this->maskAddress($row['value'])], $top('network')), 'hostname' => $top('hostname'), 'asn' => $top('asn'), 'rule' => $top('rule')];
    }

    /** @return list<array{value: string, blocked: int, challenged: int, domain_id: int}> */
    private function refusedRows(array $rows): array
    {
        return array_map(fn (array $row): array => ['value' => (string) $row['value'], 'blocked' => (int) $row['blocked'], 'challenged' => (int) $row['challenged'], 'domain_id' => (int) ($row['owner'] ?? 0)], $rows);
    }

    /** Most episodes one answer lists, and the most minutes one window can hold (24 hours). */
    public const EPISODES_LISTED = 20;

    /**
     * Blocked requests of a domain by minute, oldest first, for grouping into attack episodes. One row per minute that had any.
     *
     * @return list<array{minute: string, blocked: int}>
     */
    public function blockedMinutes(Domain $domain, array $range): array
    {
        $rows = $this->query("SELECT toString(toStartOfMinute(occurred_at)) AS minute, count() AS blocked FROM cdnf.edge_events WHERE {$this->edgeScope($domain)} AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND event_type = 'request' AND security_action = 'block' GROUP BY minute ORDER BY minute LIMIT 1441", $this->parameters($range, $domain));

        return array_map(fn (array $row): array => ['minute' => (string) $row['minute'], 'blocked' => (int) $row['blocked']], $rows);
    }

    /**
     * The most frequent client keys, paths, or rules among the blocked requests of a window, five at most.
     *
     * @param  'client_key'|'path'|'security_rule'  $dimension
     * @return list<array{value: string, blocked: int}>
     */
    public function topBlocked(Domain $domain, array $range, string $dimension, int $limit = 5): array
    {
        return $this->blockedBreakdown($domain, $range, $dimension, $limit)['rows'];
    }

    /**
     * The same top values as topBlocked, plus how many blocked requests carry no value in that column. A request refused by a
     * rate limit or a challenge never sets a rule, so those requests would otherwise vanish from the breakdown. One query: the
     * empty group sorts first, then the most frequent values, and the extra row of the limit makes room for it.
     *
     * @param  'client_key'|'path'|'security_rule'  $dimension
     * @return array{rows: list<array{value: string, blocked: int}>, unattributed: int}
     */
    public function blockedBreakdown(Domain $domain, array $range, string $dimension, int $limit = 5): array
    {
        abort_unless(in_array($dimension, ['client_key', 'path', 'security_rule'], true), 422);
        $limit = max(1, min(20, $limit));
        $source = "cdnf.edge_events WHERE {$this->edgeScope($domain)} AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND event_type = 'request' AND security_action = 'block'";
        $paths = $dimension === 'path';
        if ($paths) {
            $source = $this->amongBusiest($source, 'path', ['topK(100, 10)(path)']);
        }
        $rows = $this->query("SELECT {$dimension} AS value, count() AS blocked FROM {$source} GROUP BY value ORDER BY value = '' DESC, blocked DESC, value LIMIT {limit:UInt8}", [...$this->parameters($range, $domain), 'limit' => $limit + 1], $paths ? $this->twoReads() : []);
        $unattributed = 0;
        $named = [];
        foreach ($rows as $row) {
            if ((string) $row['value'] === '') {
                $unattributed = (int) $row['blocked'];

                continue;
            }
            $named[] = ['value' => (string) $row['value'], 'blocked' => (int) $row['blocked']];
        }

        return ['rows' => array_slice($named, 0, $limit), 'unattributed' => $unattributed];
    }

    /** Most false-positive candidates one answer lists. */
    public const CANDIDATES_LISTED = 20;

    /**
     * Client keys that were blocked and then solved a challenge. A person who is blocked by a rule and then proves to be a browser is
     * a candidate for a rule that is too broad. The challenge prompt itself is not a block here, because being asked is how the
     * challenge works. A key is one client on one edge, so the same person can appear once for each edge. Each candidate names the
     * rule (or reason) that blocked it most. Read from stored events of one bounded window, never from the request path.
     *
     * @return list<array{client_key: string, blocked: int, solved: int, first_blocked: string, last_solved: string, top_rule: string}>
     */
    public function falsePositiveCandidates(Domain $domain, array $range): array
    {
        $blocked = "(security_action = 'block' AND security_reason NOT IN ('challenge_required', 'challenge_invalid', 'challenge_token_limited'))";
        $solved = "(security_reason = 'challenge_solved')";
        $rows = $this->query("SELECT client_key, countIf({$blocked}) AS blocked_requests, countIf({$solved}) AS solved_challenges, toString(minIf(occurred_at, {$blocked})) AS first_blocked, toString(maxIf(occurred_at, {$solved})) AS last_solved, arrayElement(topKIf(1)(if(security_rule != '', security_rule, security_reason), {$blocked}), 1) AS top_rule FROM cdnf.edge_events WHERE {$this->edgeScope($domain)} AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND event_type = 'request' AND client_key != '' GROUP BY client_key HAVING blocked_requests > 0 AND solved_challenges > 0 AND maxIf(occurred_at, {$solved}) > minIf(occurred_at, {$blocked}) ORDER BY blocked_requests DESC, client_key LIMIT {limit:UInt8}", [...$this->parameters($range, $domain), 'limit' => self::CANDIDATES_LISTED]);

        return array_map(fn (array $row): array => [
            'client_key' => (string) $row['client_key'], 'blocked' => (int) $row['blocked_requests'], 'solved' => (int) $row['solved_challenges'],
            'first_blocked' => (string) $row['first_blocked'], 'last_solved' => (string) $row['last_solved'], 'top_rule' => (string) $row['top_rule'],
        ], $rows);
    }

    /** @param array<int, string> $domains */
    public function usageInterval(CarbonImmutable $from, CarbonImmutable $to, array $domains): array
    {
        if ($domains === []) {
            return [];
        }
        // The most specific domain must win when zones are nested.
        uasort($domains, fn (string $a, string $b): int => strlen($b) <=> strlen($a));
        $ids = array_keys($domains);
        $names = array_values($domains);
        $parameters = [
            'from' => $from->format('Y-m-d H:i:s.u'), 'to' => $to->format('Y-m-d H:i:s.u'),
            'domain_ids' => '['.implode(',', $ids).']',
            'domain_names' => '['.implode(',', array_map(fn (string $name): string => "'".str_replace("'", "\\'", $name)."'", $names)).']',
        ];

        // Usage counts allowed client requests, as the cell counters do. edge_usage_hourly holds exactly those from the hour
        // edge_usage_hourly_start names; an interval that starts earlier is read from edge_hourly, which also counts blocked requests.
        $since = '(SELECT min(starts_at) FROM cdnf.edge_usage_hourly_start)';

        return $this->query("SELECT domain_id, sum(requests) AS requests, sum(bytes_in) AS bytes_in, sum(bytes_out) AS bytes_out, sum(cache_hits) AS cache_hits, 0 AS dns_queries FROM cdnf.edge_usage_hourly WHERE domain_id IN {domain_ids:Array(UInt64)} AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} AND toDateTime({from:DateTime64}, 'UTC') >= {$since} GROUP BY domain_id UNION ALL SELECT domain_id, sum(requests) AS requests, sum(bytes_in) AS bytes_in, sum(bytes_out) AS bytes_out, sumIf(requests, cache_status = 'HIT') AS cache_hits, 0 AS dns_queries FROM cdnf.edge_hourly WHERE domain_id IN {domain_ids:Array(UInt64)} AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} AND toDateTime({from:DateTime64}, 'UTC') < {$since} GROUP BY domain_id UNION ALL WITH {domain_names:Array(String)} AS names, {domain_ids:Array(UInt64)} AS ids SELECT arrayElement(ids, arrayFirstIndex(name -> zone = name OR endsWith(zone, concat('.', name)), names)) AS mapped_domain_id, 0, 0, 0, 0, sum(queries) FROM cdnf.dns_hourly WHERE arrayFirstIndex(name -> zone = name OR endsWith(zone, concat('.', name)), names) > 0 AND interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} GROUP BY mapped_domain_id", $parameters);
    }

    /**
     * Bandwidth (bytes sent, headers included), requests, and 95th-percentile bandwidth per domain, from the
     * 5-minute usage rollup. The Usage and billing dashboard runs the same query, so a report and the dashboard
     * agree for the same range.
     *
     * @return list<array{domain_id: int|string, bytes: int|string, p95_bps: float|string, request_count: int|string}>
     */
    public function usageByDomain(CarbonImmutable $from, CarbonImmutable $to): array
    {
        return $this->query('SELECT domain_id, sum(sent) AS bytes, quantile(0.95)(bps) AS p95_bps, sum(reqs) AS request_count FROM '
            .'(SELECT domain_id, interval_start, sum(bytes_sent) AS sent, sum(requests) AS reqs, 8 * sum(bytes_sent) / 300 AS bps FROM cdnf.edge_usage_5m '
            .'WHERE interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} GROUP BY domain_id, interval_start) GROUP BY domain_id ORDER BY bytes DESC LIMIT 10000',
            ['from' => $from->format('Y-m-d H:i:s.u'), 'to' => $to->format('Y-m-d H:i:s.u')]);
    }

    /** @return list<array{region: string, bytes: int|string, request_count: int|string}> */
    public function usageByRegion(CarbonImmutable $from, CarbonImmutable $to): array
    {
        return $this->query('SELECT region, sum(bytes_sent) AS bytes, sum(requests) AS request_count FROM cdnf.edge_usage_5m '
            .'WHERE interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} GROUP BY region ORDER BY bytes DESC LIMIT 1000',
            ['from' => $from->format('Y-m-d H:i:s.u'), 'to' => $to->format('Y-m-d H:i:s.u')]);
    }

    /** @return list<array{hostname: string, errors: int|string}> */
    public function topErrorHostnames(CarbonImmutable $from, CarbonImmutable $to): array
    {
        return $this->query("SELECT hostname, sumIf(requests, status >= 500) AS errors FROM cdnf.edge_traffic_hourly WHERE interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} AND hostname != '' GROUP BY hostname HAVING errors > 0 ORDER BY errors DESC LIMIT 10",
            ['from' => $from->format('Y-m-d H:i:s.u'), 'to' => $to->format('Y-m-d H:i:s.u')]);
    }

    /**
     * Every query runs with prefer_column_name_to_alias, so HAVING and ORDER BY name the sums: the aliases share the column names.
     *
     * @return list<array{domain_id: int|string, requests: int|string, origin_errors: int|string}>
     */
    public function originErrorsByDomain(CarbonImmutable $from, CarbonImmutable $to, int $minimumRequests): array
    {
        return $this->query('SELECT domain_id, sum(requests) AS requests, sum(origin_errors) AS origin_errors FROM cdnf.edge_traffic_1m WHERE interval_start >= {from:DateTime} AND interval_start < {to:DateTime} AND domain_id != 0 GROUP BY domain_id HAVING sum(requests) >= {minimum:UInt64} AND sum(origin_errors) > 0 ORDER BY sum(origin_errors) DESC LIMIT 1000',
            ['from' => $from->format('Y-m-d H:i:s'), 'to' => $to->format('Y-m-d H:i:s'), 'minimum' => $minimumRequests]);
    }

    /**
     * Per domain, the last window of the one-minute rollup beside the stretch before it: requests, 5xx responses and the P95 of
     * response time, counting only requests that have a timing. Domains below the minimum in the window are left out.
     *
     * @return list<array<string, int|string|float|null>>
     */
    public function trafficJumpsByDomain(CarbonImmutable $from, CarbonImmutable $split, CarbonImmutable $to, int $minimumRequests): array
    {
        $rows = $this->query('SELECT domain_id, sumIf(requests, interval_start >= {split:DateTime}) AS window_requests, sumIf(requests, interval_start >= {split:DateTime} AND status >= 500 AND status < 600) AS window_errors_5xx, '
            .'sumIf(requests, interval_start < {split:DateTime}) AS base_requests, sumIf(requests, interval_start < {split:DateTime} AND status >= 500 AND status < 600) AS base_errors_5xx, '
            ."sumIf(requests, interval_start >= {split:DateTime} AND protocol != '') AS window_timed_requests, sumIf(requests, interval_start < {split:DateTime} AND protocol != '') AS base_timed_requests, "
            ."quantilesTDigestMergeIf(0.5, 0.95, 0.99)(edge_latency_q, interval_start >= {split:DateTime} AND protocol != '') AS window_quantiles, "
            ."quantilesTDigestMergeIf(0.5, 0.95, 0.99)(edge_latency_q, interval_start < {split:DateTime} AND protocol != '') AS base_quantiles "
            .'FROM cdnf.edge_traffic_1m WHERE interval_start >= {from:DateTime} AND interval_start < {to:DateTime} AND domain_id != 0 GROUP BY domain_id HAVING window_requests >= {minimum:UInt64} ORDER BY window_requests DESC LIMIT 1000',
            ['from' => $from->format('Y-m-d H:i:s'), 'split' => $split->format('Y-m-d H:i:s'), 'to' => $to->format('Y-m-d H:i:s'), 'minimum' => $minimumRequests]);

        return array_map(function (array $row): array {
            foreach (['window' => 'p95_ms', 'base' => 'base_p95_ms'] as $prefix => $key) {
                $value = $row["{$prefix}_quantiles"][1] ?? null;
                $row[$key] = is_numeric($value) && ! is_nan((float) $value) ? (int) round((float) $value) : null;
            }
            unset($row['window_quantiles'], $row['base_quantiles']);

            return $row;
        }, $rows);
    }

    /**
     * The next rows of one domain's dataset after a cursor, oldest first. The caller supplies only allowlisted fields, an
     * allowlisted domain column and an integer domain id. Only rows ingested by `$mark` are read: a row ingested later is left
     * for the late pass of a later run (lateRows), so each row is read by exactly one pass.
     *
     * @param  list<string>  $fields
     * @return list<array<string, mixed>>
     */
    public function rowsAfter(string $table, string $condition, array $fields, string $domainColumn, int $domainId, string $afterAt, string $afterId, CarbonImmutable $mark, int $limit): array
    {
        $columns = implode(', ', $fields);

        return $this->query("SELECT toString(occurred_at) AS occurred_at, toString(event_id) AS event_id, {$columns} FROM {$table} WHERE {$domainColumn} = {domain:UInt64} AND {$condition} "
            .'AND (occurred_at, event_id) > ({afterAt:DateTime64(3)}, {afterId:UUID}) AND occurred_at <= {mark:DateTime64(3)} AND ingested_at <= {mark:DateTime64(3)} '
            .'ORDER BY occurred_at, event_id LIMIT {limit:UInt32}',
            ['domain' => $domainId, 'afterAt' => $afterAt, 'afterId' => $afterId, 'mark' => $mark->format('Y-m-d H:i:s.v'), 'limit' => $limit]);
    }

    /**
     * Rows that reached ClickHouse after the cursor had passed them: at or behind the cursor, no older than `$from`, and
     * ingested after the previous run's mark and by this run's. Paged after (`$afterAt`, `$afterId`).
     *
     * @param  list<string>  $fields
     * @param  array{cursor_at: string, cursor_id: string, from: CarbonImmutable, previous_mark: CarbonImmutable, mark: CarbonImmutable}  $window
     * @return list<array<string, mixed>>
     */
    public function lateRows(string $table, string $condition, array $fields, string $domainColumn, int $domainId, array $window, string $afterAt, string $afterId, int $limit): array
    {
        $columns = implode(', ', $fields);

        return $this->query("SELECT toString(occurred_at) AS occurred_at, toString(event_id) AS event_id, {$columns} FROM {$table} WHERE {$domainColumn} = {domain:UInt64} AND {$condition} "
            .'AND '.self::LATE_WINDOW.' AND occurred_at >= {from:DateTime64(3)} AND (occurred_at, event_id) > ({afterAt:DateTime64(3)}, {afterId:UUID}) '
            .'ORDER BY occurred_at, event_id LIMIT {limit:UInt32}',
            [...$this->lateParameters($domainId, $window), 'afterAt' => $afterAt, 'afterId' => $afterId, 'limit' => $limit]);
    }

    /**
     * How many late rows of this window a run cannot send: those older than the lookback, and those after (`$afterAt`,
     * `$afterId`) when the run stopped at its batch limit.
     *
     * @param  array{cursor_at: string, cursor_id: string, from: CarbonImmutable, previous_mark: CarbonImmutable, mark: CarbonImmutable}  $window
     */
    public function countMissedLateRows(string $table, string $condition, string $domainColumn, int $domainId, array $window, ?string $afterAt, ?string $afterId): int
    {
        $unsent = $afterAt === null ? '0' : '(occurred_at >= {from:DateTime64(3)} AND (occurred_at, event_id) > ({afterAt:DateTime64(3)}, {afterId:UUID}))';
        $rows = $this->query("SELECT count() AS missed FROM {$table} WHERE {$domainColumn} = {domain:UInt64} AND {$condition} AND ".self::LATE_WINDOW
            ." AND (occurred_at < {from:DateTime64(3)} OR {$unsent})",
            [...$this->lateParameters($domainId, $window), ...($afterAt === null ? [] : ['afterAt' => $afterAt, 'afterId' => $afterId])]);

        return (int) ($rows[0]['missed'] ?? 0);
    }

    /** @param  array{cursor_at: string, cursor_id: string, from: CarbonImmutable, previous_mark: CarbonImmutable, mark: CarbonImmutable}  $window */
    private function lateParameters(int $domainId, array $window): array
    {
        return ['domain' => $domainId, 'cursorAt' => $window['cursor_at'], 'cursorId' => $window['cursor_id'], 'from' => $window['from']->format('Y-m-d H:i:s.v'),
            'previousMark' => $window['previous_mark']->format('Y-m-d H:i:s.v'), 'mark' => $window['mark']->format('Y-m-d H:i:s.v')];
    }

    /**
     * The scripts and connections browsers reported for these domains since a time, one row per page and resource.
     *
     * @param  list<int>  $domainIds
     * @return list<array{domain_id: int|string, kind: string, page: string, resource: string, first_seen: string, last_seen: string}>
     */
    public function clientReports(array $domainIds, CarbonImmutable $from): array
    {
        $ids = implode(',', array_map('intval', $domainIds));
        if ($ids === '') {
            return [];
        }

        return $this->query("SELECT domain_id, splitByChar('|', client_report)[1] AS kind, splitByChar('|', client_report)[2] AS page, splitByChar('|', client_report)[3] AS resource, toString(min(occurred_at)) AS first_seen, toString(max(occurred_at)) AS last_seen FROM cdnf.edge_events WHERE domain_id IN ({$ids}) AND client_report != '' AND occurred_at >= {from:DateTime64} GROUP BY domain_id, kind, page, resource HAVING kind != '' AND page != '' AND resource != '' ORDER BY domain_id, first_seen LIMIT 5000",
            ['from' => $from->format('Y-m-d H:i:s.u')]);
    }

    /** @return list<array{hostname: string, blocked: int|string}> */
    public function topAttackedHostnames(CarbonImmutable $from, CarbonImmutable $to): array
    {
        return $this->query("SELECT hostname, sum(security_blocks) AS blocked FROM cdnf.edge_traffic_hourly WHERE interval_start >= {from:DateTime64} AND interval_start < {to:DateTime64} AND hostname != '' GROUP BY hostname HAVING blocked > 0 ORDER BY blocked DESC LIMIT 10",
            ['from' => $from->format('Y-m-d H:i:s.u'), 'to' => $to->format('Y-m-d H:i:s.u')]);
    }

    /**
     * Hourly match counts per rule reference and mode (enforce or shadow) since the given time, from the rollup.
     *
     * @return array<string, array{enforce: int, shadow: int}>
     */
    public function ruleMatches(int $domainId, CarbonImmutable $from): array
    {
        $rows = $this->query('SELECT rule_ref, mode, sum(requests) AS requests FROM cdnf.rule_matches_hourly WHERE domain_id = {domain:UInt64} AND interval_start >= {from:DateTime} GROUP BY rule_ref, mode LIMIT 2000',
            ['domain' => $domainId, 'from' => $from->utc()->startOfHour()->format('Y-m-d H:i:s')]);
        $counts = [];
        foreach ($rows as $row) {
            if (! isset($row['rule_ref'], $row['mode']) || ! in_array($row['mode'], ['enforce', 'shadow'], true)) {
                continue;
            }
            $counts[$row['rule_ref']] ??= ['enforce' => 0, 'shadow' => 0];
            $counts[$row['rule_ref']][$row['mode']] = (int) $row['requests'];
        }

        return $counts;
    }

    /** Counts the stored request events of a domain that satisfy a SQL condition, with the number of events examined. */
    public function countEvents(int $domainId, CarbonImmutable $from, string $condition, array $parameters): array
    {
        $weighted = RawRequestRows::anyPartial(Domain::query()->find($domainId));
        $rows = $this->query('SELECT '.RawRequestRows::count($weighted).' AS examined, '.RawRequestRows::count($weighted, $condition)." AS matched FROM cdnf.edge_events WHERE domain_id = {domain:UInt64} AND event_type = 'request' AND occurred_at >= {from:DateTime64}",
            [...$parameters, 'domain' => $domainId, 'from' => $from->utc()->format('Y-m-d H:i:s.u')]);

        return ['examined' => (int) ($rows[0]['examined'] ?? 0), 'matched' => (int) ($rows[0]['matched'] ?? 0)];
    }

    /**
     * The same count over the domains a platform ruleset reaches; null means every domain.
     *
     * @param  list<int>|null  $domainIds
     * @param  array<string, mixed>  $parameters
     * @return array{examined: int, matched: int}
     */
    public function countPlatformEvents(?array $domainIds, CarbonImmutable $from, string $condition, array $parameters): array
    {
        if ($domainIds === []) {
            return ['examined' => 0, 'matched' => 0];
        }
        $weighted = RawRequestRows::anyPartial($domainIds === null ? null : Domain::query()->findMany($domainIds));
        $scope = $domainIds === null ? '1' : 'domain_id IN {domains:Array(UInt64)}';
        $rows = $this->query('SELECT '.RawRequestRows::count($weighted).' AS examined, '.RawRequestRows::count($weighted, $condition)." AS matched FROM cdnf.edge_events WHERE {$scope} AND event_type = 'request' AND occurred_at >= {from:DateTime64}",
            [...$parameters, ...($domainIds === null ? [] : ['domains' => '['.implode(',', array_map('intval', $domainIds)).']']), 'from' => $from->utc()->format('Y-m-d H:i:s.u')]);

        return ['examined' => (int) ($rows[0]['examined'] ?? 0), 'matched' => (int) ($rows[0]['matched'] ?? 0)];
    }

    /** @param  Domain|array<int, Domain>|null|false  $domain  the domains the answer covers; false for an answer without request rows */
    public function metadata(array $range, Domain|array|null|false $domain = false): array
    {
        $delay = app(PlatformSettings::class)->integer('telemetry', 'finalization_delay_minutes');
        $finalizedUntil = CarbonImmutable::now('UTC')->subMinutes($delay);

        return [
            'from' => ($range['requested_from'] ?? $range['from'])->toIso8601String(), 'to' => ($range['requested_to'] ?? $range['to'])->toIso8601String(), 'timezone' => 'UTC',
            // Rollups are read in whole hours (coveringHours); raw logs use the exact times.
            'effective_from' => $range['from']->toIso8601String(), 'effective_to' => $range['to']->toIso8601String(),
            'resolution' => ($range['raw'] ?? false) ? 'exact' : 'hour',
            'units' => ['bandwidth' => 'bytes', 'latency' => 'milliseconds'],
            'finalized_until' => $finalizedUntil->toIso8601String(), 'finalization_delay_minutes' => $delay,
            'partial' => $range['to']->isAfter($finalizedUntil),
            // Totals are exact either way. raw_rows: lists read from stored request rows cover a sample of them.
            'sampling' => $domain !== false && RawRequestRows::anyPartial($domain) ? 'raw_rows' : 'none',
        ];
    }

    private function query(string $sql, array $parameters, array $settings = []): array
    {
        $body = trim($this->send($sql, $parameters, $settings)->body());
        try {
            $rows = $body === '' ? [] : collect(explode("\n", $body))->map(fn (string $line): array => json_decode($line, true, flags: JSON_THROW_ON_ERROR))->all();
        } catch (Throwable $exception) {
            throw new AnalyticsUnavailableException(previous: $exception);
        }
        // ClickHouse can report a failure as the last line of an answer that already started as successful.
        if ($rows !== [] && isset($rows[count($rows) - 1]['exception'])) {
            throw new AnalyticsUnavailableException;
        }

        return $rows;
    }

    /**
     * The rows of one query as they arrive, for an answer too large to hold at once. Only whole lines are returned: an answer
     * that is cut off ends early instead of returning half a row, so the caller reads again from the last row it received.
     *
     * @return \Generator<int, array<string, mixed>>
     */
    private function stream(string $sql, array $parameters, array $settings, float $timeout): \Generator
    {
        $body = $this->send($sql, $parameters, $settings, $timeout, true)->toPsrResponse()->getBody();
        $buffer = '';
        try {
            while (! $body->eof()) {
                $buffer .= $body->read(65536);
                $offset = 0;
                while (($end = strpos($buffer, "\n", $offset)) !== false) {
                    $row = json_decode(substr($buffer, $offset, $end - $offset), true, flags: JSON_THROW_ON_ERROR);
                    $offset = $end + 1;
                    // ClickHouse reports a failure after rows it already sent, as a line of its own.
                    if (! is_array($row) || isset($row['exception'])) {
                        throw new AnalyticsUnavailableException;
                    }
                    yield $row;
                }
                $buffer = substr($buffer, $offset);
            }
        } catch (AnalyticsUnavailableException $exception) {
            throw $exception;
        } catch (Throwable $exception) {
            throw new AnalyticsUnavailableException(previous: $exception);
        } finally {
            $body->close();
        }
    }

    /** One query to ClickHouse under the store's limits. A timeout given here replaces the page's one, for a background reader. */
    private function send(string $sql, array $parameters, array $settings = [], ?float $timeout = null, bool $stream = false): Response
    {
        $configuration = config('services.clickhouse');
        $failureKey = 'analytics:unavailable:'.hash('sha256', json_encode([$configuration['url'], $configuration['database'], $configuration['username']], JSON_THROW_ON_ERROR));
        $unavailable = false;
        try {
            $unavailable = Cache::get($failureKey) === true;
        } catch (Throwable) {
            // Failure memory is optional; a cache outage must not hide a recovered telemetry store.
        }
        if ($unavailable) {
            throw new AnalyticsUnavailableException;
        }
        $timeout ??= $this->widgetDeadline === null
            ? $configuration['timeout']
            : min($configuration['timeout'], ($this->widgetDeadline - hrtime(true)) / 1_000_000_000);
        if ($timeout < 0.001) {
            throw new AnalyticsUnavailableException;
        }
        $executionLimit = min($configuration['max_execution_time'], (int) ceil($timeout));
        $query = ['database' => $configuration['database'], 'default_format' => 'JSONEachRow', 'max_execution_time' => $executionLimit, 'max_memory_usage' => $configuration['max_memory_usage'], 'max_rows_to_read' => $configuration['max_rows_to_read'], 'max_result_rows' => $configuration['max_result_rows'], 'prefer_column_name_to_alias' => 1, ...$settings];
        foreach ($parameters as $key => $value) {
            $query["param_{$key}"] = $value;
        }
        try {
            $response = Http::withBasicAuth($configuration['username'], $configuration['password'])
                ->connectTimeout(min($configuration['connect_timeout'], $timeout))->timeout($timeout)->withOptions(['stream' => $stream])
                ->withQueryParameters($query)->withBody($sql.' FORMAT JSONEachRow', 'text/plain')
                ->post(rtrim($configuration['url'], '/'));
        } catch (Throwable $exception) {
            if ($exception instanceof ConnectionException && ! $this->widgetQueryTimedOut($exception)) {
                $this->rememberOutage($failureKey);
            }
            throw new AnalyticsUnavailableException(previous: $exception);
        }
        if (! $response->successful()) {
            if (in_array($response->status(), [502, 503, 504], true)) {
                $this->rememberOutage($failureKey);
            } else {
                // A refused query is a defect in the query, not an outage: record the ClickHouse error code so it is found.
                // The message is left out because it repeats the query with its parameter values.
                preg_match('/Code: (\d+)\..*\(([A-Z][A-Z_]+)\) \(version /s', $response->body(), $error);
                Log::warning('ClickHouse refused an analytics query', ['event' => 'analytics_query_refused', 'error_code' => 'clickhouse_'.($error[1] ?? $response->status()).'_'.strtolower($error[2] ?? 'unknown')]);
            }

            throw new AnalyticsUnavailableException;
        }

        return $response;
    }

    private function widgetQueryTimedOut(ConnectionException $exception): bool
    {
        $transfer = $exception->getPrevious();

        return $this->widgetDeadline !== null && ($transfer instanceof NetworkTimeoutException || $transfer instanceof ResponseTimeoutException);
    }

    private function rememberOutage(string $failureKey): void
    {
        try {
            Cache::put($failureKey, true, now()->addSeconds(self::FAILURE_MEMORY_SECONDS));
        } catch (Throwable) {
            // Preserve the query failure when the optional cache is unavailable too.
        }
    }

    /**
     * Edge events carry the domain id. A domain set (a user's domains) is bounded by MAX_SCOPE_DOMAINS.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     */
    private function edgeScope(Domain|array|null $domain): string
    {
        return match (true) {
            $domain === null => '1',
            $domain instanceof Domain => 'domain_id = {domain_id:UInt64}',
            $this->domainSet($domain) === [] => '0',
            default => 'domain_id IN {domain_ids:Array(UInt64)}',
        };
    }

    /**
     * DNS scope for one domain or a domain set, by domain id: one clause whatever the number of domains.
     *
     * The hourly rollup carries the domain the served-zone dictionary gave each query when it was stored, which is the longest
     * served zone, so a nested registered domain keeps its own queries. Rows stored before that dictionary existed have no id;
     * they are matched to today's owner of their served zone, and only from the time that owner's domain row was created. A
     * domain set sends ids and dates only, never names, so even the largest set stays far below the ClickHouse URL limit. Raw DNS events carry the
     * same served domain in served_domain_id; rows stored before that column existed take today's owner, so they too are
     * limited to the time since the owner's domain row was created.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     */
    private function dnsScopeFor(Domain|array|null $domain, string $timeColumn, bool $hourly): string
    {
        if ($domain === null) {
            return '1';
        }
        $single = $domain instanceof Domain;
        if (! $single && $this->domainSet($domain) === []) {
            return '0';
        }
        if ($hourly) {
            return $single
                ? '(domain_id = {domain_id:UInt64} OR (domain_id = 0 AND zone = {domain_name:String} AND interval_start >= toStartOfHour({owned_since:DateTime64})))'
                : '(domain_id IN {domain_ids:Array(UInt64)} OR (domain_id = 0 AND indexOf({domain_ids:Array(UInt64)}, '.self::LEGACY_ZONE_OWNER.') > 0 '
                    .'AND interval_start >= toStartOfHour(toDateTime(arrayElement({owned_since_list:Array(UInt64)}, indexOf({domain_ids:Array(UInt64)}, '.self::LEGACY_ZONE_OWNER.'))))))';
        }

        return $single
            ? "(served_domain_id = {domain_id:UInt64} AND {$timeColumn} >= {owned_since:DateTime64})"
            : "(served_domain_id IN {domain_ids:Array(UInt64)} AND {$timeColumn} >= toDateTime(arrayElement({owned_since_list:Array(UInt64)}, indexOf({domain_ids:Array(UInt64)}, served_domain_id))))";
    }

    /**
     * @param  array<int, Domain>  $domains
     * @return list<Domain>
     */
    private function domainSet(array $domains): array
    {
        $set = array_values(array_filter($domains, fn (mixed $domain): bool => $domain instanceof Domain));
        if (count($set) > self::MAX_SCOPE_DOMAINS) {
            throw ValidationException::withMessages(['domain_id' => 'Select at most '.self::MAX_SCOPE_DOMAINS.' domains.']);
        }

        return $set;
    }

    private function parameters(array $range, Domain|array|null $domain): array
    {
        if (is_array($domain)) {
            return $this->setParameters($range, $this->domainSet($domain));
        }
        $dns = $domain === null ? [] : ['owned_since' => $this->ownedSince($domain)];

        return [...$dns, ...$this->baseParameters($range, $domain)];
    }

    /** Edge rows need no ownership dates. Reading the date of 5,000 domains takes a quarter of a second, so it is left out here. */
    private function edgeParameters(array $range, Domain|array|null $domain): array
    {
        $set = is_array($domain) ? $this->domainSet($domain) : [];

        return [...$this->baseParameters($range, is_array($domain) ? null : $domain), ...($set === [] ? [] : ['domain_ids' => $this->idList($set)])];
    }

    /** @param list<Domain> $domains */
    private function idList(array $domains): string
    {
        return '['.implode(',', array_map(fn (Domain $domain): int => (int) $domain->getKey(), $domains)).']';
    }

    /** @param list<Domain> $domains */
    private function setParameters(array $range, array $domains): array
    {
        $parameters = $this->baseParameters($range, null);
        if ($domains === []) {
            return $parameters;
        }
        $parameters['domain_ids'] = $this->idList($domains);
        // Unix seconds (domain rows are stored to the second). ClickHouse refuses one URL parameter of about 100 KB; at
        // MAX_SCOPE_DOMAINS each list stays near half of that.
        $parameters['owned_since_list'] = '['.implode(',', array_map(fn (Domain $domain): int => ($domain->created_at ?? now())->getTimestamp(), $domains)).']';

        return $parameters;
    }

    /** When the current owner's domain row was created: DNS rows from before then belong to an earlier owner of the name. */
    private function ownedSince(Domain $domain): string
    {
        return ($domain->created_at ?? now())->clone()->utc()->format('Y-m-d H:i:s.u');
    }

    private function baseParameters(array $range, ?Domain $domain): array
    {
        return array_filter(['from' => $range['from']->format('Y-m-d H:i:s.u'), 'to' => $range['to']->format('Y-m-d H:i:s.u'), 'domain_id' => $domain?->getKey(), 'domain_name' => $domain?->name], fn ($value): bool => $value !== null);
    }

    private function maskAddress(string $address): string
    {
        if (filter_var($address, FILTER_VALIDATE_IP, FILTER_FLAG_IPV4)) {
            $bits = app(PlatformSettings::class)->integer('telemetry', 'ipv4_mask_bits');
            $packed = inet_pton($address);
        } elseif (filter_var($address, FILTER_VALIDATE_IP, FILTER_FLAG_IPV6)) {
            $bits = app(PlatformSettings::class)->integer('telemetry', 'ipv6_mask_bits');
            $packed = inet_pton($address);
        } else {
            return 'unknown';
        }
        for ($bit = $bits; $bit < strlen($packed) * 8; $bit++) {
            $byte = intdiv($bit, 8);
            $packed[$byte] = chr(ord($packed[$byte]) & ~(1 << (7 - ($bit % 8))));
        }

        return inet_ntop($packed)."/{$bits}";
    }

    private function decodeCursor(?string $cursor): array
    {
        if ($cursor === null || $cursor === '') {
            return [];
        }
        $decoded = json_decode(base64_decode(strtr($cursor, '-_', '+/'), true) ?: '', true);
        if (! is_array($decoded) || ! isset($decoded['occurred_at'], $decoded['event_id'])) {
            throw ValidationException::withMessages(['cursor' => 'The log cursor is invalid.']);
        }

        return $decoded;
    }

    private function encodeCursor(array $row): string
    {
        return rtrim(strtr(base64_encode(json_encode(['occurred_at' => $row['occurred_at'], 'event_id' => $row['event_id']], JSON_THROW_ON_ERROR)), '+/', '-_'), '=');
    }
}
