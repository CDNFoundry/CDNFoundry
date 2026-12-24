<?php

namespace App\Support\Audit;

use App\Models\AuditLog;
use App\Models\User;
use App\Support\PlatformSettings;
use Carbon\CarbonImmutable;
use Closure;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Log;
use stdClass;

/**
 * Audit entries chained one to the next, so that a removed or changed entry is found.
 *
 * Writers never wait: an entry is inserted as before and chained afterwards by one sealer at a time, which takes a
 * database lock only if it is free. Each link is an HMAC keyed from the application key over the previous link and the
 * entry, so database access alone cannot rewrite it. Someone who holds both the database and the key can, and only a copy
 * of the chain kept outside the control host shows that. An entry not yet sealed, normally for less than a second, is not
 * yet protected.
 */
final class AuditChain
{
    private const GENESIS = '0000000000000000000000000000000000000000000000000000000000000000';

    /** The advisory lock every sealer, pruner and chain reset takes. */
    private const LOCK = [1128549959, 7411];

    private const BATCH = 500;

    /** Chain committed entries that have no link yet. Returns how many were chained; another sealer at work means none. */
    public static function seal(int $limit = self::BATCH): int
    {
        return self::locked(wait: false, work: function (stdClass $state) use ($limit): int {
            $rows = DB::table('audit_logs')->whereNull('chain_sequence')->orderBy('id')->limit($limit)->get();
            $sequence = (int) $state->head_sequence;
            $hash = (string) $state->head_hash;
            foreach ($rows as $row) {
                $row->chain_actor_id = $row->actor_id;
                $hash = self::link($hash, ++$sequence, $row);
                DB::table('audit_logs')->where('id', $row->id)->update(['chain_sequence' => $sequence, 'chain_actor_id' => $row->actor_id, 'chain_hash' => $hash]);
            }
            if ($rows->isNotEmpty()) {
                self::save($state, ['head_sequence' => $sequence, 'head_hash' => $hash]);
            }

            return $rows->count();
        }) ?? 0;
    }

    /** Seal everything waiting, in batches, for at most the given time. */
    public static function sealAll(int $seconds = 20): int
    {
        $deadline = microtime(true) + $seconds;
        $total = 0;
        do {
            $total += $count = self::seal();
        } while ($count === self::BATCH && microtime(true) < $deadline);

        return $total;
    }

    /**
     * Check the chain from where the last run stopped, up to $limit entries. A full pass over every entry starts again
     * from the oldest one. Returns the sequence that is broken, or null.
     */
    public static function verify(int $limit = 5000, bool $fromStart = false): ?int
    {
        return self::locked(wait: true, work: function (stdClass $state) use ($limit, $fromStart): ?int {
            if (! self::sameMac($state)) {
                return self::broken($state, (int) $state->head_sequence, 'The record of the chain head was changed.');
            }
            $anchor = (int) $state->anchor_sequence;
            $sequence = $fromStart ? $anchor : max($anchor, (int) $state->verified_sequence);
            $hash = $sequence === $anchor ? (string) $state->anchor_hash : (string) DB::table('audit_logs')->where('chain_sequence', $sequence)->value('chain_hash');
            $rows = DB::table('audit_logs')->where('chain_sequence', '>', $sequence)->orderBy('chain_sequence')->limit($limit)->get();
            foreach ($rows as $row) {
                if ((int) $row->chain_sequence !== ++$sequence) {
                    return self::broken($state, $sequence, 'An entry is missing.');
                }
                if (! self::actorMatches($row) || ! self::matches((string) $row->chain_hash, $hash, $sequence, $row)) {
                    return self::broken($state, $sequence, 'An entry was changed.');
                }
                $hash = (string) $row->chain_hash;
            }
            if ($rows->count() < $limit) {
                if ($sequence !== (int) $state->head_sequence || ! hash_equals((string) $state->head_hash, $hash)) {
                    return self::broken($state, $sequence + 1, 'The newest entries are missing.');
                }
                // A full pass found nothing: a break that was repaired is cleared.
                self::save($state, ['verified_sequence' => $anchor, 'verified_at' => now(), 'broken_sequence' => null, 'broken_reason' => null, 'broken_at' => null]);

                return null;
            }
            self::save($state, ['verified_sequence' => $sequence]);

            return $state->broken_sequence === null ? null : (int) $state->broken_sequence;
        });
    }

