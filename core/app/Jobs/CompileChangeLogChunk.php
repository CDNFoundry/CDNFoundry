<?php

namespace App\Jobs;

use App\Actions\AppendChangeLogEntries;
use App\Actions\AppendDomainChangeLogEntries;
use App\Actions\CompileDomainSnapshot;
use App\Enums\DomainLifecycleState;
use App\Models\ChangeLogRecompile;
use App\Models\ChangeLogRecompileChunk;
use App\Models\Domain;
use App\Models\DomainEdgePlacement;
use App\Models\EdgePool;
use App\Support\ComputedPlacement;
use App\Support\PlacementLayout;
use Illuminate\Contracts\Queue\ShouldBeUniqueUntilProcessing;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Collection;
use Illuminate\Support\Facades\DB;
use Throwable;

/**
 * Compiles one chunk of a batched recompile: the domains of one id range, written to the change log with one
 * multi-row append. It runs on its own lane, so a platform-wide recompile never queues ahead of a customer's compile.
 *
 * Idempotent: a domain whose record already is the latest appends nothing, so running a chunk twice, or after a
 * crash between the append and the status update, is safe. Obsolete work is skipped: a domain whose revision moved
 * while the chunk compiled is left to its own reconcile, which wrote newer entries. A domain that cannot be compiled
 * or is over the object limit is counted and left as it was; the rest of the chunk is written.
 */
class CompileChangeLogChunk implements ShouldBeUniqueUntilProcessing, ShouldQueue
{
    use Queueable;

    public int $uniqueFor = 900;

    public int $tries = 3;

    public int $timeout = 540;

    public function __construct(public int $chunkId)
    {
        $this->onQueue('change_log_recompile');
        $this->tries = (int) config('change_log.recompile.chunk_tries');
    }

    public function uniqueId(): string
    {
        return 'change-log-recompile-chunk:'.$this->chunkId;
    }

    /** @return list<int> seconds between attempts */
    public function backoff(): array
    {
        return [10, 60];
    }

    public function handle(): void
    {
        $chunk = ChangeLogRecompileChunk::query()->find($this->chunkId);
        $run = $chunk?->recompile;
        // A finished chunk, or a chunk of a run that is no longer in flight, has nothing left to do.
        if ($chunk === null || $run === null || $run->status !== 'running' || $chunk->status === 'completed') {
            return;
        }
        $chunk->update(['status' => 'running', 'attempts' => $chunk->attempts + 1]);
        $started = hrtime(true);

        $domains = Domain::query()->with(['dnsRecords', 'activeTlsCertificate', 'tlsCertificates'])
            ->whereBetween('id', [$chunk->first_domain_id, $chunk->last_domain_id])->orderBy('id')->get();
        $placements = DomainEdgePlacement::query()->whereIn('domain_id', $domains->modelKeys())->get()->keyBy('domain_id');
        $pools = EdgePool::query()->whereIn('id', $placements->flatMap(fn (DomainEdgePlacement $placement): array => [$placement->active_pool_id, $placement->target_pool_id])->filter()->unique()->all())->get()->keyBy('id');

        $layout = ComputedPlacement::publishing() ? PlacementLayout::load() : null;
        $groups = [];
        $skipped = 0;
        $rejected = 0;
        $firstError = null;
        foreach ($domains as $domain) {
            try {
                $objects = $this->objects($domain, $placements->get($domain->id), $pools, $layout);
            } catch (Throwable $exception) {
                $rejected++;
                $firstError ??= mb_substr("domain {$domain->id}: ".$exception->getMessage(), 0, 500);

                continue;
            }
            if ($objects === null) {
                $skipped++;

                continue;
            }
            $groups[] = ['domain_id' => $domain->id, 'revision' => $domain->revision, 'objects' => $objects];
        }

        $compiledAt = hrtime(true);
        $result = AppendChangeLogEntries::executeGuarded($groups);
        $appendedAt = hrtime(true);
        $skipped += count($result['superseded']);
        $rejected += count($result['rejected']);
        $firstError ??= $result['rejected'] === [] ? null : mb_substr('domain '.array_key_first($result['rejected']).': '.reset($result['rejected']), 0, 500);

        $compiled = count($groups) - count($result['superseded']) - count($result['rejected']);
        $chunk->update([
            'status' => 'completed', 'domains_compiled' => $compiled, 'entries_appended' => $result['appended'],
            'domains_skipped' => $skipped, 'domains_rejected' => $rejected, 'last_error' => $firstError, 'finished_at' => now(),
            'compile_milliseconds' => intdiv($compiledAt - $started, 1_000_000), 'append_milliseconds' => intdiv($appendedAt - $compiledAt, 1_000_000), 'lock_milliseconds' => $result['lock_milliseconds'],
        ]);
        ChangeLogRecompile::query()->whereKey($run->id)->update([
            'domains_compiled' => DB::raw('domains_compiled + '.$compiled), 'entries_appended' => DB::raw('entries_appended + '.$result['appended']),
            'domains_skipped' => DB::raw('domains_skipped + '.$skipped), 'domains_rejected' => DB::raw('domains_rejected + '.$rejected),
            ...($firstError === null ? [] : ['last_error' => $firstError]), 'updated_at' => now(),
        ]);
        if (self::finish($run->id)) {
            PublishChangeLogSegments::dispatch();
        }
    }

