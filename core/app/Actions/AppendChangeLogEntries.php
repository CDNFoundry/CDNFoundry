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
 *
 * Entries, bodies and heads are written with multi-row statements, so a batch of thousands of objects costs a few
 * statements and holds the single writer lock for milliseconds rather than one round trip for each entry.
 */
final class AppendChangeLogEntries
{
    /** Rows in one multi-row statement. Bounds the statement size and the bound parameters of PostgreSQL. */
    private const ROWS_PER_STATEMENT = 1000;

    /** Domains appended under one hold of the writer lock by a batched recompile. */
    private const DOMAINS_PER_LOCK = 250;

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
            self::lock();

            return self::append(self::prepare($objects));
        });
    }

    /**
     * Appends the objects of several domains for a batched recompile, in batches of 250 domains that each hold the writer lock once. Each group holds the objects
     * compiled from one domain at one revision. A group is dropped, and appends nothing, when the domain's revision is
     * no longer the one it was compiled from (the domain's own reconcile owns it then, and its entries are newer), or
     * when one of its objects is over the object limit (that domain alone is refused, the rest are written). The revision
     * is read after the writer lock is taken, so a reconcile that committed first is always seen.
     *
     * @param  list<array{domain_id: int, revision: int, objects: list<array{kind: string, key: string, body: array<mixed>|null}>}>  $groups
     * @return array{appended: int, superseded: list<int>, rejected: array<int, string>, lock_milliseconds: int} domain ids and reasons, and the longest hold of the writer lock, commit included
     */
    public static function executeGuarded(array $groups): array
    {
        if ($groups === []) {
            return ['appended' => 0, 'superseded' => [], 'rejected' => [], 'lock_milliseconds' => 0];
        }

        // Encoding and hashing need no lock, so they run before it is taken: the single writer is held for the reads
        // and the inserts only.
        $memo = [];
        $prepared = [];
        $rejected = [];
        foreach ($groups as $group) {
            try {
                $prepared[$group['domain_id']] = self::prepare($group['objects'], $memo);
            } catch (RuntimeException $exception) {
                $rejected[$group['domain_id']] = $exception->getMessage();
            }
        }

        // Bodies are immutable and named by their digest, so they are stored before any lock is taken.
        foreach (array_chunk($groups, self::DOMAINS_PER_LOCK) as $batch) {
            $objects = [];
            foreach ($batch as $group) {
                if (isset($prepared[$group['domain_id']])) {
                    array_push($objects, ...$prepared[$group['domain_id']]);
                }
            }
            self::storeBodies(self::dedupe($objects));
        }

        // The writer lock is held for one small batch of domains at a time, so a customer's change waits for a short
        // append and never for the whole chunk. A chunk that stops between batches is safe: it is run again, and what
        // was appended appends nothing.
        $result = ['appended' => 0, 'superseded' => [], 'rejected' => $rejected, 'lock_milliseconds' => 0];
        foreach (array_chunk($groups, self::DOMAINS_PER_LOCK) as $batch) {
            $lockedAt = 0;
            $part = DB::transaction(function () use ($batch, $prepared, $rejected, &$lockedAt): array {
                self::lock();
                $lockedAt = hrtime(true);
                $current = DB::table('domains')->whereIn('id', array_column($batch, 'domain_id'))->pluck('revision', 'id')->all();
                $objects = [];
                $superseded = [];
                foreach ($batch as $group) {
                    if (isset($rejected[$group['domain_id']])) {
                        continue;
                    }
                    if (($current[$group['domain_id']] ?? null) !== $group['revision']) {
                        $superseded[] = $group['domain_id'];

                        continue;
                    }
                    array_push($objects, ...$prepared[$group['domain_id']]);
                }

                return ['appended' => self::append($objects, storeBodies: false), 'superseded' => $superseded];
            });
            $result['appended'] += $part['appended'];
            array_push($result['superseded'], ...$part['superseded']);
            $result['lock_milliseconds'] = max($result['lock_milliseconds'], intdiv(hrtime(true) - $lockedAt, 1_000_000));
        }

        return $result;
    }

    /**
     * Runs a callback while no entry can be appended, so that removing an unused object cannot cross an append that
     * starts using it again.
     *
     * @template T
     *
     * @param  \Closure(): T  $callback
     * @return T
     */
    public static function withoutWriters(\Closure $callback): mixed
    {
        return DB::transaction(function () use ($callback): mixed {
            self::lock();

            return $callback();
        });
    }

    private static function lock(): void
    {
        if (DB::getDriverName() === 'pgsql') {
            // One writer at a time, so sequence order is commit order and a publisher never skips a pending entry.
            DB::select('select pg_advisory_xact_lock(?)', [self::LOCK]);
        }
    }

    /**
     * Encodes each body once and refuses one over the limit.
     *
     * @param  list<array{kind: string, key: string, body: array<mixed>|null}>  $objects
     * @param  array<string, array{digest: string, canonical: string}>  $memo  encodings already made in this batch, by content
     * @return list<array{kind: string, key: string, digest: ?string, canonical: ?string}>
     */
    private static function prepare(array $objects, array &$memo = []): array
    {
        $limit = app(PlatformSettings::class)->integer('edge_runtime', 'max_domain_artifact_bytes');
        $prepared = [];
        foreach ($objects as $object) {
            if ($object['body'] === null) {
                $prepared[] = ['kind' => $object['kind'], 'key' => $object['key'], 'digest' => null, 'canonical' => null];

                continue;
            }
            $content = md5(json_encode($object['body'], JSON_THROW_ON_ERROR));
            if (isset($memo[$content])) {
                // The shared objects of a thousand domains are the same body a thousand times.
                $prepared[] = ['kind' => $object['kind'], 'key' => $object['key'], ...$memo[$content]];

                continue;
            }
            $canonical = ArtifactSigner::encode($object['body']);
            // The same limit as a per-domain edge artifact, so the log never refuses a domain the edges would take.
            if (strlen($canonical) > $limit) {
                throw new RuntimeException("The {$object['kind']} object {$object['key']} exceeds the change log object limit.");
            }
            $memo[$content] = ['digest' => hash('sha256', $canonical), 'canonical' => $canonical];
            $prepared[] = ['kind' => $object['kind'], 'key' => $object['key'], ...$memo[$content]];
        }

        return $prepared;
    }

    /**
     * One object appears once in a batch, at the position it first had, with the body it last had. The shared objects
     * of a thousand domains collapse to one each.
     *
     * @param  list<array{kind: string, key: string, digest: ?string, canonical: ?string}>  $objects
     * @return list<array{kind: string, key: string, digest: ?string, canonical: ?string}>
     */
    private static function dedupe(array $objects): array
    {
        $unique = [];
        foreach ($objects as $object) {
            $unique[$object['kind']."\0".$object['key']] = $object;
        }

        return array_values($unique);
    }

    /**
     * The latest entry of each object, by kind and key.
     *
     * @param  list<array{kind: string, key: string, digest: ?string, canonical: ?string}>  $objects
     * @return array<string, object>
     */
    private static function heads(array $objects): array
    {
        $heads = [];
        $byKind = [];
        foreach ($objects as $object) {
            $byKind[$object['kind']][] = $object['key'];
        }
        foreach ($byKind as $kind => $keys) {
            foreach (array_chunk($keys, self::ROWS_PER_STATEMENT) as $chunk) {
                foreach (DB::table('change_log_heads')->where('kind', $kind)->whereIn('key', $chunk)->get() as $head) {
                    $heads[$head->kind."\0".$head->key] = $head;
                }
            }
        }

        return $heads;
    }

    /**
     * Stores the bodies of the objects that differ from their latest entry. A body is named by its digest and never
     * changes, so this needs no lock: the writer lock is then held for the entries only. A body stored for an object
     * that turns out unchanged, or that another writer changed meanwhile, is harmless.
     *
     * @param  list<array{kind: string, key: string, digest: ?string, canonical: ?string}>  $objects
     */
    private static function storeBodies(array $objects): void
    {
        $heads = self::heads($objects);
        $bodies = [];
        $now = now();
        foreach ($objects as $object) {
            if ($object['digest'] !== null && ($heads[$object['kind']."\0".$object['key']]->digest ?? null) !== $object['digest']) {
                $bodies[$object['digest']] = ['digest' => $object['digest'], 'kind' => $object['kind'], 'body' => $object['canonical'], 'size_bytes' => strlen($object['canonical']), 'created_at' => $now];
            }
        }
        foreach (array_chunk(array_values($bodies), self::ROWS_PER_STATEMENT) as $chunk) {
            ChangeLogObject::query()->insertOrIgnore($chunk);
        }
    }

    /**
     * Appends an entry for each object that differs from its latest entry. Call it holding the writer lock. The bodies
     * must be stored already, or `$storeBodies` stores them here.
     *
     * @param  list<array{kind: string, key: string, digest: ?string, canonical: ?string}>  $objects
     */
    private static function append(array $objects, bool $storeBodies = true): int
    {
        $objects = self::dedupe($objects);
        $heads = self::heads($objects);

        $now = now();
        $bodies = [];
        $entries = [];
        foreach ($objects as $object) {
            $head = $heads[$object['kind']."\0".$object['key']] ?? null;
            if ($object['digest'] !== null) {
                if ($head?->digest === $object['digest']) {
                    continue;
                }
                $bodies[$object['digest']] = ['digest' => $object['digest'], 'kind' => $object['kind'], 'body' => $object['canonical'], 'size_bytes' => strlen($object['canonical']), 'created_at' => $now];
            } elseif ($head === null || $head->digest === null) {
                continue;
            }
            $entries[] = ['kind' => $object['kind'], 'key' => $object['key'], 'digest' => $object['digest'], 'previous_digest' => $head?->digest, 'tombstone' => $object['digest'] === null];
        }
        if ($entries === []) {
            return 0;
        }
        if (! $storeBodies) {
            // Stored before the lock was taken, so retention may have removed one that nothing used yet.
            foreach (array_chunk(array_keys($bodies), self::ROWS_PER_STATEMENT) as $chunk) {
                foreach (ChangeLogObject::query()->whereIn('digest', $chunk)->pluck('digest') as $stored) {
                    unset($bodies[$stored]);
                }
            }
            $storeBodies = $bodies !== [];
        }
        if ($storeBodies) {
            foreach (array_chunk(array_values($bodies), self::ROWS_PER_STATEMENT) as $chunk) {
                ChangeLogObject::query()->insertOrIgnore($chunk);
            }
        }
        $sequences = self::sequences(count($entries));
        $newHeads = [];
        foreach ($entries as $index => $entry) {
            $entries[$index] = ['sequence' => $sequences[$index], ...$entry, 'created_at' => $now];
            $newHeads[] = ['kind' => $entry['kind'], 'key' => $entry['key'], 'digest' => $entry['digest'], 'sequence' => $sequences[$index]];
        }
        foreach (array_chunk($entries, self::ROWS_PER_STATEMENT) as $chunk) {
            DB::table('change_log')->insert($chunk);
        }
        foreach (array_chunk($newHeads, self::ROWS_PER_STATEMENT) as $chunk) {
            DB::table('change_log_heads')->upsert($chunk, ['kind', 'key'], ['digest', 'sequence']);
        }

        return count($entries);
    }

    /**
     * The next sequence numbers in ascending order. The writer lock is held, so nothing else takes one between this
     * and the insert; a rolled back transaction leaves a gap, as it always did.
     *
     * @return list<int>
     */
    private static function sequences(int $count): array
    {
        if (DB::getDriverName() === 'pgsql') {
            $numbers = array_map(fn (object $row): int => (int) $row->sequence, DB::select('select nextval(\'change_log_sequence\') as sequence from generate_series(1, ?)', [$count]));
            sort($numbers);

            return $numbers;
        }
        $last = (int) DB::table('change_log')->max('sequence');

        return range($last + 1, $last + $count);
    }

    private const LOCK = 7_210_021_001;
}
