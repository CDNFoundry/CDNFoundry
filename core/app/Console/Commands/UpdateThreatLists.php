<?php

namespace App\Console\Commands;

use App\Jobs\UpdateThreatList;
use App\Support\ThreatLists\ThreatLists;
use Illuminate\Console\Command;
use Illuminate\Support\Facades\DB;

class UpdateThreatLists extends Command
{
    protected $signature = 'cdnf:threat-lists:update {source? : One source; all due sources when left out} {--force : Read now and accept a large change in size}';

    protected $description = 'Queue the download of the public threat lists that are turned on';

    public function handle(): int
    {
        $source = $this->argument('source');
        if ($source !== null && ! isset(ThreatLists::sources()[$source])) {
            $this->error('Unknown source. Known sources: '.implode(', ', array_keys(ThreatLists::sources())).'.');

            return self::INVALID;
        }
        foreach ($source === null ? array_keys(ThreatLists::sources()) : [$source] as $name) {
            if ($this->option('force') ? ThreatLists::enabled($name) : ThreatLists::due($name)) {
                UpdateThreatList::dispatch($name, (bool) $this->option('force'));
                $this->info("Queued {$name}.");
            }
        }
        foreach (DB::table('threat_list_sources')->orderBy('source')->get() as $state) {
            $this->line("{$state->source}: {$state->entry_count} entries, read ".($state->succeeded_at ?? 'never').($state->error_code === null ? '' : ", last error {$state->error_code}"));
        }

        return self::SUCCESS;
    }
}
