<?php

namespace App\Support;

use App\Models\CachePurge;
use App\Models\Edge;
use App\Models\EdgeTask;
use App\Models\Operation;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Str;
use Throwable;

/**
 * Purges delivered as one ordered, signed list that each edge reads. A purge is one row of `cache_purges` marked
 * `delivered_by_log`, ordered by its `sequence`; a host that follows the log needs no task for it. The host applies
 * the entries as markers in its runtime store, so a marker is never evicted before it expires.
 */
final class PurgeLog
{
    private const TASKS_PER_LEAVE = 500;

    /** Counts announcements, so a waiting reader looks in the database only after a purge was committed. */
    private const GENERATION_KEY = 'purge_log:generation';

    public static function enabled(): bool
    {
        return (bool) app(PlatformSettings::class)->valueOrDefault('purge_log', 'enabled');
    }

    /**
     * Hosts that asked for the log recently. A purge reaches them by the log and not as a task.
     *
     * @param  Builder<Edge>  $edges
     * @return Builder<Edge>
     */
    public static function followers(Builder $edges): Builder
    {
        return $edges->whereNotNull('purge_log_applied_sequence')->where('purge_log_polled_at', '>=', now()->subSeconds((int) config('change_log.purge_log.enrolment_seconds')));
    }

    /**
     * Hosts that do not follow the log, or stopped asking: they keep receiving tasks.
     *
     * @param  Builder<Edge>  $edges
     * @return Builder<Edge>
     */
    public static function nonFollowers(Builder $edges): Builder
    {
        return $edges->where(fn (Builder $query) => $query->whereNull('purge_log_applied_sequence')->orWhereNull('purge_log_polled_at')
            ->orWhere('purge_log_polled_at', '<', now()->subSeconds((int) config('change_log.purge_log.enrolment_seconds'))));
    }

    public static function databaseHead(): int
    {
        return (int) CachePurge::query()->where('delivered_by_log', true)->max('sequence');
    }

    /** The highest sequence whose rows were pruned: a reader behind it cannot be told what it missed. */
    public static function prunedSequence(): int
    {
        return (int) DB::table('purge_log_state')->where('id', 1)->value('pruned_sequence');
    }

    public static function notePruned(int $sequence): void
    {
        DB::table('purge_log_state')->where('id', 1)->where('pruned_sequence', '<', $sequence)->update(['pruned_sequence' => $sequence]);
    }

    /** @phpstan-impure */
    public static function hasNewer(int $after): bool
    {
        return CachePurge::query()->where('delivered_by_log', true)->where('sequence', '>', $after)->exists() || self::prunedSequence() > $after;
    }

    /** A hint that changes with every announced purge. Null when the cache is unreachable. */
    public static function generation(): ?int
    {
        try {
            return (int) Cache::get(self::GENERATION_KEY, 0);
        } catch (Throwable) {
            return null;
        }
    }

    /** Called after the purge's transaction commits, so a waiting reader looks only for what is already visible. */
    public static function announce(): void
    {
        try {
            Cache::add(self::GENERATION_KEY, 0, 86400);
            Cache::increment(self::GENERATION_KEY);
        } catch (Throwable $exception) {
            report($exception);
        }
    }

    /**
     * Takes the order of the log for the rest of the transaction, so a purge that commits later never has a lower
     * sequence than one a reader has already seen. The lock is held until the commit and nothing slow runs under it.
     */
    public static function orderCommits(): void
    {
        if (DB::getDriverName() === 'pgsql') {
            DB::selectOne('SELECT pg_advisory_xact_lock(?)', [7_240_001]);
        }
    }

    /**
     * The entries after a sequence, oldest first, and the signed envelope a reader verifies. The entries travel as one
     * canonical JSON text, so the digest the reader checks covers exactly the bytes it parses. `floor` is above zero
     * when rows the reader has not seen were pruned: everything it cached up to that sequence is stale.
     *
     * @return array{entries_json: string, after: int, first: int, last: int, count: int, floor: int, digest: string, signature: string, head: int}|null
     */
    public static function batch(int $after, int $limit): ?array
    {
        $pruned = self::prunedSequence();
        $floor = $pruned > $after ? $pruned : 0;
        $entries = [];
        $bytes = 0;
        $maximumBytes = (int) config('change_log.purge_log.response_bytes');
        $purges = CachePurge::query()->with('domain:id,name')->whereHas('domain')->where('delivered_by_log', true)->where('sequence', '>', $after)
            ->orderBy('sequence')->limit($limit)->get(['id', 'domain_id', 'type', 'cache_epoch', 'cache_keys', 'sequence', 'created_at']);
        foreach ($purges as $purge) {
            $entry = [
                'sequence' => (int) $purge->sequence, 'domain' => (string) $purge->domain?->getAttribute('name'), 'type' => $purge->type,
                'cache_epoch' => (int) $purge->cache_epoch, 'cache_keys' => array_values($purge->cache_keys ?? []),
                'at' => $purge->created_at?->getTimestamp() ?? time(),
            ];
            $size = strlen(json_encode($entry, JSON_UNESCAPED_SLASHES));
            if ($entries !== [] && $bytes + $size > $maximumBytes) {
                break;
            }
            $entries[] = $entry;
            $bytes += $size;
        }
        if ($entries === [] && $floor === 0) {
            return null;
        }
        $json = ArtifactSigner::encode($entries);
        $first = $entries === [] ? 0 : $entries[0]['sequence'];
        $last = $entries === [] ? $floor : $entries[array_key_last($entries)]['sequence'];
        $digest = hash('sha256', $json);

        return [
            'entries_json' => $json, 'after' => $after, 'first' => $first, 'last' => $last, 'count' => count($entries), 'floor' => $floor, 'digest' => $digest,
            'signature' => ArtifactSigner::sign(self::message($after, $first, $last, count($entries), $floor, $digest)),
            'head' => max(self::databaseHead(), $last),
        ];
    }

