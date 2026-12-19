<?php

namespace App\Console\Commands;

use App\Actions\StartChangeLogRecompile;
use App\Models\ChangeLogRecompile;
use Illuminate\Console\Command;

class RecompileChangeLog extends Command
{
    protected $signature = 'cdnf:change-log:recompile {--force : Write every domain again even when the log already has the current record format} {--retry-failed : Run the chunks of a failed run again} {--status : Show the latest run and change nothing}';

    protected $description = 'Write every domain record to the change log in batches when the record format changed, or continue a run that stopped';

    public function handle(): int
    {
        if ($this->option('status')) {
            return $this->report(ChangeLogRecompile::query()->latest('id')->first());
        }
        if ($this->option('retry-failed')) {
            $run = ChangeLogRecompile::query()->where('status', 'failed')->latest('id')->first();
            if ($run === null) {
                $this->info('No failed recompile to retry.');

                return self::SUCCESS;
            }
            $this->info('Dispatched '.StartChangeLogRecompile::dispatchChunks($run, includeFailed: true, everyPending: true).' chunks again.');

            return self::SUCCESS;
        }

        $before = ChangeLogRecompile::query()->where('active', true)->value('id');
        $run = StartChangeLogRecompile::execute((bool) $this->option('force'));
        if ($run === null) {
            $this->info('The change log already has the current record format.');

            return self::SUCCESS;
        }
        if ($run->id === $before) {
            // A run in flight continues: only chunks that stopped moving are dispatched again.
            $this->info('Dispatched '.StartChangeLogRecompile::dispatchChunks($run).' stalled chunks of recompile '.$run->id.'.');

            return self::SUCCESS;
        }

        return $this->report($run);
    }

    private function report(?ChangeLogRecompile $run): int
    {
        if ($run === null) {
            $this->info('No recompile has run.');

            return self::SUCCESS;
        }
        $run->refresh();
        $chunks = $run->chunks()->selectRaw('status, count(*) as total')->groupBy('status')->pluck('total', 'status');
        $this->line(sprintf(
            'Recompile %d, record format %d, %s: %d of %d domains compiled, %d entries appended, %d skipped, %d rejected. Chunks: %s.',
            $run->id, $run->record_format, $run->status, $run->domains_compiled, $run->domains_total, $run->entries_appended, $run->domains_skipped, $run->domains_rejected,
            $chunks->isEmpty() ? 'none' : $chunks->map(fn (int $total, string $status): string => "{$total} {$status}")->implode(', '),
        ));
        $time = $run->chunks()->toBase()->where('status', 'completed')->selectRaw('count(*) as total, avg(compile_milliseconds) as compile, avg(append_milliseconds) as append, avg(lock_milliseconds) as locked')->first();
        if ($time !== null && (int) $time->total > 0) {
            $this->line(sprintf('A finished chunk took %d ms to compile and %d ms to append on average, holding the log writer for %d ms.', (int) $time->compile, (int) $time->append, (int) $time->locked));
        }
        if ($run->last_error !== null) {
            $this->warn('Last error: '.$run->last_error);
        }

        return $run->status === 'failed' ? self::FAILURE : self::SUCCESS;
    }
}