    public function failed(Throwable $exception): void
    {
        $chunk = ChangeLogRecompileChunk::query()->find($this->chunkId);
        if ($chunk === null || $chunk->status === 'completed') {
            return;
        }
        $message = mb_substr($exception->getMessage(), 0, 500);
        $chunk->update(['status' => 'failed', 'last_error' => $message, 'finished_at' => now()]);
        ChangeLogRecompile::query()->whereKey($chunk->recompile_id)->update(['last_error' => $message, 'updated_at' => now()]);
        self::finish($chunk->recompile_id);
    }

    /**
     * Ends the run when no chunk is waiting or running: completed when every chunk completed, failed when one did not.
     * One statement each, so two chunks that end together close the run once.
     *
     * @return bool true when this call closed the run as completed
     */
    public static function finish(int $recompileId): bool
    {
        $open = fn ($query) => $query->select(DB::raw(1))->from('change_log_recompile_chunks')->where('recompile_id', $recompileId)->whereIn('status', ['pending', 'running']);
        $failed = fn ($query) => $query->select(DB::raw(1))->from('change_log_recompile_chunks')->where('recompile_id', $recompileId)->where('status', 'failed');
        $closed = fn (string $status) => ChangeLogRecompile::query()->whereKey($recompileId)->where('status', 'running')->whereNotExists($open)
            ->when($status === 'completed', fn ($query) => $query->whereNotExists($failed), fn ($query) => $query->whereExists($failed))
            ->update(['status' => $status, 'active' => null, 'finished_at' => now(), 'updated_at' => now()]);

        if ($closed('completed') === 1) {
            return true;
        }
        $closed('failed');

        return false;
    }

    /**
     * The objects of one domain, or null when it is not compiled here: it has proxied records but no placement yet, so
     * its own reconcile writes it when it is placed.
     *
     * @param  Collection<int, EdgePool>  $pools
     * @return list<array{kind: string, key: string, body: array<mixed>|null}>|null
     */
    private function objects(Domain $domain, ?DomainEdgePlacement $placement, $pools, ?PlacementLayout $layout): ?array
    {
        $retiring = $domain->lifecycle_state === DomainLifecycleState::Deprovisioning && $domain->deprovision_after?->isPast();
        $records = $retiring ? collect() : $domain->dnsRecords->where('mode', 'proxied')->sortBy('name')->values();
        if ($records->isEmpty()) {
            return [
                ['kind' => 'domain', 'key' => $domain->name, 'body' => null],
                ...(ComputedPlacement::publishing() ? [['kind' => 'placement', 'key' => $domain->name, 'body' => null]] : []),
            ];
        }
        if ($placement === null) {
            return null;
        }
        $targetPool = $pools->get($placement->target_pool_id ?? $placement->active_pool_id);
        if ($targetPool === null) {
            return null;
        }
        $poolNames = $pools->filter(fn (EdgePool $pool): bool => in_array($pool->id, [$placement->active_pool_id, $placement->target_pool_id], true))->pluck('name')->sort()->values()->all();
        $snapshot = CompileDomainSnapshot::execute($domain, $domain->revision, $targetPool, $poolNames, $records);

        return AppendDomainChangeLogEntries::objects($domain, $snapshot, $targetPool, $layout);
    }
}