    public static function message(int $after, int $first, int $last, int $count, int $floor, string $digest): string
    {
        return "purge-log|{$after}|{$first}|{$last}|{$count}|{$floor}|{$digest}";
    }

    /**
     * Records what a host applied. Applying is monotonic and never beyond the log, and reporting is what keeps a host
     * enrolled. Returns whether its position moved.
     */
    public static function note(Edge $edge, int $sequence): bool
    {
        $sequence = min($sequence, max(self::databaseHead(), self::prunedSequence()));
        $moved = $edge->purge_log_applied_sequence === null || $sequence > (int) $edge->purge_log_applied_sequence;
        $polled = $edge->purge_log_polled_at;
        $stale = $polled === null || CarbonImmutable::parse($polled)->lt(now()->subSeconds(30));
        if ($moved || $stale) {
            $edge->forceFill([
                'purge_log_applied_sequence' => $moved ? $sequence : $edge->purge_log_applied_sequence, 'purge_log_polled_at' => now(),
            ])->save();
        }

        return $moved;
    }

    /**
     * A host that stopped following the log gets tasks for the purges it has not applied and that are still open. One
     * call creates a bounded number; the host stays a follower until a call finds no more, so none is skipped.
     */
    public static function leave(Edge $edge): void
    {
        $purges = CachePurge::query()->with('domain:id,name')->whereHas('domain')->where('delivered_by_log', true)
            ->whereIn('status', ['pending', 'running'])->where('sequence', '>', (int) $edge->purge_log_applied_sequence)
            ->orderBy('sequence')->limit(self::TASKS_PER_LEAVE)->get();
        foreach ($purges as $purge) {
            EdgeTask::query()->firstOrCreate(['edge_id' => $edge->id, 'cache_purge_id' => $purge->id], [
                'id' => (string) Str::uuid(), 'type' => 'cache_purge', 'status' => 'pending', 'payload' => [
                    'purge_id' => (int) $purge->sequence, 'domain_id' => $purge->domain_id, 'domain' => $purge->domain?->getAttribute('name'), 'type' => $purge->type,
                    'cache_epoch' => (int) $purge->cache_epoch, 'cache_keys' => $purge->cache_keys,
                ],
            ]);
        }
        $done = $purges->count() < self::TASKS_PER_LEAVE;
        $edge->forceFill([
            'purge_log_applied_sequence' => $done ? null : (int) $purges->last()->sequence, 'purge_log_polled_at' => null,
        ])->save();
    }

    /**
     * Settles purges that every following host has applied and whose tasks are finished. It works on a bounded batch
     * with a fixed number of statements, because every heartbeat calls it.
     */
    public static function settle(int $limit = 2000): int
    {
        $purges = CachePurge::query()->where('delivered_by_log', true)->whereIn('status', ['pending', 'running'])
            ->where('sequence', '<=', self::appliedByAll())
            ->whereDoesntHave('tasks', fn (Builder $tasks) => $tasks->whereNotIn('status', ['succeeded', 'failed']))
            ->withExists(['tasks as has_failed_task' => fn (Builder $tasks) => $tasks->where('status', 'failed')])
            ->orderBy('sequence')->limit($limit)->get(['id', 'operation_id']);
        foreach (['succeeded' => false, 'failed' => true] as $status => $failed) {
            $settled = $purges->where('has_failed_task', $failed);
            if ($settled->isEmpty()) {
                continue;
            }
            CachePurge::query()->whereKey($settled->modelKeys())->update(['status' => $status, 'updated_at' => now()]);
            Operation::query()->whereKey($settled->pluck('operation_id')->filter()->all())->update([
                'status' => $status, 'error' => $failed ? 'One or more edges did not apply the purge.' : null, 'finished_at' => now(), 'updated_at' => now(),
            ]);
        }

        return $purges->count();
    }

    /** Recomputes one purge's status from its tasks and, when it is on the log, from how far the followers have applied. */
    public static function refreshStatus(CachePurge $purge): bool
    {
        $tasksDone = ! $purge->tasks()->whereNotIn('status', ['succeeded', 'failed'])->exists();
        $behind = $purge->delivered_by_log && self::appliedByAll() < $purge->sequence;
        $terminal = $tasksDone && ! $behind && ($purge->delivered_by_log || $purge->tasks()->exists());
        $status = $terminal ? ($purge->tasks()->where('status', 'failed')->exists() ? 'failed' : 'succeeded') : 'running';
        if ($purge->status !== $status) {
            $purge->update(['status' => $status]);
        }

        return $terminal;
    }

    /**
     * The sequence every follower has applied. A follower that stopped reporting still counts, as a host with a pending
     * task does: it leaves by reporting that it no longer follows, or by being disabled or removed.
     */
    private static function appliedByAll(): int
    {
        $lowest = Edge::query()->where('enabled', true)->whereNull('identity_revoked_at')->whereNotNull('purge_log_applied_sequence')
            ->min('purge_log_applied_sequence');

        return $lowest === null ? PHP_INT_MAX : (int) $lowest;
    }
}
