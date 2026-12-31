<?php

namespace App\Console\Commands;

use App\Jobs\MeasureNetwork;
use App\Jobs\ReadTargetRouting;
use App\Models\NetworkTarget;
use App\Support\Internet\IncidentRules;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\Measurements;
use Illuminate\Console\Command;
use Throwable;

class RunInternetIntelligence extends Command
{
    protected $signature = 'cdnf:internet:run';

    protected $description = 'Queue the due measurements and routing readings of watched targets, and evaluate their incidents';

    public function handle(): int
    {
        // Answers that are owed end also after the feature was turned off.
        $expired = Measurements::expire();
        if (! InternetIntelligence::enabled()) {
            return self::SUCCESS;
        }
        $measured = $read = 0;
        $public = InternetIntelligence::publicSources();
        $routing = $public ? InternetIntelligence::routingInterval() : 60;
        foreach (NetworkTarget::query()->where('enabled', true)->orderBy('id')->limit(InternetIntelligence::MAX_TARGETS)->get() as $target) {
            $now = now();
            if ($target->isMeasured() && ($target->next_measurement_at === null || $target->next_measurement_at->lte($now))) {
                // The next round is set before the work is queued, so a slow queue never piles rounds up.
                $target->update(['next_measurement_at' => $now->addMinutes($target->interval_minutes)]);
                MeasureNetwork::dispatch($target->id);
                $measured++;
            }
            if ($public && ($target->next_routing_at === null || $target->next_routing_at->lte($now))) {
                $target->update(['next_routing_at' => $now->addMinutes($routing)]);
                ReadTargetRouting::dispatch($target->id);
                $read++;
            }
            try {
                IncidentRules::evaluate($target);
            } catch (Throwable $exception) {
                // One target that cannot be judged must not stop the others.
                report($exception);
            }
        }
        $this->info("Queued {$measured} measurements and {$read} routing readings; {$expired} answers did not come.");

        return self::SUCCESS;
    }
}
