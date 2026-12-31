<?php

namespace App\Jobs;

use App\Actions\PruneChangeLogHistory;
use Illuminate\Contracts\Queue\ShouldBeUniqueUntilProcessing;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Facades\Log;
use Illuminate\Support\Facades\Storage;

/** One bounded run of change log retention. Idempotent: a run that stops part way is finished by the next. */
class PruneChangeLog implements ShouldBeUniqueUntilProcessing, ShouldQueue
{
    use Queueable;

    public int $tries = 1;

    public int $timeout = 600;

    public int $uniqueFor = 900;

    public function __construct()
    {
        $this->onQueue('change_log_recompile');
    }

    public function uniqueId(): string
    {
        return 'change-log-retention';
    }

    public function handle(): void
    {
        $result = PruneChangeLogHistory::execute();
        if (config('change_log.store_enabled')) {
            $disk = Storage::disk((string) config('change_log.disk'));
            $files = [...$result['segments'], ...array_map(PublishChangeLogSegments::objectKey(...), $result['objects'])];
            // Best effort: nothing names a file left behind, and PostgreSQL is what the store is rebuilt from.
            foreach (array_chunk($files, 500) as $chunk) {
                rescue(fn () => $disk->delete($chunk));
            }
        }
        Log::info('change log retention ran', ['event' => 'change_log_pruned', 'segments' => count($result['segments']), 'entries' => $result['entries'], 'objects' => count($result['objects'])]);
        if ($result['more']) {
            self::dispatch();
        }
    }
}
