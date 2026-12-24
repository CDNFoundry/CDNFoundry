<?php

namespace App\Console\Commands;

use App\Support\Audit\AuditChain;
use Illuminate\Console\Command;

class SealAudit extends Command
{
    protected $signature = 'cdnf:audit:seal';

    protected $description = 'Chain the audit entries that have no link yet';

    public function handle(): int
    {
        $this->info('Chained '.AuditChain::sealAll(300).' audit entries.');

        return self::SUCCESS;
    }
}
