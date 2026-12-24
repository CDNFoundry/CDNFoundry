<?php

namespace App\Actions;

use App\Jobs\CompileChangeLogChunk;
use App\Jobs\PublishChangeLogSegments;
use App\Models\ChangeLogRecompile;
use App\Models\ChangeLogRecompileChunk;
use App\Support\ComputedPlacement;
use App\Support\PlatformSettings;
use Illuminate\Database\UniqueConstraintViolationException;
use Illuminate\Support\Facades\DB;

/**
 * Plans and starts the batched recompile of every domain record into the change log, and resumes one that stopped.
 *
 * It is needed only when the record format is raised (`AppendDomainChangeLogEntries::RECORD_FORMAT`), because a shared
 * object changes as one entry and a domain's own change compiles that domain. The plan is durable: one run row and
 * one row for each range of domain ids, so a restart or a lost queue continues instead of starting again.
 */
final class StartChangeLogRecompile
{
    /**
     * @return ?ChangeLogRecompile the run in flight, just started or failed, or null when the log already has the current format
     */
    public static function execute(bool $force = false): ?ChangeLogRecompile
    {
        $active = ChangeLogRecompile::query()->where('active', true)->first();
        if ($active !== null) {
            return $active;
        }
        $current = AppendDomainChangeLogEntries::currentFormat();
        if (! $force && ChangeLogRecompile::query()->where('status', 'completed')->where('record_format', '>=', $current)->exists()) {
            return null;
        }

        // A run that failed waits for an operator. Planning another every few minutes would only repeat the failure.
        $failed = $force ? null : ChangeLogRecompile::query()->where('status', 'failed')->where('record_format', '>=', $current)->latest('id')->first();
        if ($failed !== null) {
            return $failed;
        }

        if (ComputedPlacement::publishing()) {
            // Hosts are few, so their locations are written before the first chunk of domains.
            AppendEdgeLocationEntries::all();
        }
        $size = app(PlatformSettings::class)->integer('change_log', 'recompile_chunk_domains');
        // The first id of every chunk: the 1st, then every size-th domain in id order. Domains created after this
        // are compiled by their own reconcile, at the current format.
        $firsts = array_map(fn (object $row): int => (int) $row->id, DB::select(
            'select id from (select id, row_number() over (order by id) as position from domains where deleted_at is null) as numbered where (position - 1) % ? = 0 order by id',
            [$size],
        ));
        $last = (int) DB::table('domains')->whereNull('deleted_at')->max('id');
        $total = (int) DB::table('domains')->whereNull('deleted_at')->count();

        try {
            $run = DB::transaction(function () use ($current, $size, $firsts, $last, $total): ChangeLogRecompile {
                $run = ChangeLogRecompile::query()->create([
                    'record_format' => $current, 'status' => $total === 0 ? 'completed' : 'running', 'active' => $total === 0 ? null : true,
                    'chunk_domains' => $size, 'domains_total' => $total, 'started_at' => now(), 'finished_at' => $total === 0 ? now() : null,
                ]);
                foreach (array_chunk($firsts, 1000, true) as $block) {
                    $rows = [];
                    foreach ($block as $index => $first) {
                        $rows[] = [
                            'recompile_id' => $run->id, 'first_domain_id' => $first, 'last_domain_id' => ($firsts[$index + 1] ?? $last + 1) - 1,
                            'status' => 'pending', 'created_at' => now(), 'updated_at' => now(),
                        ];
                    }
                    ChangeLogRecompileChunk::query()->insert($rows);
                }

                return $run;
            });
        } catch (UniqueConstraintViolationException) {
            // Another node planned it first.
            return ChangeLogRecompile::query()->where('active', true)->first();
        }
        if ($run->status === 'running') {
            self::dispatchChunks($run, everyPending: true);
        }

        return $run;
    }

    /**
     * Dispatches every chunk that is pending, failed, or has made no progress for the stale period (its job was lost
     * with the queue). A chunk whose job is still queued is not queued twice: the job is unique.
     *
     * @param  bool  $includeFailed  run chunks that exhausted their tries again, which an operator asks for
     * @param  bool  $everyPending  dispatch every pending chunk, as a new run does, not only the stale ones
     * @return int the chunks dispatched
     */
    public static function dispatchChunks(ChangeLogRecompile $run, bool $includeFailed = false, bool $everyPending = false): int
    {
        if ($includeFailed) {
            ChangeLogRecompileChunk::query()->where('recompile_id', $run->id)->where('status', 'failed')->update(['status' => 'pending', 'attempts' => 0, 'updated_at' => now()]);
            ChangeLogRecompile::query()->whereKey($run->id)->where('status', 'failed')->update(['status' => 'running', 'active' => true, 'finished_at' => null, 'updated_at' => now()]);
        }
        $stale = now()->subMinutes((int) config('change_log.recompile.stale_minutes'));
        $dispatched = 0;
        ChangeLogRecompileChunk::query()->where('recompile_id', $run->id)->whereIn('status', ['pending', 'running'])
            ->when(! $everyPending, fn ($query) => $query->where('updated_at', '<', $stale))
            ->orderBy('first_domain_id')->select('id')->chunkById(1000, function ($chunks) use (&$dispatched): void {
                foreach ($chunks as $chunk) {
                    CompileChangeLogChunk::dispatch($chunk->id);
                    $dispatched++;
                }
            });
        // A run with nothing left to dispatch may only be waiting to be closed.
        CompileChangeLogChunk::finish($run->id);
        if ($dispatched === 0) {
            PublishChangeLogSegments::dispatch();
        }

        return $dispatched;
    }
}
