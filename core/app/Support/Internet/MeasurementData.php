<?php

namespace App\Support\Internet;

/**
 * The typed form of what an edge answers to a measurement. Only the fields named here are stored, each within its bounds; an
 * answer that does not fit is left out and never guessed.
 */
final class MeasurementData
{
    public const TASK = 'network_measurement';

    public const FAILURES = [
        'task_expired' => 'The edge was asked too late', 'task_replayed' => 'The edge had already answered', 'task_cancelled' => 'The measurement was cancelled',
        'invalid_measurement' => 'The edge refused the request', 'blocked_destination' => 'The address is not allowed',
        'worker_unavailable' => 'The edge did not answer', 'worker_busy' => 'The edge was busy',
    ];

    public const STATES = [
        'answered' => 'Answered', 'no_answer' => 'No answer', 'refused' => 'Refused', 'not_allowed' => 'Not possible on this edge', 'no_route' => 'No route on this edge', 'error' => 'Not measured',
        'reached' => 'Reached', 'partial' => 'Partly answered', 'below_minimum' => 'Below the minimum', 'failed' => 'Failed', 'connect_failed' => 'No connection',
        'tls_failed' => 'TLS failed', 'no_response' => 'No response', 'invalid_request' => 'Not measured', 'not_run' => 'Not measured',
    ];

    public const TLS = ['verified' => 'Valid', 'expired' => 'Expired', 'wrong_name' => 'Wrong name', 'not_trusted' => 'Not trusted', 'handshake_failed' => 'Handshake failed'];

    private const CHECK_STATES = [
        'dns' => ['answered', 'failed'], 'ping' => ['answered', 'no_answer', 'not_allowed', 'no_route', 'error'], 'tcp' => ['answered', 'no_answer', 'refused', 'no_route'],
        'trace' => ['reached', 'partial', 'no_answer'], 'mtu' => ['answered', 'below_minimum', 'no_answer', 'not_allowed', 'no_route', 'error'],
        'http' => ['answered', 'connect_failed', 'tls_failed', 'no_response', 'invalid_request'],
    ];

    /**
     * @param  array<mixed>  $input
     * @return array<string, array<string, mixed>>
     */
    public static function clean(array $input): array
    {
        $result = [];
        foreach (self::CHECK_STATES as $check => $states) {
            $given = $input[$check] ?? null;
            if (! is_array($given)) {
                continue;
            }
            $state = in_array($given['state'] ?? null, $states, true) ? $given['state'] : 'not_run';
            $result[$check] = ['state' => $state, ...array_filter(match ($check) {
                'ping', 'tcp' => ['sent' => self::whole($given['sent'] ?? null, 100), 'received' => self::whole($given['received'] ?? null, 100), 'min_ms' => self::time($given['min_ms'] ?? null),
                    'avg_ms' => self::time($given['avg_ms'] ?? null), 'max_ms' => self::time($given['max_ms'] ?? null), 'jitter_ms' => self::time($given['jitter_ms'] ?? null), 'port' => self::whole($given['port'] ?? null, 65535)],
                'trace' => ['hops' => self::hops($given['hops'] ?? null)],
                'mtu' => ['bytes' => self::whole($given['bytes'] ?? null, 65535)],
                'dns' => ['code' => self::text($given['code'] ?? null, 20), 'ms' => self::time($given['ms'] ?? null), 'addresses' => array_values(array_filter(array_slice((array) ($given['addresses'] ?? []), 0, 16), self::isAddress(...))),
                    'dnssec' => in_array($given['dnssec'] ?? null, ['validated', 'not_validated', 'invalid'], true) ? $given['dnssec'] : null],
                'http' => ['connect_ms' => self::time($given['connect_ms'] ?? null), 'first_byte_ms' => self::time($given['first_byte_ms'] ?? null), 'status_code' => self::whole($given['status_code'] ?? null, 599), 'tls' => self::tls($given['tls'] ?? null)],
            }, fn (mixed $value): bool => $value !== null)];
        }

        return $result;
    }

    /**
     * Whether the address answered at all, its latency and its loss. `reachable` is null when nothing says yes or no: an edge
     * without a network of that family measured nothing about the address.
     *
     * @param  array<string, array<string, mixed>>  $result
     * @return array{reachable: ?bool, latency_ms: ?float, loss_percent: ?float}
     */
    public static function summary(array $result): array
    {
        $state = fn (string $check): ?string => $result[$check]['state'] ?? null;
        $answered = $state('ping') === 'answered' || in_array($state('tcp'), ['answered', 'refused'], true) || $state('trace') === 'reached' || in_array($state('http'), ['answered', 'tls_failed', 'no_response'], true);
        $noRoute = in_array('no_route', array_map(fn (array $check): string => $check['state'], $result), true);
        // Silence to ping alone is common and says nothing. A connection that does not open does.
        $silent = $state('tcp') === 'no_answer' || $state('http') === 'connect_failed' || ($state('ping') === 'no_answer' && $state('trace') === 'no_answer');
        $ping = $result['ping'] ?? [];
        $loss = $state('ping') === 'answered' && ($ping['sent'] ?? 0) > 0 && isset($ping['received']) ? round(max(0, 100 - 100 * $ping['received'] / $ping['sent']), 1) : null;

        return ['reachable' => $answered ? true : ($noRoute || ! $silent ? null : false), 'latency_ms' => $ping['avg_ms'] ?? $result['tcp']['avg_ms'] ?? null, 'loss_percent' => $loss];
    }

    /** @return list<array{ttl: int, address?: string, ms?: float}>|null */
    private static function hops(mixed $given): ?array
    {
        if (! is_array($given)) {
            return null;
        }
        $hops = [];
        foreach (array_slice($given, 0, 30) as $hop) {
            $ttl = self::whole(is_array($hop) ? $hop['ttl'] ?? null : null, 64);
            if ($ttl !== null) {
                $hops[] = ['ttl' => $ttl, ...(self::isAddress($hop['address'] ?? null) ? ['address' => $hop['address'], 'ms' => self::time($hop['ms'] ?? null) ?? 0.0] : [])];
            }
        }

        return $hops;
    }

    /** @return array<string, mixed>|null */
    private static function tls(mixed $given): ?array
    {
        if (! is_array($given) || ! array_key_exists((string) ($given['state'] ?? ''), self::TLS)) {
            return null;
        }
        $expires = is_string($given['expires_at'] ?? null) && preg_match('/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/', $given['expires_at']) === 1 ? $given['expires_at'] : null;

        return array_filter(['state' => $given['state'], 'version' => self::text($given['version'] ?? null, 20), 'handshake_ms' => self::time($given['handshake_ms'] ?? null),
            'expires_at' => $expires, 'issuer' => self::text($given['issuer'] ?? null, 200)], fn (mixed $value): bool => $value !== null);
    }

    private static function time(mixed $value): ?float
    {
        return is_numeric($value) && $value >= 0 && $value <= 60000 ? round((float) $value, 2) : null;
    }

    private static function whole(mixed $value, int $maximum): ?int
    {
        return is_int($value) && $value >= 0 && $value <= $maximum ? $value : null;
    }

    private static function text(mixed $value, int $length): ?string
    {
        return is_string($value) && $value !== '' && mb_check_encoding($value, 'UTF-8') ? mb_substr((string) preg_replace('/[\x00-\x1f\x7f]/', '', $value), 0, $length) : null;
    }

    private static function isAddress(mixed $value): bool
    {
        return is_string($value) && filter_var($value, FILTER_VALIDATE_IP) !== false;
    }
}
