<?php

namespace App\Support;

use App\Models\CachePurge;
use App\Models\Edge;
use App\Models\EdgeTask;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\DB;
use Throwable;

/**
 * Purges delivered as one ordered, signed list that each edge reads. A purge is one row of `cache_purges` marked
 * `delivered_by_log`, ordered by its `sequence`; a host that follows the log needs no task for it. The host applies
 * the entries as markers in its runtime store, so a marker is never evicted before it expires.
 */
final class PurgeLog
{
    private const HEAD_KEY = 'purge_log:head';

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

    /** The newest sequence a reader can ask for. The cache is a hint; the database has the answer when it is empty. */
    public static function head(): int
    {
        try {
            $hint = Cache::get(self::HEAD_KEY);
        } catch (Throwable) {
            $hint = null;
        }

        return $hint !== null ? (int) $hint : self::databaseHead();
    }

    public static function databaseHead(): int
    {
        return (int) CachePurge::query()->where('delivered_by_log', true)->max('sequence');
    }

    /** Called after the purge's transaction commits, so a waiting reader looks only for what is already visible. */
    public static function announce(int $sequence): void
    {
        try {
            if ((int) Cache::get(self::HEAD_KEY, 0) < $sequence) {
                Cache::put(self::HEAD_KEY, $sequence, 3600);
            }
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
     * canonical JSON text, so the digest the reader checks covers exactly the bytes it parses.
     *
     * @return array{entries_json: string, after: int, first: int, last: int, count: int, digest: string, signature: string, head: int}|null
     */
    public static function batch(int $after, int $limit): ?array
    {
        $entries = [];
        $bytes = 0;
        $maximumBytes = (int) config('change_log.purge_log.response_bytes');
        $purges = CachePurge::query()->with('domain:id,name')->where('delivered_by_log', true)->where('sequence', '>', $after)
            ->orderBy('sequence')->limit($limit)->get(['id', 'domain_id', 'type', 'cache_epoch', 'cache_keys', 'sequence', 'created_at']);
        foreach ($purges as $purge) {
            $entry = [
                'sequence' => (int) $purge->sequence, 'domain' => (string) $purge->domain?->name, 'type' => $purge->type,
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
        if ($entries === []) {
            return null;
        }
        $json = ArtifactSigner::encode($entries);
        $first = $entries[0]['sequence'];
        $last = $entries[array_key_last($entries)]['sequence'];
        $digest = hash('sha256', $json);

        return [
            'entries_json' => $json, 'after' => $after, 'first' => $first, 'last' => $last, 'count' => count($entries), 'digest' => $digest,
            'signature' => ArtifactSigner::sign(self::message($after, $first, $last, count($entries), $digest)),
            'head' => max(self::head(), $last),
        ];
    }

    public static function message(int $after, int $first, int $last, int $count, string $digest): string
    {
        return "purge-log|{$after}|{$first}|{$last}|{$count}|{$digest}";
    }

    /**
     * Settles purges that edges have applied. A purge delivered on the log is done when its tasks (for hosts that do
     * not follow the log) are finished and every host that follows the log has applied it.
     */
    public static function settle(int $limit = 200): int
    {
        $applied = self::followers(Edge::query()->where('enabled', true)->whereNull('identity_revoked_at'))->min('purge_log_applied_sequence');
        if ($applied === null) {
            return 0;
        }
        $settled = 0;
        $purges = CachePurge::query()->where('delivered_by_log', true)->whereIn('status', ['pending', 'running'])
            ->where('sequence', '<=', (int) $applied)->orderBy('sequence')->limit($limit)->get();
        foreach ($purges as $purge) {
            $settled += self::refreshStatus($purge) ? 1 : 0;
        }

        return $settled;
    }

    /** Recomputes a purge's status from its tasks and, when it is on the log, from how far the followers have applied. */
    public static function refreshStatus(CachePurge $purge): bool
    {
        $tasks = $purge->tasks()->get();
        $tasksDone = $tasks->every(fn (EdgeTask $task): bool => in_array($task->status, ['succeeded', 'failed'], true));
        $behind = $purge->delivered_by_log
            && self::followers(Edge::query()->where('enabled', true)->whereNull('identity_revoked_at'))->where('purge_log_applied_sequence', '<', $purge->sequence)->exists();
        $terminal = $tasksDone && ! $behind && ($tasks->isNotEmpty() || $purge->delivered_by_log);
        $status = $terminal ? ($tasks->contains('status', 'failed') ? 'failed' : 'succeeded') : 'running';
        if ($purge->status !== $status) {
            $purge->update(['status' => $status]);
        }

        return $terminal;
    }
}
