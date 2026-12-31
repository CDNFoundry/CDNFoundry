<?php

namespace App\Console\Commands;

use App\Jobs\WriteChangeLogSnapshot;
use App\Models\ChangeLogEntry;
use App\Models\ChangeLogSegment;
use App\Models\ChangeLogSnapshot;
use App\Support\ArtifactSigner;
use App\Support\PlatformSettings;
use Illuminate\Console\Command;
use Illuminate\Support\Facades\DB;

class SnapshotChangeLog extends Command
{
    protected $signature = 'cdnf:change-log:snapshot {--force : Write one now, even when none is due}';

    protected $description = 'Queue a signed full snapshot of the change log when one is due';

    public function handle(PlatformSettings $settings): int
    {
        if (! $settings->valueOrDefault('change_log', 'snapshots_enabled')) {
            $this->info('Full snapshots are off.');

            return self::SUCCESS;
        }
        if (! $this->option('force') && ! $this->due()) {
            $this->info('No snapshot is due.');

            return self::SUCCESS;
        }
        WriteChangeLogSnapshot::dispatch();
        $this->info('Queued a snapshot.');

        return self::SUCCESS;
    }

    /** Due when nothing was written yet, when the log moved and the interval passed, or after a large change. */
    private function due(): bool
    {
        $published = (int) ChangeLogSegment::query()->whereNotNull('published_at')->max('last_sequence');
        if ($published === 0) {
            return false;
        }
        if (ChangeLogSnapshot::query()->whereNull('published_at')->exists()) {
            return true;
        }
        $newest = ChangeLogSnapshot::query()->orderByDesc('sequence')->first();
        if ($newest === null || ! ArtifactSigner::verifySnapshot($newest)) {
            return true;
        }
        if ($published <= (int) $newest->sequence) {
            return false;
        }
        if ($newest->created_at->lte(now()->subHours((int) config('change_log.snapshot.interval_hours')))) {
            return true;
        }
        $large = (int) config('change_log.snapshot.large_change_entries');

        $entries = ChangeLogEntry::query()->select('sequence')->where('sequence', '>', $newest->sequence)->limit($large);

        return DB::query()->fromSub($entries, 'entries')->count() >= $large;
    }
}
