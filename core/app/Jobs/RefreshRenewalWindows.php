<?php

namespace App\Jobs;

use App\Models\TlsCertificate;
use App\Models\TlsOrder;
use App\Support\AcmeClient;
use App\Support\RenewalSchedule;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use RuntimeException;

/**
 * Asks the issuing authority when each certificate should be renewed (ACME Renewal Information, RFC 9773) and stores the
 * renewal time inside the window it names. An authority with no renewal information, or one that cannot be reached, leaves
 * the spread window in force; the certificate is looked at again after a day.
 */
class RefreshRenewalWindows implements ShouldQueue
{
    use Queueable;

    public const CHUNK = 50;

    public int $tries = 2;

    public int $timeout = 120;

    /** @param list<string> $certificateIds */
    public function __construct(public array $certificateIds)
    {
        $this->onQueue('tls');
    }

    public function handle(AcmeClient $client): void
    {
        foreach (TlsCertificate::query()->whereIn('id', array_slice($this->certificateIds, 0, self::CHUNK))->where('status', 'active')->get() as $certificate) {
            $order = TlsOrder::query()->where('certificate_id', $certificate->id)->with('account:id,directory_url')->first();
            $directory = $order?->account?->directory_url;
            $window = null;
            if ($directory !== null) {
                try {
                    $window = $client->renewalWindow($directory, $certificate->certificate_pem);
                } catch (RuntimeException) {
                    // Leave the previous window; the next pass asks again.
                }
            }
            $changes = ['renewal_info_checked_at' => now()];
            if ($window !== null) {
                $changes += [
                    'renewal_window_start' => $window['start'], 'renewal_window_end' => $window['end'],
                    'renew_at' => RenewalSchedule::withinSuggestedWindow($certificate->id, $window['start'], $window['end'], $certificate->expires_at),
                ];
            }
            $certificate->forceFill($changes)->saveQuietly();
        }
    }
}
