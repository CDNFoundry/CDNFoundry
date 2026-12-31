<?php

namespace App\Jobs;

use App\Actions\BuildChangeLogSnapshot;
use App\Models\ChangeLogObject;
use App\Models\ChangeLogSnapshot;
use App\Support\ArtifactSigner;
use Illuminate\Contracts\Filesystem\Filesystem;
use Illuminate\Contracts\Queue\ShouldBeUnique;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Facades\Storage;
use Throwable;

/**
 * Builds the snapshot of the newest published segment, writes it to the object store when that is on, publishes it,
 * and drops snapshots that are no longer kept. Coalesced and idempotent. A failure publishes nothing: readers keep
 * the snapshot and the segments they have.
 */
class WriteChangeLogSnapshot implements ShouldBeUnique, ShouldQueue
{
    use Queueable;

    public int $tries = 3;

    public int $timeout = 600;

    public int $uniqueFor = 900;

    public function __construct()
    {
        $this->onQueue('change_log_recompile');
    }

    public function uniqueId(): string
    {
        return 'change-log-snapshot';
    }

    /** @return list<int> seconds between attempts */
    public function backoff(): array
    {
        return [10, 60];
    }

    public function handle(): void
    {
        $disk = config('change_log.store_enabled') ? Storage::disk((string) config('change_log.disk')) : null;
        // One that was built and not written is written first, then the newest state.
        foreach (ChangeLogSnapshot::query()->whereNull('published_at')->orderBy('sequence')->get() as $pending) {
            self::publish($disk, $pending);
        }
        $snapshot = BuildChangeLogSnapshot::execute();
        // A rotated signing key: readers trust the new one, so the newest list is signed again.
        if ($snapshot !== null && ! ArtifactSigner::verifySnapshot($snapshot)) {
            $snapshot->update(['signature' => ArtifactSigner::signSnapshot($snapshot->digest, (int) $snapshot->sequence, $snapshot->segment_digest), 'published_at' => null]);
        }
        if ($snapshot !== null && $snapshot->published_at === null) {
            self::publish($disk, $snapshot);
        }
        self::dropOld($disk);
    }

    private static function publish(?Filesystem $disk, ChangeLogSnapshot $snapshot): void
    {
        if ($disk !== null) {
            foreach ($snapshot->partDigests() as $digest) {
                $body = ChangeLogObject::query()->whereKey($digest)->value('body');
                if ($body === null) {
                    // A part is gone, so this one can never be written. The next one is built from the log.
                    $snapshot->delete();

                    return;
                }
                if ($snapshot->write_objects) {
                    self::writeObjects($disk, $body);
                }
                $disk->put(PublishChangeLogSegments::objectKey($digest), $body);
            }
            $disk->put('snapshot.json', $snapshot->file());
        }
        $snapshot->update(['published_at' => now(), 'write_objects' => false]);
    }

    /** Every object a part names. A rebuilt store has no segment left to write the oldest of them. */
    private static function writeObjects(Filesystem $disk, string $part): void
    {
        $digests = array_values(array_unique(array_column(json_decode($part, true, 8, JSON_THROW_ON_ERROR)['entries'], 3)));
        foreach (array_chunk($digests, 200) as $chunk) {
            foreach (ChangeLogObject::query()->whereIn('digest', $chunk)->get(['digest', 'body']) as $object) {
                $disk->put(PublishChangeLogSegments::objectKey($object->digest), $object->body);
            }
        }
    }

    private static function dropOld(?Filesystem $disk): void
    {
        $keep = max(1, (int) config('change_log.snapshot.keep'));
        $kept = ChangeLogSnapshot::query()->whereNotNull('published_at')->orderByDesc('sequence')->limit($keep)->get();
        if ($kept->count() < $keep) {
            return;
        }
        $used = array_flip($kept->flatMap(fn (ChangeLogSnapshot $snapshot): array => $snapshot->partDigests())->all());
        foreach (ChangeLogSnapshot::query()->where('sequence', '<', $kept->last()->sequence)->get() as $old) {
            $unused = array_values(array_filter($old->partDigests(), fn (string $digest): bool => ! isset($used[$digest])));
            ChangeLogObject::query()->whereIn('digest', $unused)->where('kind', ChangeLogSnapshot::PART_KIND)->delete();
            $old->delete();
            if ($disk !== null) {
                // Best effort: a file left behind is a few bytes, and nothing names it.
                rescue(fn () => $disk->delete(array_map(PublishChangeLogSegments::objectKey(...), $unused)));
            }
        }
    }

    public function failed(Throwable $exception): void
    {
        report($exception);
    }
}
