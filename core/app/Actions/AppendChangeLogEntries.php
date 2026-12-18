<?php

namespace App\Actions;

use App\Models\ChangeLogObject;
use App\Support\ArtifactSigner;
use App\Support\PlatformSettings;
use Illuminate\Support\Facades\DB;
use RuntimeException;

/**
 * Appends one ordered entry for each object that changed. An object whose canonical body already is the
 * latest of its kind and key appends nothing. A null body is a tombstone, appended only for a live object.
 * Call it inside the transaction that marks the revision compiled.
 */
final class AppendChangeLogEntries
{
    /**
     * @param  list<array{kind: string, key: string, body: array<mixed>|null}>  $objects
     * @return int the number of entries appended
     */
    public static function execute(array $objects): int
    {
        if ($objects === []) {
            return 0;
        }

        return DB::transaction(function () use ($objects): int {
            if (DB::getDriverName() === 'pgsql') {
                // One writer at a time, so sequence order is commit order and a publisher never skips a pending entry.
                DB::select('select pg_advisory_xact_lock(?)', [self::LOCK]);
            }
            $heads = DB::table('change_log_heads')->where(function ($query) use ($objects): void {
                foreach ($objects as $object) {
                    $query->orWhere(fn ($pair) => $pair->where('kind', $object['kind'])->where('key', $object['key']));
                }
            })->get()->keyBy(fn ($head): string => $head->kind."\0".$head->key);

            $bodies = [];
            $entries = [];
            foreach ($objects as $object) {
                $head = $heads->get($object['kind']."\0".$object['key']);
                $digest = null;
                if ($object['body'] !== null) {
                    $canonical = ArtifactSigner::encode($object['body']);
                    // The same limit as a per-domain edge artifact, so the log never refuses a domain the edges would take.
                    if (strlen($canonical) > app(PlatformSettings::class)->integer('edge_runtime', 'max_domain_artifact_bytes')) {
                        throw new RuntimeException("The {$object['kind']} object {$object['key']} exceeds the change log object limit.");
                    }
                    $digest = hash('sha256', $canonical);
                    if ($head?->digest === $digest) {
                        continue;
                    }
                    $bodies[$digest] = ['digest' => $digest, 'kind' => $object['kind'], 'body' => $canonical, 'size_bytes' => strlen($canonical), 'created_at' => now()];
                } elseif ($head === null || $head->digest === null) {
                    continue;
                }
                $entries[] = ['kind' => $object['kind'], 'key' => $object['key'], 'digest' => $digest, 'previous_digest' => $head?->digest, 'tombstone' => $object['body'] === null];
            }
            if ($entries === []) {
                return 0;
            }
            ChangeLogObject::query()->insertOrIgnore(array_values($bodies));
            $newHeads = [];
            foreach ($entries as $entry) {
                $sequence = (int) DB::table('change_log')->insertGetId([...$entry, 'created_at' => now()], 'sequence');
                $newHeads[] = ['kind' => $entry['kind'], 'key' => $entry['key'], 'digest' => $entry['digest'], 'sequence' => $sequence];
            }
            DB::table('change_log_heads')->upsert($newHeads, ['kind', 'key'], ['digest', 'sequence']);

            return count($entries);
        });
    }

    private const LOCK = 7_210_021_001;
}
