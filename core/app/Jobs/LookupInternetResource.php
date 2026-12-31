<?php

namespace App\Jobs;

use App\Models\Operation;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\InternetLookup;
use DateTimeInterface;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Queue\Middleware\WithoutOverlapping;
use Throwable;

/** Reads what the registries and the route collections say about one resource. One question series runs at a time. */
class LookupInternetResource implements ShouldQueue
{
    use Queueable;

    public const LOCK = 'internet-public-sources';

    public int $maxExceptions = 1;

    public int $timeout = 110;

    public function __construct(public string $operationId)
    {
        $this->onQueue('verification');
    }

    /** @return list<object> */
    public function middleware(): array
    {
        return [(new WithoutOverlapping(self::LOCK))->shared()->releaseAfter(3)->expireAfter(120)];
    }

    public function retryUntil(): DateTimeInterface
    {
        return now()->addMinutes(5);
    }

    public function handle(): void
    {
        $operation = Operation::query()->where('type', InternetLookup::OPERATION)->where('status', 'pending')->find($this->operationId);
        if ($operation === null) {
            return;
        }
        if (! InternetIntelligence::publicSources()) {
            $this->failed(null);

            return;
        }
        $operation->update(['status' => 'running', 'started_at' => now()]);
        $operation->update(['status' => 'succeeded', 'result' => InternetLookup::read($operation->input['kind'], $operation->input['value']), 'finished_at' => now()]);
    }

    public function failed(?Throwable $exception): void
    {
        Operation::query()->whereKey($this->operationId)->whereIn('status', ['pending', 'running'])->update(['status' => 'failed', 'error' => 'The lookup did not finish.', 'finished_at' => now()]);
    }
}
