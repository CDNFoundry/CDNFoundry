<?php

namespace App\Support;

use App\Models\DnsRecord;
use Carbon\CarbonInterface;
use Carbon\CarbonInterval;

/**
 * The health of one proxied record, kept as separate signals per origin role: the scheduled active check, the
 * manual test and the passive failures reported from traffic. A signal never overwrites another kind. It carries
 * the checksum of the origin configuration it was measured against, so an edited origin turns old evidence stale
 * instead of silently reusing it, and evidence expires by age. The runtime failover decision never reads this.
 */
final class OriginHealth
{
    public const STATES = ['disabled', 'pending', 'healthy', 'unhealthy', 'degraded', 'unknown', 'stale'];

    public const ROLES = ['primary', 'backup'];

    public const KINDS = ['active', 'manual', 'passive'];

    /** A manual test and a passive failure report describe the moment they were made. */
    public const MANUAL_TTL_SECONDS = 86400;

    public const PASSIVE_TTL_SECONDS = 900;

    /** Finished down times kept for each origin role, newest first. */
    public const MAXIMUM_OUTAGES = 10;

    private const FIELDS = ['status', 'observer', 'at', 'checksum', 'latency_ms', 'http_status', 'failure_reason', 'resolved_address', 'tls_result', 'certificate', 'certificate_expires_at', 'certificate_names', 'key_exchange', 'failure_count', 'scope', 'failed_groups', 'not_monitored', 'worker_faults', 'failure_streak', 'fingerprint', 'shared', 'address_family'];

    /** What an edge found in the certificate and the handshake of the origin, in the scalar form a signal keeps. */
    public static function tlsFacts(array $result): array
    {
        return ['certificate' => $result['certificate'] ?? null, 'certificate_expires_at' => $result['certificate_expires_at'] ?? null,
            'certificate_names' => implode(',', OriginCertificateCheck::names($result)) ?: null, 'key_exchange' => $result['key_exchange'] ?? null];
    }

    public static function checksum(array $origin): string
    {
        return hash('sha256', ArtifactSigner::encode($origin));
    }

    /** @return array<string, mixed>|null the origin of a role, or null when the record has none */
    public static function originFor(DnsRecord $record, string $role): ?array
    {
        $origin = $role === 'backup' ? ($record->origin['backup'] ?? null) : $record->origin;

        return is_array($origin) ? $origin : null;
    }

    /** Store one signal under the record lock the caller already holds. Only the typed fields are kept. */
    public static function record(DnsRecord $record, string $role, string $kind, array $signal): void
    {
        $origin = self::originFor($record, $role);
        if ($origin === null || ! in_array($role, self::ROLES, true) || ! in_array($kind, self::KINDS, true)
            || ! in_array($signal['status'] ?? null, ['healthy', 'unhealthy'], true)) {
            return;
        }
        $regions = self::regionalReadings($signal['regions'] ?? null);
        $signal = array_filter(array_intersect_key($signal, array_flip(self::FIELDS)), fn ($value): bool => $value !== null && (is_scalar($value)));
        if (isset($signal['address_family']) && ! in_array($signal['address_family'], [4, 6], true)) {
            unset($signal['address_family']);
        }
        if ($kind === 'active' && $regions !== []) {
            $signal['regions'] = $regions;
        }
        $signal['checksum'] = self::checksum($origin);
        $signal['at'] ??= now()->toIso8601String();
        $signals = $record->origin_signals ?? [];
        if ($kind !== 'manual') {
            [$signal, $outage] = self::trackFailure($kind, $signal, $signals[$role][$kind] ?? null, $origin);
            if ($kind === 'active' && $outage !== null) {
                $signals[$role]['outages'] = array_slice([$outage, ...($signals[$role]['outages'] ?? [])], 0, self::MAXIMUM_OUTAGES);
            }
        }
        $signals[$role][$kind] = $signal;
        $record->update(['origin_signals' => $signals]);
    }

