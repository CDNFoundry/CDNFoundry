<?php

namespace App\Jobs;

use App\Support\ControlPlane;
use Illuminate\Bus\Queueable;
use Illuminate\Contracts\Queue\ShouldBeUnique;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Bus\Dispatchable;
use Illuminate\Queue\InteractsWithQueue;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\Log;

/**
 * A scheduled command run by a queue worker instead of a new PHP process, used with several application nodes. Only one run of a
 * command waits or runs at a time. The lock outlives the time limit of a run, and a run lost with its node delays the command by minutes, not hours.
 */
class RunScheduledCommand implements ShouldBeUnique, ShouldQueue
{
    use Dispatchable, InteractsWithQueue, Queueable;

    public int $tries = 1;

    public int $timeout = 240;

    public int $uniqueFor = 270;

    public function __construct(public string $command, string $queue = 'scheduled')
    {
        $this->onQueue($queue);
    }

    public function uniqueId(): string
    {
        return $this->command;
    }

    public function handle(): void
    {
        if (! ControlPlane::mayRun()) {
            return;
        }
        if (($status = Artisan::call($this->command)) !== 0) {
            Log::warning('A scheduled command failed.', ['command' => $this->command, 'exit_status' => $status]);
        }
    }
}
