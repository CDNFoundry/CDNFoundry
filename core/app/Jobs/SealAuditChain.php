<?php

namespace App\Jobs;

use App\Support\Audit\AuditChain;
use App\Support\ControlPlane;
use Illuminate\Contracts\Queue\ShouldBeUnique;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;

/**
 * Each minute: chain what is waiting, copy new entries to the log path and check the next part of the chain. A queue
 * worker runs it because what a worker logs is collected from the host, unlike the output of a scheduled process.
 */
class SealAuditChain implements ShouldBeUnique, ShouldQueue
{
    use Queueable;

    public int $tries = 1;

    public int $timeout = 90;

    public int $uniqueFor = 120;

    public function __construct()
    {
        $this->onQueue('interactive');
    }

    public function handle(): void
    {
        if (! ControlPlane::mayRun()) {
            return;
        }
        AuditChain::sealAll();
        AuditChain::export();
        AuditChain::verify();
    }
}
