<?php

namespace App\Jobs;

use App\Support\PowerDnsClient;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Facades\Cache;
use Throwable;

/**
 * Writes a bounded batch of zones to the primary in one job, for global reconciles, restores and onboarding waves.
 * One job per batch keeps the interactive `dns` lane free and spares the queue 50 dispatches. Each zone goes through
 * the same steps as a single reconcile (render, revision check, write, read back, record), under the same per-zone lock,
 * so an interactive change to the same zone never overlaps. A zone that fails is handed to its own retrying job.
 */
class ReconcileDnsZoneBatch implements ShouldQueue
{
    use Queueable;

    public int $tries = 2;

    public int $timeout = 240;

    /** @param list<int> $domainIds */
    public function __construct(public array $domainIds)
    {
        $this->onQueue('bulk_maintenance');
    }

    public function handle(PowerDnsClient $client): void
    {
        foreach (array_slice($this->domainIds, 0, (int) config('dns.bulk_batch_size') * 2) as $domainId) {
            // The lock key the per-zone job's WithoutOverlapping middleware uses.
            $lock = Cache::lock('laravel-queue-overlap:dns-zone-'.$domainId, 300);
            if (! $lock->get()) {
                ReconcileDnsZone::dispatch($domainId);

                continue;
            }
            try {
                (new ReconcileDnsZone($domainId))->handle($client);
            } catch (Throwable) {
                // The zone's own job retries on the schedule of a single reconcile and reports its failure.
                ReconcileDnsZone::dispatch($domainId);
            } finally {
                $lock->release();
            }
        }
    }
}
