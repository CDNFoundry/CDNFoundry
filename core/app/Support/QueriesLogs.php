<?php

namespace App\Support;

use App\Models\Domain;

/**
 * The Request logs page queries of AnalyticsStore: one page of stored request events with every field the viewer may see,
 * the same events read as one stream for an export, and the outcomes of the same filtered events over time. All are bounded
 * by the caller's range (24 hours at most).
 */
trait QueriesLogs
{
    public const LOG_PAGE = 50;

    /**
     * The longest one export read may run before it is cut off and read on from its last row: under the 60 seconds the reader
     * account allows a query.
     */
    private const EXPORT_SECONDS = 55;

    /** Every stored request field a domain user may see, in the order of the detail view. */
    private const LOG_COLUMNS = [
        'occurred_at', 'event_id', 'event_type', 'domain_id',
        'request_id', 'hostname', 'requested_hostname', 'method', 'path', 'query_hash', 'scheme', 'server_protocol', 'ssl_protocol', 'ssl_cipher', 'tls_group', 'referrer', 'bytes_in', 'request_rule',
        'client_ip', 'ip_version', 'country', 'continent', 'asn', 'user_agent', 'client_key', 'client_report',
        'status', 'bytes_out', 'bytes_sent', 'request_time_ms', 'compression_encoding', 'compression_ratio', 'compression_profile', 'compression_fallback',
        'cache_status',
        'origin_latency_ms', 'upstream_connect_ms', 'upstream_header_ms', 'origin_error', 'origin_role', 'origin_transition',
        'security_action', 'security_reason', 'security_rule', 'shadow_rule', 'security_class', 'challenge_stage', 'challenge_solve_ms', 'attack_score', 'attack_score_sqli', 'attack_score_xss', 'attack_score_rce',
        'waf_profile', 'waf_action', 'waf_rule_id', 'waf_rule_ids', 'waf_score', 'waf_processing_us', 'waf_body_limit', 'waf_exclusion_id', 'waf_engine',
        'upload_verdict', 'upload_reason', 'upload_engine', 'tls_error', 'snapshot_sequence',
    ];

    /** Platform names that only administrators may read; they are never selected for anyone else. */
    private const INTERNAL_LOG_COLUMNS = ['edge_id', 'cell', 'pop', 'region'];

    /**
     * @param  Domain|array<int, Domain>|null  $domain
     * @return array{items: list<array<string, mixed>>, next_cursor: ?string}
     */
    public function logEvents(Domain|array|null $domain, array $range, LogFilters $filters, ?string $cursor, bool $internal, int $limit = self::LOG_PAGE): array
    {
        $decoded = $this->decodeCursor($cursor);
        $parameters = [...$this->parameters($range, $domain), ...$filters->parameters(), 'limit' => $limit + 1,
            'cursor_time' => $decoded['occurred_at'] ?? '9999-12-31 23:59:59.999', 'cursor_id' => $decoded['event_id'] ?? 'ffffffff-ffff-ffff-ffff-ffffffffffff'];
        $columns = implode(', ', $this->logColumns($domain, $internal));
        // The plain time bound lets the (domain_id, occurred_at) key skip everything after the cursor; the tuple alone does not.
        $rows = $this->query("SELECT {$columns} FROM cdnf.edge_events WHERE {$this->logWhere($domain, $filters)} AND occurred_at <= {cursor_time:DateTime64} AND (occurred_at, event_id) < ({cursor_time:DateTime64}, {cursor_id:UUID}) ORDER BY occurred_at DESC, event_id DESC LIMIT {limit:UInt32}", $parameters);
        $hasMore = count($rows) > $limit;
        $rows = array_slice($rows, 0, $limit);
        foreach ($rows as &$row) {
            $row['client_ip'] = $this->maskAddress((string) ($row['client_ip'] ?? ''));
        }
        unset($row);
        $last = end($rows);

        return ['items' => $rows, 'next_cursor' => $hasMore && is_array($last) ? $this->encodeCursor($last) : null];
    }