    /**
     * Carry the start of an ongoing failure from one reading to the next, and close it when the origin answers again. The time
     * between two readings counts as down only while they are close enough for the first to be fresh, so a pause in the checks is
     * never reported as an outage. An origin edit does not end a failure: visitors still did not reach the record's origin.
     *
     * @param  array<string, mixed>  $signal
     * @param  array<string, mixed>  $origin
     * @return array{0: array<string, mixed>, 1: array{from: string, to: string}|null} the signal, and the down time that ended
     */
    private static function trackFailure(string $kind, array $signal, mixed $previous, array $origin): array
    {
        $extent = self::failureExtent($kind, $signal);
        $before = is_array($previous) ? ($previous['failing_extent'] ?? self::failureExtent($kind, $previous)) : null;
        $since = is_array($previous) && in_array($before, ['full', 'partial'], true) ? ($previous['failing_since'] ?? $previous['at'] ?? null) : null;
        $gap = is_array($previous) ? (int) strtotime((string) $signal['at']) - (int) strtotime((string) ($previous['at'] ?? '')) : PHP_INT_MAX;
        $continuous = $since !== null && $gap <= self::ttl($kind, $origin, (int) ($previous['failure_streak'] ?? 0));
        // Workers that could not probe say nothing about the origin, so what was known before still holds.
        $extent ??= $continuous ? $before : 'none';
        $carried = $continuous && $extent === $before;
        if ($extent !== 'none') {
            $signal['failing_since'] = $carried ? $since : $signal['at'];
            $signal['failing_extent'] = $extent;
        }
        $ended = $before === 'full' && $since !== null && ! $carried
            ? ['from' => (string) $since, 'to' => (string) ($continuous ? $signal['at'] : $previous['at'])] : null;

        return [$signal, $ended !== null && strtotime($ended['to']) > strtotime($ended['from']) ? $ended : null];
    }

    /** @return 'none'|'partial'|'full'|null how much of the origin a reading found failing; null when it did not observe the origin */
    private static function failureExtent(string $kind, array $signal): ?string
    {
        $scope = $kind === 'active' ? ($signal['scope'] ?? '') : '';

        return match (true) {
            $scope === 'worker' => null,
            ($signal['status'] ?? null) === 'healthy' => 'none',
            // No group failed, but one could not be probed.
            $scope === 'regional' => ($signal['failed_groups'] ?? '') === '' ? 'none' : 'partial',
            default => 'full',
        };
    }

    /** How long a reading stays evidence of the present. */
    private static function ttl(string $kind, array $origin, int $streak): int
    {
        $interval = max(60, (int) ($origin['health_check']['interval_seconds'] ?? 300));

        return match ($kind) {
            'active' => max(3 * OriginMonitoring::stretched($interval, $streak), 900),
            'manual' => self::MANUAL_TTL_SECONDS,
            default => self::PASSIVE_TTL_SECONDS,
        };
    }

    /** Keep the three selected groups and at most one confirmation group's latest readings. */
    private static function regionalReadings(mixed $readings): array
    {
        if (! is_array($readings)) {
            return [];
        }
        $regions = [];
        foreach (array_slice($readings, 0, 4) as $reading) {
            if (! is_array($reading) || ! is_string($reading['group'] ?? null)
                || strlen($reading['group']) < 1 || strlen($reading['group']) > 128 || preg_match('/[\x00-\x1f\x7f]/', $reading['group']) === 1
                || ! in_array($reading['state'] ?? null, ['healthy', 'unhealthy', 'unknown'], true)) {
                continue;
            }
            $group = $reading['group'];
            $value = ['group' => $group, 'state' => $reading['state'], 'at' => null];
            if ($reading['state'] !== 'unknown') {
                if (! is_string($reading['at'] ?? null) || strlen($reading['at']) > 40 || preg_match('/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$/D', $reading['at']) !== 1 || strtotime($reading['at']) === false) {
                    continue;
                }
                $value['at'] = $reading['at'];
                if (is_string($reading['observer'] ?? null) && preg_match('/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/D', $reading['observer']) === 1) {
                    $value['observer'] = $reading['observer'];
                }
                foreach (['latency_ms' => 60000, 'http_status' => 599] as $field => $maximum) {
                    if (is_int($reading[$field] ?? null) && $reading[$field] >= 0 && $reading[$field] <= $maximum) {
                        $value[$field] = $reading[$field];
                    }
                }
                if (is_string($reading['failure_reason'] ?? null) && preg_match('/^[a-z_]{1,64}$/D', $reading['failure_reason']) === 1) {
                    $value['failure_reason'] = $reading['failure_reason'];
                }
            }
            if (in_array($reading['address_family'] ?? null, [4, 6], true)) {
                $value['address_family'] = $reading['address_family'];
            }
            $regions[$group] = $value;
        }

        return array_values($regions);
    }

