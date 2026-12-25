<?php

namespace App\Console\Commands;

use App\Console\Commands\Concerns\DeletesInBatches;
use App\Models\SecurityEvent;
use App\Support\PlatformSettings;
use Illuminate\Console\Command;

class PruneSecurityEvents extends Command
{
    use DeletesInBatches;

    protected $signature = 'cdnf:security-events:prune {--batch=5000 : Rows one batch deletes} {--batches=1 : Most batches one run deletes}';

    protected $description = 'Delete one bounded batch of security events beyond the configured retention window';

    public function handle(PlatformSettings $settings): int
    {
        $batch = max(1, min(10000, (int) $this->option('batch')));
        $before = now()->subDays($settings->integer('operations', 'security_event_retention_days'));
        $deleted = 0;
        $this->repeatBatches($batch, function () use ($batch, $before, &$deleted): int {
            $ids = SecurityEvent::query()->where('occurred_at', '<', $before)->orderBy('id')->limit($batch)->pluck('id');
            $deleted += $count = $ids->isEmpty() ? 0 : SecurityEvent::query()->whereIn('id', $ids)->delete();

            return $count;
        });
        $this->info("Deleted {$deleted} expired security events.");

        return self::SUCCESS;
    }
}
