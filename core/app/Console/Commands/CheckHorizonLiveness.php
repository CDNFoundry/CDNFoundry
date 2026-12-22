<?php

namespace App\Console\Commands;

use Illuminate\Console\Command;
use Laravel\Horizon\Contracts\MasterSupervisorRepository;
use Laravel\Horizon\MasterSupervisor;

class CheckHorizonLiveness extends Command
{
    protected $signature = 'cdnf:horizon:check';

    protected $description = 'Fail unless the Horizon of this host is running (container health check)';

    public function handle(MasterSupervisorRepository $masters): int
    {
        // `horizon:status` is satisfied by any node's Horizon, which would hide this one being dead.
        $prefix = MasterSupervisor::basename().'-';
        $mine = collect($masters->all())->filter(fn (object $master): bool => str_starts_with($master->name, $prefix));
        if ($mine->isEmpty() || $mine->contains(fn (object $master): bool => $master->status === 'paused')) {
            $this->error('Horizon is not running on this host.');

            return self::FAILURE;
        }

        return self::SUCCESS;
    }
}
