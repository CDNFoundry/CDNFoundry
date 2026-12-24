<?php

namespace App\Support\ThreatLists;

use App\Support\Investigate\Subject;
use App\Support\Lists\PublicFileDownload;
use App\Support\Lists\PublicFileException;
use App\Support\PlatformSettings;
use Carbon\CarbonImmutable;
use Illuminate\Database\Query\Builder;
use Illuminate\Support\Facades\DB;

/**
 * The downloaded public lists: which are on, their active version, and whether a value is on one. A new version is stored
 * next to the active one and takes its place in one update, so any failure leaves the last valid version in use. The
 * stored entries are derived data and are rebuilt by downloading again. Nothing here blocks or changes traffic.
 */
final class ThreatLists
{
    private const INSERT_CHUNK = 1000;

    /** Matches shown for one source. */
    private const MATCHES = 3;

    /** @return array<string, array<string, mixed>> */
    public static function sources(): array
    {
        return config('threat_lists.sources', []);
    }

    public static function enabled(string $source): bool
    {
        return app(PlatformSettings::class)->valueOrDefault('threat_lists', $source) === true;
    }

    /** True when a source is on and has not been read for its interval; a failed read is tried again after an hour. */
    public static function due(string $source): bool
    {
        if (! self::enabled($source)) {
            return false;
        }
        $state = DB::table('threat_list_sources')->where('source', $source)->first();
        if ($state?->checked_at === null) {
            return true;
        }
        $hours = $state->error_code === null ? self::sources()[$source]['interval_hours'] : 1;

        return CarbonImmutable::parse($state->checked_at, 'UTC')->lte(CarbonImmutable::now()->subHours($hours)->addMinutes(2));
    }

    /**
     * Downloads, validates and activates one source. On any failure the active version stays and the reason is recorded.
     * `$force` accepts a version whose size differs far from the active one.
     */
    public static function update(string $source, bool $force = false): bool
    {
        $definition = self::sources()[$source];
        DB::table('threat_list_sources')->insertOrIgnore(['source' => $source]);
        $state = DB::table('threat_list_sources')->where('source', $source)->first();
        $version = (int) $state->version + 1;
        $files = [];
        try {
            $hash = hash_init('sha256');
            $modified = null;
            foreach ($definition['files'] as $file) {
                $download = PublicFileDownload::fetch($file['url'], $definition['maximum_bytes']);
                $files[] = [...$download, 'format' => $file['format']];
                hash_update($hash, $download['sha256']);
                $modified = max($modified, $download['modified_at']);
            }
            $sha = hash_final($hash);
            $succeeded = ['succeeded_at' => now(), 'checked_at' => now(), 'error_code' => null, 'error' => null, 'source_updated_at' => $modified];
            if ($state->sha256 === $sha && (int) $state->entry_count > 0) {
                DB::table('threat_list_sources')->where('source', $source)->update($succeeded);

                return true;
            }
            // Rows of an earlier attempt that stopped half way.
            self::discard($source, fn ($query) => $query->where('version', $version));
            $count = self::store($source, $version, $files, $definition['maximum']);
            $previous = (int) $state->entry_count;
            if ($count < $definition['minimum']) {
                throw new PublicFileException('list_too_small', "The file has {$count} entries, fewer than a real list.");
            }
            if (! $force && $previous > 0 && ($count < $previous * (float) config('threat_lists.shrink_limit') || $count > $previous * (float) config('threat_lists.growth_limit'))) {
                throw new PublicFileException('list_size_changed', "The list went from {$previous} to {$count} entries.");
            }
            DB::table('threat_list_sources')->where('source', $source)->update([...$succeeded, 'version' => $version, 'sha256' => $sha, 'entry_count' => $count]);
            self::discard($source, fn ($query) => $query->where('version', '<', $version));

            return true;
        } catch (PublicFileException $exception) {
            self::discard($source, fn ($query) => $query->where('version', $version));
            DB::table('threat_list_sources')->where('source', $source)->update(['checked_at' => now(), 'error_code' => $exception->reason, 'error' => mb_substr($exception->getMessage(), 0, 250)]);

            return false;
        } finally {
            foreach ($files as $file) {
                @unlink($file['path']);
            }
        }
    }

