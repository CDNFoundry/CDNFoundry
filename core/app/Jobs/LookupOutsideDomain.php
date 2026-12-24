<?php

namespace App\Jobs;

use App\Models\Operation;
use App\Support\Investigate\OutsideLookup;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Throwable;

/** Reads what the outside services say about one domain name and keeps it on the operation the caller polls. */
class LookupOutsideDomain implements ShouldQueue
{
    use Queueable;

    public int $tries = 1;

    public int $timeout = 100;

    public function __construct(public string $operationId)
    {
        $this->onQueue('verification');
    }

    public function handle(OutsideLookup $lookup): void
    {
        $operation = Operation::query()->where('type', OutsideLookup::TYPE)->find($this->operationId);
        if ($operation === null || $operation->status !== 'pending') {
            return;
        }
        $operation->update(['status' => 'running', 'started_at' => now(), 'attempts' => $operation->attempts + 1]);
        // Turned off after the request was accepted: nothing is sent.
        if (! OutsideLookup::enabled()) {
            $this->failed(null);

            return;
        }
        $operation->update(['status' => 'succeeded', 'result' => $lookup->read((string) $operation->input['name']), 'error' => null, 'finished_at' => now()]);
    }

    public function failed(?Throwable $exception): void
    {
        Operation::query()->whereKey($this->operationId)->whereIn('status', ['pending', 'running'])
            ->update(['status' => 'failed', 'error' => 'The lookup did not finish.', 'finished_at' => now()]);
    }
}
