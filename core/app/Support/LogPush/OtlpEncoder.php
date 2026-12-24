<?php

namespace App\Support\LogPush;

use Carbon\CarbonImmutable;

/** Builds OTLP/HTTP request bodies in the JSON encoding of the specification: hex ids, integer enums, 64-bit integers as strings. */
final class OtlpEncoder
{
    private const INTEGERS = ['status', 'bytes_in', 'bytes_sent', 'request_time_ms', 'asn', 'waf_rule_id', 'waf_score'];

    /** Requests the edge answered from its cache: the origin server was not asked. */
    private const FROM_CACHE = ['HIT', 'STALE', 'UPDATING'];

    /**
     * One trace per traced request, from the times the edge measured. The edge sends the origin span's id in traceparent, so the
     * spans of the customer's application become its children.
     *
     * @param  list<array<string, mixed>>  $rows
     */
    public static function traces(array $rows, string $domain, bool $truncate): string
    {
        $spans = [];
        foreach ($rows as $row) {
            array_push($spans, ...self::spans($row, $truncate));
        }

        return self::json(['resourceSpans' => [['resource' => self::resource($domain), 'scopeSpans' => [['scope' => ['name' => 'cdnfoundry.log-push'], 'spans' => $spans]]]]]);
    }

    /**
     * @param  array<string, mixed>  $row
     * @return list<array<string, mixed>>
     */
    private static function spans(array $row, bool $truncate): array
    {
        $trace = (string) $row['trace_id'];
        [$root, $origin] = self::spanIds((string) $row['request_id']);
        $start = (int) $row['trace_start_ms'] * 1000;
        $total = (int) $row['request_time_ms'] * 1000;
        $status = (int) $row['status'];
        $cache = (string) ($row['cache_status'] ?? '');
        $span = fn (string $id, ?string $parent, string $name, int $kind, int $from, int $length, array $attributes = []): array => [
            'traceId' => $trace, 'spanId' => $id, ...($parent === null ? [] : ['parentSpanId' => $parent]), 'name' => $name, 'kind' => $kind,
            'startTimeUnixNano' => ($start + $from).'000', 'endTimeUnixNano' => ($start + $from + max(0, $length)).'000',
            'attributes' => $attributes,
        ];
        $client = $truncate ? LogDatasets::truncateAddress((string) $row['client_ip']) : (string) $row['client_ip'];
        $server = $span($root, ((string) ($row['parent_span_id'] ?? '')) ?: null, (string) $row['method'], 2, 0, $total, array_values(array_filter([
            self::attribute('http.request.method', (string) $row['method']), self::attribute('url.path', (string) $row['path']),
            self::attribute('url.scheme', (string) ($row['scheme'] ?? '')), self::attribute('server.address', (string) $row['hostname']),
            self::attribute('http.response.status_code', $status), self::attribute('http.response.size', (int) ($row['bytes_sent'] ?? 0)),
            self::attribute('client.address', $client), self::attribute('user_agent.original', (string) ($row['user_agent'] ?? '')),
            self::attribute('network.protocol.name', 'http'), self::attribute('network.protocol.version', str_replace('HTTP/', '', (string) ($row['server_protocol'] ?? ''))),
            self::attribute('geo.country.iso_code', (string) ($row['country'] ?? '')), self::attribute('cdnfoundry.request_id', (string) $row['request_id']),
            self::attribute('cdnfoundry.cache_status', $cache), self::attribute('cdnfoundry.security.action', (string) ($row['security_action'] ?? '')),
            self::attribute('cdnfoundry.security.reason', (string) ($row['security_reason'] ?? '')),
        ], fn (array $attribute): bool => ($attribute['value']['stringValue'] ?? null) !== '')));
        if ($status >= 500) {
            $server['status'] = ['code' => 2];
        }
        $spans = [$server];
        if ((int) ($row['waf_processing_us'] ?? 0) > 0) {
            $spans[] = $span(self::childId($root, 'security'), $root, 'security', 1, 0, min($total, (int) $row['waf_processing_us']));
        }
        $first = isset($row['edge_ttfb_ms']) ? min($total, (int) $row['edge_ttfb_ms'] * 1000) : $total;
        $parent = $root;
        if ($cache !== '') {
            $parent = self::childId($root, 'cache');
            $spans[] = $span($parent, $root, 'cache', 1, 0, $first, [self::attribute('cdnfoundry.cache_status', $cache)]);
        }
        if (isset($row['upstream_header_ms']) && ! in_array($cache, self::FROM_CACHE, true)) {
            $length = min($first, (int) $row['upstream_header_ms'] * 1000);
            $from = $first - $length;
            $spans[] = $span($origin, $parent, 'origin', 3, $from, $length);
            if (isset($row['origin_connect_ms'])) {
                $connect = min($length, (int) $row['origin_connect_ms'] * 1000);
                $spans[] = $span(self::childId($origin, 'connect'), $origin, 'origin.connect', 1, $from, $connect);
                $spans[] = $span(self::childId($origin, 'response'), $origin, 'origin.response', 1, $from + $connect, $length - $connect);
            }
        }

        return $spans;
    }