    /**
     * What every enabled list says about a subject. A list without a version yet, or an old one, says so.
     *
     * @return list<array<string, mixed>>
     */
    public static function matches(Subject $subject): array
    {
        $staleAfter = (int) app(PlatformSettings::class)->valueOrDefault('threat_lists', 'stale_after_hours');
        $states = DB::table('threat_list_sources')->get()->keyBy('source');
        $results = [];
        foreach (self::sources() as $source => $definition) {
            if (! self::enabled($source)) {
                continue;
            }
            $query = self::query($subject, $definition['kind']);
            if ($query === null) {
                continue;
            }
            $state = $states->get($source);
            $available = $state !== null && (int) $state->entry_count > 0;
            $updated = $available ? CarbonImmutable::parse($state->succeeded_at, 'UTC') : null;
            $found = $available ? $query->where('source', $source)->where('version', $state->version)->limit(self::MATCHES)->pluck('value')->all() : [];
            $results[] = [
                'source' => $source, 'label' => $definition['label'], 'meaning' => $definition['meaning'], 'credit' => $definition['credit'],
                'available' => $available, 'listed' => $found !== [], 'entries' => $found,
                'updated_at' => $updated?->toIso8601String(), 'stale' => $updated !== null && $updated->lt(CarbonImmutable::now()->subHours($staleAfter)),
                'error_code' => $state->error_code ?? null,
            ];
        }

        return $results;
    }

    /** The entries of one version that match a subject, or null when a list of this kind says nothing about it. */
    private static function query(Subject $subject, string $kind): ?Builder
    {
        $query = DB::table('threat_list_entries');
        $address = $subject->isNetwork() ? $subject : ($subject->host !== null && filter_var($subject->host, FILTER_VALIDATE_IP) !== false ? Subject::parse($subject->host) : null);
        if ($kind === 'network') {
            if ($address === null) {
                return null;
            }
            [$first, $last] = array_map(self::number(...), $address->bounds());

            // Networks of one family sort together, so both ends of the overlap test stay inside it.
            return $query->where('range_first', '<=', $last)->where('range_first', '>=', $first[0])->where('range_last', '>=', $first);
        }
        if ($subject->type === 'domain' || $subject->type === 'url') {
            $keys = [];
            $labels = explode('.', (string) $subject->host);
            while (count($labels) >= 2) {
                $keys[] = self::key('domain', implode('.', $labels));
                array_shift($labels);
            }
            if ($subject->type === 'url') {
                $keys[] = self::key('link', ThreatListFile::linkKey((string) $subject->host, (string) $subject->path));
                if ($subject->query !== null) {
                    $keys[] = self::key('link', ThreatListFile::linkKey((string) $subject->host, (string) $subject->path, $subject->query));
                }
            }

            return $query->whereIn('lookup_key', $keys);
        }

        return null;
    }

    /** @param  list<array{path: string, format: string}>  $files */
    private static function store(string $source, int $version, array $files, int $maximum): int
    {
        $rows = [];
        $count = 0;
        $insert = function () use (&$rows, &$count): void {
            $count += DB::table('threat_list_entries')->insertOrIgnore($rows);
            $rows = [];
        };
        foreach ($files as $file) {
            foreach (ThreatListFile::entries($file['path'], $file['format']) as $entry) {
                $range = [null, null];
                if ($entry['type'] === 'network') {
                    $range = array_map(self::number(...), Subject::parse($entry['value'])->bounds());
                }
                $rows[] = ['source' => $source, 'version' => $version, 'lookup_key' => self::key($entry['type'], $entry['value']), 'value' => $entry['value'], 'range_first' => $range[0], 'range_last' => $range[1]];
                if (count($rows) >= self::INSERT_CHUNK) {
                    $insert();
                    if ($count > $maximum) {
                        throw new PublicFileException('list_too_large', 'The file has more entries than the source may have.');
                    }
                }
            }
        }
        if ($rows !== []) {
            $insert();
        }
        if ($count > $maximum) {
            throw new PublicFileException('list_too_large', 'The file has more entries than the source may have.');
        }

        return $count;
    }

    /** Deletes stored rows in bounded statements. */
    private static function discard(string $source, callable $versions): void
    {
        do {
            $ids = $versions(DB::table('threat_list_entries')->where('source', $source))->limit(5000)->pluck('id');
            $deleted = $ids->isEmpty() ? 0 : DB::table('threat_list_entries')->whereIn('id', $ids)->delete();
        } while ($deleted > 0);
    }

    private static function key(string $type, string $value): string
    {
        return hash('sha256', "{$type}:{$value}");
    }

    /** An address as text that sorts in numeric order: its family and 32 hexadecimal digits. */
    private static function number(string $address): string
    {
        $packed = (string) inet_pton($address);

        return (strlen($packed) === 4 ? '4' : '6').str_pad(bin2hex($packed), 32, '0', STR_PAD_LEFT);
    }
}
