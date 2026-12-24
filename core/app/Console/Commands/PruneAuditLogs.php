<?php

namespace App\Console\Commands;

use App\Support\Audit\AuditChain;
use App\Support\PlatformSettings;
use Illuminate\Console\Command;

class PruneAuditLogs extends Command
{
    protected $signature = 'cdnf:audit:prune {--batch=1000}';

    protected $description = 'Delete one bounded batch of audit events beyond the configured retention window';

    public function handle(PlatformSettings $settings): int
    {
        $batch = max(1, min(10000, (int) $this->option('batch')));
        $deleted = AuditChain::prune(now()->subDays($settings->integer('operations', 'audit_retention_days')), $batch);
        if (AuditChain::isBroken()) {
            $this->error('The audit chain is broken, so nothing is pruned until it is examined. See cdnf:audit:verify.');

            return self::FAILURE;
        }
        $this->info("Deleted {$deleted} expired audit events.");

        return self::SUCCESS;
    }
}
