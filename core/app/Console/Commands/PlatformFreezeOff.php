<?php

namespace App\Console\Commands;

use App\Support\Protection\Freeze;
use Illuminate\Console\Command;

class PlatformFreezeOff extends Command
{
    protected $signature = 'cdnf:platform:unfreeze';

    protected $description = 'Lift the freeze, including one that was set on the control host';

    public function handle(): int
    {
        $this->info(Freeze::lift('host') ? 'The freeze is lifted. Changes are accepted again.' : 'Changes were not frozen.');

        return self::SUCCESS;
    }
}
