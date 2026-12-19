<?php

namespace App\Console\Commands;

use App\Support\ControlPlaneGauges;
use App\Support\SystemHealth;
use Illuminate\Console\Command;

class PublishControlPlaneGauges extends Command
{
    protected $signature = 'cdnf:metrics:snapshot';

    protected $description = 'Compute the control-plane /metrics gauges and store them for the endpoint to serve';

    public function handle(ControlPlaneGauges $gauges, SystemHealth $health): int
    {
        $snapshot = $gauges->refresh($health);
        if ($snapshot === null) {
            $this->error('The gauges could not be computed; the previous snapshot stays in place and ages.');

            return self::FAILURE;
        }
        $this->info(sprintf('Stored %d gauge lines in %d ms.', substr_count($snapshot['lines'], "\n") + 1, $snapshot['duration_ms']));

        return self::SUCCESS;
    }
}
