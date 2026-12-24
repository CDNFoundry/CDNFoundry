<?php

namespace App\Support\LogPush;

use Carbon\CarbonImmutable;

/** Builds OTLP/HTTP request bodies in the JSON encoding of the specification: hex ids, integer enums, 64-bit integers as strings. */
final class OtlpEncoder
{
    private const INTEGERS = ['status', 'bytes_in', 'bytes_sent', 'request_time_ms', 'asn', 'waf_rule_id', 'waf_score'];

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
        return preg_match('/^[0-9a-f]{32}$/D', (string) ($row['trace_id'] ?? '')) === 1 && preg_match('/^[0-9a-f]{16}$/D', (string) ($row['span_id'] ?? '')) === 1
            ? ['traceId' => $row['trace_id'], 'spanId' => $row['span_id']] : [];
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
