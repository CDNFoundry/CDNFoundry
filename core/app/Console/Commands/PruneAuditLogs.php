<?php

namespace App\Console\Commands;

use App\Console\Commands\Concerns\DeletesInBatches;
use App\Support\Audit\AuditChain;
use App\Support\PlatformSettings;
use Illuminate\Console\Command;

class PruneAuditLogs extends Command
{
    use DeletesInBatches;

    protected $signature = 'cdnf:audit:prune {--batch=1000 : Rows one batch deletes} {--batches=1 : Most batches one run deletes}';

    protected $description = 'Delete one bounded batch of audit events beyond the configured retention window';

    public function handle(PlatformSettings $settings): int
    {
        $batch = max(1, min(10000, (int) $this->option('batch')));
        $before = now()->subDays($settings->integer('operations', 'audit_retention_days'));
        $deleted = 0;
        $this->repeatBatches($batch, function () use ($batch, $before, &$deleted): int {
            $deleted += $count = AuditChain::prune($before, $batch);

            return $count;
        });
        if (AuditChain::isBroken()) {
            $this->error('The audit chain is broken, so nothing is pruned until it is examined. See cdnf:audit:verify.');

            return self::FAILURE;
        }
        $this->info("Deleted {$deleted} expired audit events.");

        return self::SUCCESS;
    }
}
