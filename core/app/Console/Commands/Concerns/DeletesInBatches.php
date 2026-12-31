<?php

namespace App\Console\Commands\Concerns;

/**
 * Repeats one bounded delete until nothing expired is left, so a day that creates more rows than one batch holds never builds a
 * backlog. Each batch is its own short transaction. The scheduled runs pass --batches; by hand one batch runs.
 */
trait DeletesInBatches
{
    private const BATCHES_MAX_SECONDS = 300;

    /** @param  callable(): int  $batch  deletes one batch and returns the most rows it took from one table */
    private function repeatBatches(int $size, callable $batch): void
    {
        $left = max(1, min(1000, (int) $this->option('batches')));
        $deadline = hrtime(true) + self::BATCHES_MAX_SECONDS * 1_000_000_000;
        do {
            $deleted = $batch();
        } while (--$left > 0 && $deleted >= $size && hrtime(true) < $deadline);
    }
}
