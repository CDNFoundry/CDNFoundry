<?php

namespace App\Jobs;

use App\Support\ThreatLists\ThreatLists;
use Illuminate\Contracts\Queue\ShouldBeUnique;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;

/** Downloads one public list and makes it the active version when it is valid. */
class UpdateThreatList implements ShouldBeUnique, ShouldQueue
{
    use Queueable;

    public int $tries = 1;

    public int $timeout = 280;

    public int $uniqueFor = 900;

    public function __construct(public string $source, public bool $force = false)
    {
        $this->onQueue('bulk_maintenance');
    }

    public function uniqueId(): string
    {
        return $this->source;
    }

    public function handle(): void
    {
        if (isset(ThreatLists::sources()[$this->source]) && ThreatLists::enabled($this->source)) {
            ThreatLists::update($this->source, $this->force);
        }
    }
}
