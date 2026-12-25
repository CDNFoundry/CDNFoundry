<?php

namespace App\Actions;

use App\Models\ChangeLogSegment;
use App\Models\ChangeLogSnapshot;
use App\Models\Edge;
use App\Models\Scopes\ServingEdgesScope;
use Illuminate\Support\Facades\DB;

/**
 * Removes what no reader of the change log needs any more. Nothing above the floor is touched: the floor is the
 * oldest kept snapshot, or the position of a connected host when that is older. Both are ends of segments.
 * Below the floor an entry goes only when it is not the latest of its object there and 3 newer revisions exist, so
 * every snapshot above the floor can still be built. Every statement is bounded.
 */
final class PruneChangeLogHistory
{
    /**
     * The sequence up to which history may be removed. 0 removes nothing: fewer than the kept number of snapshots
     * are published, or a connected host has read nothing yet.
     */
    public static function floor(): int
    {
        $keep = max(1, (int) config('change_log.snapshot.keep'));
        $snapshots = ChangeLogSnapshot::query()->whereNotNull('published_at')->orderByDesc('sequence')->limit($keep)->pluck('sequence');
        if ($snapshots->count() < $keep) {
            return 0;
        }
        $floor = (int) $snapshots->last();
        $connected = Edge::query()->withoutGlobalScope(ServingEdgesScope::class)
            ->where('last_heartbeat_at', '>=', now()->subDays((int) config('change_log.retention.connected_days')));
        // What a host has applied is never ahead of what it has verified; a host that reports neither does not follow.
        $position = (clone $connected)->selectRaw('min(coalesce(change_log_applied_sequence, change_log_verified_sequence)) as position')->value('position');
        if ($position !== null) {
            $floor = min($floor, (int) $position);
        }

        return $floor;
    }

    /**
     * Returns the file names of the removed segments, the number of removed entries, the digests of the removed
     * objects, and whether work is left.
     *
     * @return array{segments: list<string>, entries: int, objects: list<string>, more: bool}
     */
    public static function execute(): array
    {
        $result = ['segments' => [], 'entries' => 0, 'objects' => [], 'more' => false];
        $floor = self::floor();
        if ($floor === 0) {
            return $result;
        }
        $chunk = max(1, (int) config('change_log.retention.chunk'));
        $left = max(1, (int) config('change_log.retention.chunks_per_run'));

        // Segments first: a reader that needs one of them is refused by the chain and loads a snapshot. The newest
        // segment stays, since the next one is chained to it.
        $newest = (int) ChangeLogSegment::query()->max('last_sequence');
        do {
            $segments = ChangeLogSegment::query()->where('last_sequence', '<=', $floor)->where('last_sequence', '<', $newest)
                ->orderBy('last_sequence')->limit($chunk)->get(['id', 'first_sequence', 'last_sequence']);
            if ($segments->isEmpty()) {
                break;
            }
            ChangeLogSegment::query()->whereKey($segments->modelKeys())->delete();
            array_push($result['segments'], ...$segments->map->objectKey()->all());
        } while (--$left > 0);

        $after = 0;
        while ($left > 0) {
            $newer = fn ($query) => $query->from('change_log as newer')->whereColumn('newer.kind', 'entry.kind')->whereColumn('newer.key', 'entry.key')
                ->whereColumn('newer.sequence', '>', 'entry.sequence');
            $sequences = DB::table('change_log as entry')->where('entry.sequence', '>', $after)->where('entry.sequence', '<=', $floor)
                // Something newer at the floor, so this is not what a reader at the floor or later sees.
                ->whereExists(fn ($query) => $newer($query->selectRaw('1'))->where('newer.sequence', '<=', $floor))
                // And enough newer revisions, so the kept number stays.
                ->whereExists(fn ($query) => $newer($query->selectRaw('1'))->orderBy('newer.sequence')
                    ->offset(max(1, (int) config('change_log.retention.revisions')) - 1)->limit(1))
                ->orderBy('entry.sequence')->limit($chunk)->pluck('entry.sequence');
            if ($sequences->isEmpty()) {
                break;
            }
            $result['entries'] += DB::table('change_log')->whereIn('sequence', $sequences->all())->delete();
            $after = $sequences->last();
            $left--;
        }

        $last = '';
        $before = now()->subMinutes((int) config('change_log.retention.object_grace_minutes'));
        while ($left > 0) {
            $digests = AppendChangeLogEntries::withoutWriters(function () use ($last, $before, $chunk): array {
                $digests = DB::table('change_log_objects')->where('digest', '>', $last)->where('created_at', '<', $before)
                    ->where('kind', '!=', ChangeLogSnapshot::PART_KIND)
                    ->whereNotExists(fn ($query) => $query->selectRaw('1')->from('change_log')->whereColumn('change_log.digest', 'change_log_objects.digest'))
                    ->whereNotExists(fn ($query) => $query->selectRaw('1')->from('change_log_heads')->whereColumn('change_log_heads.digest', 'change_log_objects.digest'))
                    ->orderBy('digest')->limit($chunk)->pluck('digest')->all();
                DB::table('change_log_objects')->whereIn('digest', $digests)->delete();

                return $digests;
            });
            if ($digests === []) {
                break;
            }
            array_push($result['objects'], ...$digests);
            $last = end($digests);
            $left--;
        }
        $result['more'] = $left === 0;

        return $result;
    }
}