    /**
     * Keep the evidence an origin edit does not invalidate: drop roles the origin no longer has, and the active
     * result when scheduled monitoring was switched off. Passive and manual evidence stay and turn stale by checksum.
     *
     * @return array<string, mixed>|null
     */
    public static function afterOriginChange(DnsRecord $record): ?array
    {
        $signals = $record->origin_signals;
        if (! is_array($signals)) {
            return null;
        }
        foreach (self::ROLES as $role) {
            if (self::originFor($record, $role) === null) {
                unset($signals[$role]);
            }
        }
        if (! (bool) data_get($record->origin, 'health_check.enabled', false)) {
            unset($signals['primary']['active']);
        }
        $signals = array_filter($signals, fn ($kinds): bool => is_array($kinds) && $kinds !== []);

        return $signals === [] ? null : $signals;
    }

    /**
     * @return array{status: string, state: string, roles: array<string, array<string, mixed>>}
     */
    public static function summarize(DnsRecord $record, ?CarbonInterface $now = null): array
    {
        $now ??= now();
        $roles = [];
        foreach (self::ROLES as $role) {
            $origin = self::originFor($record, $role);
            if ($origin !== null) {
                $roles[$role] = self::summarizeRole($record, $role, $origin, $now);
            }
        }
        $state = $roles['primary']['state'] ?? 'unknown';

        return ['status' => $state, 'state' => $state, 'roles' => $roles];
    }

    /** A length of time in at most two units, such as "3 hours 12 minutes". */
    public static function duration(int $seconds): string
    {
        return CarbonInterval::seconds($seconds)->cascade()->forHumans(['parts' => 2]);
    }

    /** The same length for a table column: always two units, such as "26 min 42 s", so that the rows line up. */
    public static function shortDuration(int $seconds): string
    {
        return match (true) {
            $seconds < 3600 => intdiv($seconds, 60).' min '.($seconds % 60).' s',
            $seconds < 86400 => intdiv($seconds, 3600).' h '.intdiv($seconds % 3600, 60).' min',
            default => intdiv($seconds, 86400).' d '.intdiv($seconds % 86400, 3600).' h',
        };
    }

    /** @return array<string, mixed> */
    private static function summarizeRole(DnsRecord $record, string $role, array $origin, CarbonInterface $now): array
    {
        // The platform switch overrides the origin's own setting: with monitoring off the active signal is disabled.
        $monitoring = $role === 'primary' && OriginMonitoring::enabled() && (bool) ($origin['health_check']['enabled'] ?? false);
        $interval = max(60, (int) ($origin['health_check']['interval_seconds'] ?? 300));
        $checksum = self::checksum($origin);
        $signals = $record->origin_signals[$role] ?? self::legacySignals($record, $role);
        $detail = [];
        $fresh = [];
        foreach (self::KINDS as $kind) {
            $signal = $signals[$kind] ?? null;
            // With monitoring off an earlier active result is not evidence of anything current: it reads as disabled.
            if ($kind === 'active' && ! $monitoring) {
                $detail[$kind] = ['state' => 'disabled'];

                continue;
            }
            if (! is_array($signal)) {
                $detail[$kind] = ['state' => 'none'];

                continue;
            }
            $age = $now->getTimestamp() - (int) strtotime((string) ($signal['at'] ?? ''));
            $ttl = self::ttl($kind, $origin, (int) ($signal['failure_streak'] ?? 0));
            $isFresh = (! isset($signal['checksum']) || hash_equals($checksum, (string) $signal['checksum'])) && $age >= -60 && $age <= $ttl;
            // A failure seen from some probe groups only, or not confirmed by a second worker, is degraded, never an origin failure.
            $reading = match (true) {
                $kind === 'active' && ($signal['scope'] ?? '') === 'worker' => 'unknown',
                $kind === 'active' && in_array($signal['scope'] ?? '', ['regional', 'unconfirmed'], true) => 'degraded',
                default => (string) $signal['status'],
            };
            $detail[$kind] = ['state' => $isFresh ? $reading : 'stale', 'at' => $signal['at'] ?? null, 'last_result' => $reading]
                + array_intersect_key($signal, array_flip(['observer', 'latency_ms', 'http_status', 'failure_reason', 'resolved_address', 'failure_count', 'scope', 'failed_groups', 'not_monitored', 'worker_faults', 'certificate', 'certificate_expires_at', 'certificate_names', 'key_exchange']));
            if (isset($signal['regions'])) {
                $detail[$kind]['regions'] = array_map(function (array $region) use ($now, $ttl, $isFresh): array {
                    $age = isset($region['at']) ? $now->getTimestamp() - (int) strtotime($region['at']) : null;
                    $fresh = $isFresh && $age !== null && $age >= -60 && $age <= $ttl;

                    return [...$region, 'state' => $age === null ? 'unknown' : ($fresh ? $region['state'] : 'stale'), 'age_seconds' => $age === null ? null : max(0, $age)];
                }, self::regionalReadings($signal['regions']));
            }
            if ($isFresh) {
                $fresh[] = $reading;
                if (isset($signal['failing_since'])) {
                    $detail[$kind]['failing_since'] = $signal['failing_since'];
                }
            }
        }
        $any = array_filter(array_intersect_key($signals, array_flip($monitoring ? self::KINDS : ['manual', 'passive'])), 'is_array') !== [];
        $createdAge = $now->getTimestamp() - (int) $record->created_at?->getTimestamp();
        $state = match (true) {
            $fresh !== [] => count(array_unique($fresh)) > 1 ? 'degraded' : $fresh[0],
            $any => 'stale',
            $monitoring => $createdAge < max(3 * $interval, 600) ? 'pending' : 'unknown',
            default => 'disabled',
        };

        // The scheduled check decides when the origin went down. Failures seen in traffic can start long before a full outage.
        $failingSince = in_array($state, ['unhealthy', 'degraded'], true)
            ? ($detail['active']['failing_since'] ?? $detail['passive']['failing_since'] ?? null) : null;
        $outages = array_map(fn (array $outage): array => [...$outage, 'seconds' => max(0, (int) strtotime($outage['to']) - (int) strtotime($outage['from']))],
            array_values($signals['outages'] ?? []));

        return ['state' => $state, 'monitoring' => $monitoring ? 'enabled' : 'disabled', 'failing_since' => $failingSince,
            'failing_seconds' => $failingSince === null ? null : max(0, $now->getTimestamp() - (int) strtotime($failingSince)),
            'signals' => $detail, 'outages' => $outages, 'certificate' => self::certificate($origin, $detail),
            'key_exchange' => self::keyExchange($origin, $detail)];
    }