    /**
     * Delete the oldest entries past retention, keeping the last deleted link as the point the chain now starts from. Entries
     * are checked before they go, and nothing is pruned while the chain is broken, so pruning cannot hide a change.
     */
    public static function prune(\DateTimeInterface $before, int $batch): int
    {
        self::sealAll();

        return self::locked(wait: true, work: function (stdClass $state) use ($before, $batch): int {
            if ($state->broken_sequence !== null) {
                return 0;
            }
            $sequence = (int) $state->anchor_sequence;
            $hash = (string) $state->anchor_hash;
            $cutoff = CarbonImmutable::instance($before);
            foreach (DB::table('audit_logs')->where('chain_sequence', '>', $sequence)->orderBy('chain_sequence')->limit($batch)->get() as $row) {
                if (CarbonImmutable::parse($row->created_at, 'UTC') >= $cutoff) {
                    break;
                }
                if ((int) $row->chain_sequence !== $sequence + 1 || ! self::actorMatches($row) || ! self::matches((string) $row->chain_hash, $hash, $sequence + 1, $row)) {
                    self::broken($state, $sequence + 1, 'An entry due for deletion was changed or is missing.');

                    return 0;
                }
                $sequence++;
                $hash = (string) $row->chain_hash;
            }
            $count = $sequence - (int) $state->anchor_sequence;
            if ($count > 0) {
                if (DB::getDriverName() === 'pgsql') {
                    DB::statement("SET LOCAL cdnf.audit_retention = 'on'");
                }
                DB::table('audit_logs')->where('chain_sequence', '<=', $sequence)->delete();
                self::save($state, ['anchor_sequence' => $sequence, 'anchor_hash' => $hash, 'verified_sequence' => max($sequence, (int) $state->verified_sequence)]);
            }

            return $count;
        }) ?? 0;
    }

    /**
     * After a break was examined: chain what is there again from the broken place, and record that in the trail. The copy
     * kept outside still shows the original links.
     */
    public static function acceptBreak(string $reason): bool
    {
        $accepted = self::locked(wait: true, work: function (stdClass $state): ?int {
            if ($state->broken_sequence === null) {
                return null;
            }
            $broken = (int) $state->broken_sequence;
            $sequence = (int) $state->anchor_sequence;
            $hash = (string) $state->anchor_hash;
            foreach (DB::table('audit_logs')->whereNotNull('chain_sequence')->orderBy('chain_sequence')->lazy(self::BATCH) as $row) {
                $sequence++;
                if ($sequence >= $broken - 1) {
                    $row->chain_actor_id = $row->actor_id ?? $row->chain_actor_id;
                    $link = self::link($hash, $sequence, $row);
                    DB::table('audit_logs')->where('id', $row->id)->update(['chain_sequence' => $sequence, 'chain_actor_id' => $row->chain_actor_id, 'chain_hash' => $link]);
                    $hash = $link;
                } else {
                    $hash = (string) $row->chain_hash;
                }
            }
            self::save($state, ['head_sequence' => $sequence, 'head_hash' => $hash, 'verified_sequence' => (int) $state->anchor_sequence,
                'exported_sequence' => min((int) $state->exported_sequence, $sequence), 'broken_sequence' => null, 'broken_reason' => null, 'broken_at' => null]);

            return $broken;
        });
        if ($accepted === null) {
            return false;
        }
        AuditLog::record(null, 'audit.chain_reset', null, ['broken_sequence' => $accepted, 'reason' => mb_substr($reason, 0, 500)]);

        return true;
    }

    /**
     * Copy sealed entries to the application log, which the node's collector ships off the host. Addresses and details stay
     * in the database: the link covers them, so the copy still shows that they were changed.
     */
    public static function export(int $limit = 2000): int
    {
        if (app(PlatformSettings::class)->valueOrDefault('protection', 'export_audit_entries') !== true) {
            return 0;
        }

        return self::locked(wait: false, work: function (stdClass $state) use ($limit): int {
            $rows = DB::table('audit_logs')->where('chain_sequence', '>', (int) $state->exported_sequence)->orderBy('chain_sequence')->limit($limit)->get();
            foreach ($rows as $row) {
                Log::info(json_encode([
                    'sequence' => (int) $row->chain_sequence, 'id' => (int) $row->id, 'action' => $row->action, 'actor_id' => $row->chain_actor_id,
                    'subject_type' => $row->subject_type, 'subject_id' => $row->subject_id, 'created_at' => self::time($row->created_at), 'hash' => $row->chain_hash,
                ], JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR), ['event' => 'audit.entry']);
            }
            if ($rows->isNotEmpty()) {
                self::save($state, ['exported_sequence' => (int) $rows->last()->chain_sequence]);
            }

            return $rows->count();
        }) ?? 0;
    }

    /** @return array{head_sequence: int, head_hash: string, anchor_sequence: int, verified_sequence: int, unsealed: int, verified_at: ?string, broken_sequence: ?int, broken_reason: ?string} */
    public static function status(): array
    {
        $state = DB::table('audit_chain_state')->where('id', 1)->first() ?? self::emptyState();

        return [
            'head_sequence' => (int) $state->head_sequence, 'head_hash' => (string) $state->head_hash, 'anchor_sequence' => (int) $state->anchor_sequence,
            'verified_sequence' => (int) $state->verified_sequence, 'unsealed' => DB::table('audit_logs')->whereNull('chain_sequence')->count(),
            'verified_at' => $state->verified_at === null ? null : self::time($state->verified_at),
            'broken_sequence' => $state->broken_sequence === null ? null : (int) $state->broken_sequence, 'broken_reason' => $state->broken_reason,
        ];
    }

    public static function isBroken(): bool
    {
        return DB::table('audit_chain_state')->where('id', 1)->whereNotNull('broken_sequence')->exists();
    }

