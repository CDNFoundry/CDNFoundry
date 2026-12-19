<?php

namespace App\Support;

use App\Models\TlsCertificate;
use Carbon\CarbonImmutable;
use Carbon\CarbonInterface;

/**
 * When a managed certificate is renewed. Renewals are spread so that certificates issued together do not all renew together:
 * inside the window the authority suggests (ACME Renewal Information) or, without one, inside a spread window that starts at
 * the renew-before threshold. Every instant is a stable hash of the certificate id, so a retry never moves it.
 */
final class RenewalSchedule
{
    /** No certificate waits closer than this to its expiry because of the spread. */
    public const MINIMUM_DAYS_BEFORE_EXPIRY = 7;

    public static function renewAt(TlsCertificate $certificate): CarbonImmutable
    {
        if ($certificate->renew_at !== null) {
            return CarbonImmutable::parse($certificate->renew_at);
        }
        $settings = app(PlatformSettings::class);

        return self::spread(
            $certificate->id, CarbonImmutable::parse($certificate->expires_at),
            (int) $settings->valueOrDefault('certificates', 'acme_renew_before_days'),
            (int) $settings->valueOrDefault('certificates', 'acme_renewal_window_days'),
        );
    }

    /** The spread window: from the renew-before threshold, over up to `windowDays` days, never past the minimum margin. */
    public static function spread(string $certificateId, CarbonInterface $expiresAt, int $renewBeforeDays, int $windowDays): CarbonImmutable
    {
        $start = CarbonImmutable::instance($expiresAt)->subDays($renewBeforeDays);
        $window = max(0, min($windowDays, $renewBeforeDays - self::MINIMUM_DAYS_BEFORE_EXPIRY));

        return $window === 0 ? $start : $start->addSeconds((int) (self::fraction($certificateId) * $window * 86400));
    }

    /** A point inside the window an authority suggested, clamped to leave the minimum margin before expiry. */
    public static function withinSuggestedWindow(string $certificateId, CarbonInterface $start, CarbonInterface $end, CarbonInterface $expiresAt): CarbonImmutable
    {
        $span = max(0, $end->getTimestamp() - $start->getTimestamp());
        $chosen = CarbonImmutable::createFromTimestampUTC($start->getTimestamp() + (int) (self::fraction($certificateId) * $span));
        $latest = CarbonImmutable::instance($expiresAt)->subDays(self::MINIMUM_DAYS_BEFORE_EXPIRY);

        return $chosen->greaterThan($latest) ? $latest : $chosen;
    }

    private static function fraction(string $certificateId): float
    {
        return hexdec(substr(hash('sha256', $certificateId), 0, 8)) / 0xFFFFFFFF;
    }
}