    /**
     * Set when the newest current test reached the origin only without the hybrid key exchange. Nothing is broken: the edges
     * use the classic one for it by themselves.
     *
     * @param  array<string, array<string, mixed>>  $signals
     * @return array{result: 'classic_only', message: string}|null
     */
    private static function keyExchange(array $origin, array $signals): ?array
    {
        $newest = collect($signals)->except('passive')->filter(fn (array $signal): bool => isset($signal['at']) && $signal['state'] !== 'stale')->sortByDesc('at')->first();

        return ($newest['key_exchange'] ?? null) !== 'classic_only' || ($origin['scheme'] ?? null) !== 'https' ? null
            : ['result' => 'classic_only', 'message' => 'Your server does not support the newer key exchange. The connection is still encrypted.'];
    }

    /**
     * What the newest current test found in the certificate, and whether verification is on.
     *
     * @param  array<string, array<string, mixed>>  $signals
     * @return array{result: string, verified: bool, expires_at: string|null, message: string|null}|null
     */
    private static function certificate(array $origin, array $signals): ?array
    {
        $newest = collect($signals)->filter(fn (array $signal): bool => isset($signal['certificate']) && $signal['state'] !== 'stale')->sortByDesc('at')->first();

        return $newest === null || ($origin['scheme'] ?? null) !== 'https' ? null : ['result' => $newest['certificate'], 'verified' => (bool) ($origin['verify_tls'] ?? false),
            'expires_at' => $newest['certificate_expires_at'] ?? null, 'message' => OriginCertificateCheck::problem($newest, (string) ($origin['sni'] ?? $origin['host_header'] ?? ''))];
    }

    /**
     * Until a record has new-style signals, read the single legacy value: a passive report is passive, anything
     * else is a manual or scheduled result. It has no checksum, so only its age can make it stale.
     *
     * @return array<string, array<string, mixed>>
     */
    private static function legacySignals(DnsRecord $record, string $role): array
    {
        $legacy = $record->origin_health;
        if (! is_array($legacy) || ! in_array($legacy['status'] ?? null, ['healthy', 'unhealthy'], true)
            || ($legacy['origin_role'] ?? 'primary') !== $role) {
            return [];
        }
        $legacy['at'] = $legacy['reported_at'] ?? null;
        $legacy['observer'] = $legacy['edge_id'] ?? null;

        return [($legacy['source'] ?? null) === 'passive' ? 'passive' : 'manual' => array_intersect_key($legacy, array_flip(self::FIELDS))];
    }
}