    /**
     * The matching requests of an export in one query, as they arrive, in the reverse of the table's key: highest domain id
     * first, newest first within a domain. Reading along the key means the export reads about the rows it writes once,
     * instead of a granule from every part for each page. After a cut-off or failed read the caller passes the last row it
     * received as $after and reads on from there.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @param  array{domain_id: int, occurred_at: string, event_id: string}|null  $after
     * @return \Generator<int, array<string, mixed>>
     */
    public function exportLogEvents(Domain|array|null $domain, array $range, LogFilters $filters, ?array $after, bool $internal, int $limit): \Generator
    {
        $columns = implode(', ', $this->logColumns($domain, $internal));
        $parameters = [...$this->parameters($range, $domain), ...$filters->parameters(), 'limit' => $limit];
        $resume = '1';
        if ($after !== null) {
            // The plain bounds let the key skip what was already read; the tuple alone does not.
            $resume = '(domain_id < {after_domain:UInt64} OR (domain_id = {after_domain:UInt64} AND occurred_at <= {after_time:DateTime64})) AND (domain_id, occurred_at, event_id) < ({after_domain:UInt64}, {after_time:DateTime64}, {after_id:UUID})';
            $parameters = [...$parameters, 'after_domain' => $after['domain_id'], 'after_time' => $after['occurred_at'], 'after_id' => $after['event_id']];
        }
        $rows = $this->stream(
            "SELECT {$columns} FROM cdnf.edge_events WHERE {$this->logWhere($domain, $filters)} AND {$resume} ORDER BY domain_id DESC, occurred_at DESC, event_id DESC LIMIT {limit:UInt32}",
            $parameters,
            // Small blocks, one thread and formatting as rows go out keep what ClickHouse reads ahead, and its memory, near what
            // the export takes: parallel formatting holds several blocks of every field and passed the 128 MiB query limit. A read
            // the export breaks off when its file is full stops at once instead of reading on.
            ['max_execution_time' => self::EXPORT_SECONDS, 'max_result_rows' => $limit, 'max_block_size' => 8192, 'max_threads' => 1, 'output_format_parallel_formatting' => 0,
                'optimize_read_in_order' => 1, 'cancel_http_readonly_queries_on_client_close' => 1, 'log_comment' => 'request_log_export'],
            self::EXPORT_SECONDS + 5,
        );
        foreach ($rows as $row) {
            $row['client_ip'] = $this->maskAddress((string) ($row['client_ip'] ?? ''));
            yield $row;
        }
    }

    /**
     * Matching requests per time step and outcome, oldest first. Steps with no request have no row.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @return list<array{bucket: int, cache: int, origin: int, blocked: int, edge: int}>
     */
    public function logOutcomes(Domain|array|null $domain, array $range, LogFilters $filters, int $step): array
    {
        // Where rows are sampled each one is weighed, so the chart estimates every request.
        $weighted = RawRequestRows::anyPartial($domain);
        $counts = implode(', ', array_map(fn (string $outcome): string => RawRequestRows::count($weighted, LogFilters::outcomeSql($outcome))." AS {$outcome}_requests", array_keys(LogFilters::OUTCOMES)));
        $rows = $this->query("SELECT intDiv(toUnixTimestamp(occurred_at), {step:UInt32}) * {step:UInt32} AS bucket, {$counts} FROM cdnf.edge_events WHERE {$this->logWhere($domain, $filters)} GROUP BY bucket ORDER BY bucket LIMIT 1000", [...$this->parameters($range, $domain), ...$filters->parameters(), 'step' => max(1, $step)]);

        return array_map(fn (array $row): array => [
            'bucket' => (int) $row['bucket'], 'cache' => (int) $row['cache_requests'], 'origin' => (int) $row['origin_requests'],
            'blocked' => (int) $row['blocked_requests'], 'edge' => (int) $row['edge_requests'],
        ], $rows);
    }

    /**
     * The stored fields one read selects. Where rows are sampled, each says how many requests it stands for.
     *
     * @param  Domain|array<int, Domain>|null  $domain
     * @return list<string>
     */
    private function logColumns(Domain|array|null $domain, bool $internal): array
    {
        return [...self::LOG_COLUMNS, ...($internal ? self::INTERNAL_LOG_COLUMNS : []), ...(RawRequestRows::anyPartial($domain) ? ['sample_weight'] : [])];
    }

    /** @param  Domain|array<int, Domain>|null  $domain */
    private function logWhere(Domain|array|null $domain, LogFilters $filters): string
    {
        return "{$this->edgeScope($domain)} AND occurred_at >= {from:DateTime64} AND occurred_at < {to:DateTime64} AND event_type = 'request' AND {$filters->sql()}";
    }
}
