<?php

namespace App\Console\Commands;

use App\Jobs\PruneChangeLog;
use App\Support\PlatformSettings;
use Illuminate\Console\Command;

class PruneChangeLogCommand extends Command
{
    protected $signature = 'cdnf:change-log:prune';

    protected $description = 'Queue the removal of change log history that no reader needs, when retention is on';

    public function handle(PlatformSettings $settings): int
    {
        // Without snapshots a new host reads the whole log, so nothing may be removed.
        if (! $settings->valueOrDefault('change_log', 'retention_enabled') || ! $settings->valueOrDefault('change_log', 'snapshots_enabled')) {
            $this->info('Change log retention is off.');

            return self::SUCCESS;
        }
        PruneChangeLog::dispatch();
        $this->info('Queued change log retention.');

        return self::SUCCESS;
    }
}
