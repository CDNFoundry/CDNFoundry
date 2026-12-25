<?php

namespace App\Jobs;

use App\Models\Operation;
use App\Support\Investigate\OutsideLookup;
use DateTimeInterface;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Facades\Cache;
use Throwable;

/**
 * Reads what the outside services say about one domain name and keeps it on the operation the caller polls. The queue it
 * shares also verifies domain ownership, so one lookup runs at a time on the whole platform and for a bounded time: the
 * others give their worker back and try again shortly, and give up after two minutes.
 */
class LookupOutsideDomain implements ShouldQueue
{
    use Queueable;

    public const LOCK = 'investigate-lookup-running';

    public const RETRY_SECONDS = 5;

    public const WAIT_SECONDS = 120;

    public const BUSY = 'Other lookups were running. Try again in a few minutes.';

    public int $maxExceptions = 1;

    public int $timeout = 60;

    public function __construct(public string $operationId)
    {
        $this->onQueue('verification');
    }

    /** Releases count as attempts, so the job is bounded by time instead. */
    public function retryUntil(): DateTimeInterface
    {
        return now()->addSeconds(self::WAIT_SECONDS + 180);
    }

    public function handle(OutsideLookup $lookup): void
    {
        $operation = Operation::query()->where('type', OutsideLookup::TYPE)->find($this->operationId);
        if ($operation === null || $operation->status !== 'pending') {
            return;
        }
        // Turned off after the request was accepted: nothing is sent.
        if (! OutsideLookup::enabled()) {
            $this->failed(null);

            return;
        }
        // The lock outlives the job's own timeout, so a killed worker cannot leave it held for good.
        $lock = Cache::lock(self::LOCK, $this->timeout + 15);
        if (! $lock->get()) {
            if ($operation->created_at->lte(now()->subSeconds(self::WAIT_SECONDS))) {
                $this->end(self::BUSY);
            } else {
                $this->release(self::RETRY_SECONDS);
            }

            return;
        }
        try {
            $operation->update(['status' => 'running', 'started_at' => now(), 'attempts' => $operation->attempts + 1]);
            $operation->update(['status' => 'succeeded', 'result' => $lookup->read((string) $operation->input['name']), 'error' => null, 'finished_at' => now()]);
        } finally {
            $lock->release();
        }
    }

    public function failed(?Throwable $exception): void
    {
        $this->end('The lookup did not finish.');
    }

    private function end(string $error): void
    {
        Operation::query()->whereKey($this->operationId)->whereIn('status', ['pending', 'running'])
            ->update(['status' => 'failed', 'error' => $error, 'finished_at' => now()]);
    }
}
