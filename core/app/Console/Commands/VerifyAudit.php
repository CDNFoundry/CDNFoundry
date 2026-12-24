<?php

namespace App\Console\Commands;

use App\Support\Audit\AuditChain;
use Illuminate\Console\Command;

class VerifyAudit extends Command
{
    protected $signature = 'cdnf:audit:verify
        {--accept-break= : After examining a break, the reason for chaining the remaining entries again}';

    protected $description = 'Check every audit entry against the chain and print the head to compare with a copy kept outside';

    public function handle(): int
    {
        if (($reason = trim((string) $this->option('accept-break'))) !== '') {
            if (! AuditChain::acceptBreak($reason)) {
                $this->info('The chain is not marked as broken.');
            }
        }
        AuditChain::sealAll(300);
        $first = true;
        do {
            $broken = AuditChain::verify(5000, $first);
            $first = false;
            $status = AuditChain::status();
            // The cursor goes back to the start of the chain when a full pass has finished.
        } while ($broken === null && $status['verified_sequence'] !== $status['anchor_sequence']);
        if ($broken !== null) {
            $this->error("The audit chain is broken at entry {$broken} of the chain: {$status['broken_reason']}");

            return self::FAILURE;
        }
        $this->info("The audit chain is complete from entry {$status['anchor_sequence']} to {$status['head_sequence']}.");
        $this->line("Head hash: {$status['head_hash']}");

        return self::SUCCESS;
    }
}