    /** @return array{0: string, 1: string} the request's span and its origin span, as docker/openresty/tracing.lua derives them */
    public static function spanIds(string $requestId): array
    {
        $hash = md5($requestId);

        return [substr($hash, 0, 16), substr($hash, 16)];
    }

    private static function childId(string $parent, string $name): string
    {
        return substr(md5($parent.$name), 0, 16);
    }

    /** @param list<array<string, mixed>> $rows */
    public static function logs(array $rows, string $dataset, string $domain, bool $truncate): string
    {
        $records = [];
        $now = self::nanos(CarbonImmutable::now('UTC'));
        foreach ($rows as $row) {
            $attributes = [self::attribute('cdnfoundry.dataset', $dataset), self::attribute('cdnfoundry.event_id', (string) $row['event_id'])];
            foreach (LogDatasets::fields($dataset) as $field) {
                $value = $row[$field] ?? null;
                if ($value === null || $value === '') {
                    continue;
                }
                if ($truncate && $field === 'client_ip') {
                    $value = LogDatasets::truncateAddress((string) $value);
                }
                $attributes[] = self::attribute($field, in_array($field, self::INTEGERS, true) && is_numeric($value) ? (int) $value : $value);
            }
            $warn = $dataset === LogDatasets::SECURITY_EVENTS;
            $records[] = [
                'timeUnixNano' => self::nanos(CarbonImmutable::parse((string) $row['occurred_at'], 'UTC')),
                'observedTimeUnixNano' => $now,
                'severityNumber' => $warn ? 13 : 9,
                'severityText' => $warn ? 'WARN' : 'INFO',
                'body' => ['stringValue' => self::body($dataset, $row)],
                'attributes' => $attributes,
                ...self::correlation($row),
            ];
        }

        return self::json(['resourceLogs' => [['resource' => self::resource($domain), 'scopeLogs' => [['scope' => ['name' => 'cdnfoundry.log-push'], 'logRecords' => $records]]]]]);
    }

    /** @return array<string, string> the ids that link a record to the trace of its request, when the request was traced */
    private static function correlation(array $row): array
    {
        return preg_match('/^[0-9a-f]{32}$/D', (string) ($row['trace_id'] ?? '')) === 1
            ? ['traceId' => $row['trace_id'], 'spanId' => self::spanIds((string) ($row['request_id'] ?? ''))[0]] : [];
    }

    /** @param array<string, mixed> $row */
    private static function body(string $dataset, array $row): string
    {
        $parts = $dataset === LogDatasets::DNS_QUERIES
            ? [$row['qname'] ?? '', $row['qtype'] ?? '', $row['rcode'] ?? '']
            : [$row['method'] ?? '', $row['path'] ?? '', (string) ($row['status'] ?? '')];

        return trim(implode(' ', $parts));
    }

    /** @return array<string, mixed> */
    private static function resource(string $domain): array
    {
        return ['attributes' => [self::attribute('service.name', 'cdnfoundry'), self::attribute('cdnfoundry.domain', $domain)]];
    }

    /** @return array{key: string, value: array<string, mixed>} */
    private static function attribute(string $key, mixed $value): array
    {
        return ['key' => $key, 'value' => match (true) {
            is_int($value) => ['intValue' => (string) $value],
            is_float($value) => ['doubleValue' => $value],
            is_bool($value) => ['boolValue' => $value],
            default => ['stringValue' => (string) $value],
        }];
    }

    private static function nanos(CarbonImmutable $at): string
    {
        return $at->format('Uv').'000000';
    }

    /** @param array<string, mixed> $payload */
    private static function json(array $payload): string
    {
        return (string) json_encode($payload, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE | JSON_THROW_ON_ERROR);
    }
}