    /**
     * Run under the one chain lock and the state row. Returns null when another holder has it and $wait is false.
     *
     * @template T
     *
     * @param  Closure(stdClass): T  $work
     * @return T|null
     */
    private static function locked(bool $wait, Closure $work): mixed
    {
        return DB::transaction(function () use ($wait, $work): mixed {
            if (DB::getDriverName() === 'pgsql') {
                if ($wait) {
                    DB::select('SELECT pg_advisory_xact_lock(?, ?)', self::LOCK);
                } elseif (! DB::selectOne('SELECT pg_try_advisory_xact_lock(?, ?) AS locked', self::LOCK)->locked) {
                    return null;
                }
            }
            $state = DB::table('audit_chain_state')->where('id', 1)->first();
            if ($state === null) {
                $empty = self::emptyState();
                $empty->mac = self::mac(self::head($empty));
                DB::table('audit_chain_state')->insert((array) $empty);
                $state = $empty;
            }

            return $work($state);
        });
    }

    private static function emptyState(): stdClass
    {
        return (object) ['id' => 1, 'head_sequence' => 0, 'head_hash' => self::GENESIS, 'anchor_sequence' => 0, 'anchor_hash' => self::GENESIS,
            'mac' => '', 'exported_sequence' => 0, 'verified_sequence' => 0, 'verified_at' => null, 'broken_sequence' => null, 'broken_reason' => null, 'broken_at' => null];
    }

    /** @param  array<string, mixed>  $changes */
    private static function save(stdClass $state, array $changes): void
    {
        foreach ($changes as $name => $value) {
            $state->{$name} = $value;
        }
        // The head is re-signed only when it moves: a head that was altered must stay detectably wrong.
        if (array_intersect_key($changes, array_flip(['head_sequence', 'head_hash', 'anchor_sequence', 'anchor_hash'])) !== []) {
            $changes['mac'] = $state->mac = self::mac(self::head($state));
        }
        DB::table('audit_chain_state')->where('id', 1)->update($changes);
    }

    private static function head(stdClass $state): string
    {
        return "head\n{$state->head_sequence}\n{$state->head_hash}\n{$state->anchor_sequence}\n{$state->anchor_hash}";
    }

    private static function broken(stdClass $state, int $sequence, string $reason): int
    {
        if ($state->broken_sequence === null) {
            Log::error('The audit chain is broken.', ['event' => 'audit.chain_broken', 'error_code' => 'audit_chain_broken']);
        }
        DB::table('audit_chain_state')->where('id', 1)->update(['broken_sequence' => $sequence, 'broken_reason' => $reason, 'broken_at' => now(), 'verified_sequence' => $state->anchor_sequence]);

        return $sequence;
    }

    private static function sameMac(stdClass $state): bool
    {
        return collect(self::keys())->contains(fn (string $key): bool => hash_equals(self::mac(self::head($state), $key), (string) $state->mac));
    }

    /** Deleting a user clears actor_id; any other difference from the sealed actor is a change. */
    private static function actorMatches(stdClass $row): bool
    {
        if ($row->actor_id === null) {
            return $row->chain_actor_id === null || ! User::query()->whereKey($row->chain_actor_id)->exists();
        }

        return (int) $row->actor_id === (int) $row->chain_actor_id;
    }

    private static function link(string $previous, int $sequence, stdClass $row, ?string $key = null): string
    {
        $metadata = json_decode((string) $row->metadata, false, 64, JSON_THROW_ON_ERROR);

        return self::mac($previous."\n".json_encode([
            $sequence, (int) $row->id, $row->chain_actor_id === null ? null : (int) $row->chain_actor_id, (string) $row->action,
            $row->subject_type, $row->subject_id, self::sorted($metadata), $row->ip_address, self::time($row->created_at),
        ], JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_PRESERVE_ZERO_FRACTION | JSON_INVALID_UTF8_SUBSTITUTE | JSON_THROW_ON_ERROR), $key);
    }

    /** A link made with the current key or one it replaced. */
    private static function matches(string $stored, string $previous, int $sequence, stdClass $row): bool
    {
        return collect(self::keys())->contains(fn (string $key): bool => hash_equals(self::link($previous, $sequence, $row, $key), $stored));
    }

    /** JSONB does not keep object key order, so the link is made over sorted keys. */
    private static function sorted(mixed $value): mixed
    {
        if ($value instanceof stdClass) {
            $values = get_object_vars($value);
            ksort($values, SORT_STRING);

            return (object) array_map(self::sorted(...), $values);
        }

        return is_array($value) ? array_map(self::sorted(...), $value) : $value;
    }

    private static function time(string $value): string
    {
        return CarbonImmutable::parse($value, 'UTC')->utc()->format('Y-m-d\TH:i:s\Z');
    }

    /** @return list<string> */
    private static function keys(): array
    {
        return array_values(array_map(strval(...), array_filter([config('app.key'), ...(array) config('app.previous_keys', [])])));
    }

    private static function mac(string $data, ?string $key = null): string
    {
        return hash_hmac('sha256', $data, hash_hmac('sha256', 'cdnfoundry.audit-chain', $key ?? self::keys()[0]));
    }
}
