<?php

namespace App\Console\Commands;

use App\Support\Protection\Freeze;
use Illuminate\Console\Command;

class PlatformFreezeOn extends Command
{
    protected $signature = 'cdnf:platform:freeze {--reason= : Why changes are frozen, shown in both panels}';

    protected $description = 'Stop every change to desired state while an incident is examined; traffic, DNS and renewal continue';

    public function handle(): int
    {
        $reason = trim((string) ($this->option('reason') ?: 'Frozen on the control host'));
        $freeze = Freeze::set(mb_substr($reason, 0, 500), 'host');
        $this->info("Changes are frozen since {$freeze->frozen_at->toIso8601String()}. Lift the freeze here with: php artisan cdnf:platform:unfreeze");

        return self::SUCCESS;
    }
}
