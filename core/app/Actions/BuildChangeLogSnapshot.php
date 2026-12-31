<?php

namespace App\Actions;

use App\Models\ChangeLogObject;
use App\Models\ChangeLogSegment;
use App\Models\ChangeLogSnapshot;
use App\Support\ArtifactSigner;
use Illuminate\Support\Facades\DB;

/**
 * Lists every live object as it was at the end of the newest published segment, and signs that list once. The
 * entries up to a sequence never change, so reading them page by page while the log grows gives one consistent
 * state. The list is cut into parts, each stored as an object of the log, so hubs relay and cache them as they do
 * any object. Memory is bounded by one page and the list of part digests.
 */
final class BuildChangeLogSnapshot
{
    /** The snapshot of the newest published segment, built when it does not exist yet; null with nothing published. */
    public static function execute(): ?ChangeLogSnapshot
    {
        $segment = ChangeLogSegment::query()->whereNotNull('published_at')->orderByDesc('last_sequence')->first(['last_sequence', 'digest']);
        if ($segment === null) {
            return null;
        }
        $sequence = (int) $segment->last_sequence;
        $existing = ChangeLogSnapshot::query()->where('sequence', $sequence)->first();
        if ($existing !== null) {
            return $existing;
        }

        $size = max(1, (int) config('change_log.snapshot.part_entries'));
        $parts = [];
        $total = 0;
        $pending = [];
        $after = null;
        do {
            $heads = DB::table('change_log_heads')->when($after !== null, fn ($query) => $query->whereRowValues(['kind', 'key'], '>', $after))
                ->orderBy('kind')->orderBy('key')->limit($size)->get();
            foreach (self::stateAt($heads->all(), $sequence) as $entry) {
                $pending[] = $entry;
                if (count($pending) === $size) {
                    $parts[] = self::storePart($pending);
                    $total += count($pending);
                    $pending = [];
                }
            }
            $last = $heads->last();
            $after = $last === null ? null : [$last->kind, $last->key];
        } while ($heads->count() === $size);
        if ($pending !== []) {
            $parts[] = self::storePart($pending);
            $total += count($pending);
        }

        $document = ArtifactSigner::encode([
            'version' => 1, 'sequence' => $sequence, 'segment_digest' => $segment->digest, 'entries' => $total, 'parts' => $parts,
        ]);
        $digest = hash('sha256', $document);

        return ChangeLogSnapshot::query()->create([
            'sequence' => $sequence, 'segment_digest' => $segment->digest, 'entry_count' => $total, 'digest' => $digest,
            'document' => $document, 'signature' => ArtifactSigner::signSnapshot($digest, $sequence, $segment->digest),
            'created_at' => now(),
        ]);
    }

    /**
     * The live objects of one page of heads as they were at the sequence. A head that moved past it is looked up in
     * the entries; an object that did not exist then, or was removed, is left out.
     *
     * @param  list<object>  $heads
     * @return list<array{int, string, string, string}> sequence, kind, key and digest
     */
    private static function stateAt(array $heads, int $sequence): array
    {
        $moved = [];
        foreach ($heads as $head) {
            if ((int) $head->sequence > $sequence) {
                $moved[$head->kind][] = $head->key;
            }
        }
        $earlier = [];
        foreach ($moved as $kind => $keys) {
            $latest = DB::table('change_log')->selectRaw('max(sequence)')->where('kind', $kind)->whereIn('key', $keys)
                ->where('sequence', '<=', $sequence)->groupBy('key');
            foreach (DB::table('change_log')->whereIn('sequence', $latest)->get(['sequence', 'kind', 'key', 'digest']) as $entry) {
                $earlier[$entry->kind."\0".$entry->key] = $entry;
            }
        }
        $state = [];
        foreach ($heads as $head) {
            $entry = (int) $head->sequence > $sequence ? ($earlier[$head->kind."\0".$head->key] ?? null) : $head;
            if ($entry !== null && $entry->digest !== null) {
                $state[] = [(int) $entry->sequence, $entry->kind, $entry->key, $entry->digest];
            }
        }

        return $state;
    }

    /**
     * @param  list<array{int, string, string, string}>  $entries
     * @return array{digest: string, entries: int}
     */
    private static function storePart(array $entries): array
    {
        $body = ArtifactSigner::encode(['version' => 1, 'entries' => $entries]);
        $digest = hash('sha256', $body);
        ChangeLogObject::query()->insertOrIgnore([
            'digest' => $digest, 'kind' => ChangeLogSnapshot::PART_KIND, 'body' => $body, 'size_bytes' => strlen($body), 'created_at' => now(),
        ]);

        return ['digest' => $digest, 'entries' => count($entries)];
    }
}
