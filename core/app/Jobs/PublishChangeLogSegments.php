<?php

namespace App\Jobs;

use App\Actions\CutChangeLogSegment;
use App\Models\ChangeLogObject;
use App\Models\ChangeLogSegment;
use Illuminate\Contracts\Filesystem\Filesystem;
use Illuminate\Contracts\Queue\ShouldBeUniqueUntilProcessing;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Storage;
use Throwable;

/**
 * Cuts the pending change log into signed segments and, when the optional object store is on, writes each segment
 * and the objects it names to it. Coalesced: a dispatch while one is queued is dropped, and one dispatched while it runs queues
 * another, so no entry waits for the next scheduled run. Idempotent: objects are named by digest, a segment
 * is written under its sequence range, and the segment is marked published only after every write succeeded.
 * A failed write leaves the previous published state untouched and the same segment is written again.
 */
class PublishChangeLogSegments implements ShouldBeUniqueUntilProcessing, ShouldQueue
{
    use Queueable;

    public int $tries = 3;

    public int $uniqueFor = 120;

    public function __construct()
    {
        $this->onQueue('edge');
    }

    public function uniqueId(): string
    {
        return 'change-log-publisher';
    }

    /** @return list<int> seconds between attempts */
    public function backoff(): array
    {
        return [2, 10];
    }

    public function handle(): void
    {
        $disk = config('change_log.store_enabled') ? Storage::disk((string) config('change_log.disk')) : null;
        for ($run = 0; $run < (int) config('change_log.segments_per_run'); $run++) {
            $segment = ChangeLogSegment::query()->whereNull('published_at')->orderBy('first_sequence')->first()
                ?? CutChangeLogSegment::execute();
            if ($segment === null) {
                return;
            }
            try {
                // Without a store the segment already is in PostgreSQL, where delivery reads it, so there is nothing to upload.
                if ($disk !== null) {
                    try {
                        self::write($disk, $segment);
                    } catch (Throwable $exception) {
                        if (! self::createMissingBucket($disk, $exception)) {
                            throw $exception;
                        }
                        self::write($disk, $segment);
                    }
                }
            } catch (Throwable $exception) {
                $segment->update(['failed_attempts' => $segment->failed_attempts + 1, 'last_error' => mb_substr($exception->getMessage(), 0, 500)]);
                throw $exception;
            }
            $segment->update(['published_at' => now(), 'last_error' => null]);
        }
        // More than one run's worth is pending: continue promptly, in a new job.
        if (ChangeLogSegment::query()->max('last_sequence') < (int) DB::table('change_log')->max('sequence')) {
            self::dispatch();
        }
    }

    /** Objects first, then the segment that names them, then the head pointer. */
    public static function write(Filesystem $disk, ChangeLogSegment $segment): void
    {
        $document = json_decode($segment->document, true, 512, JSON_THROW_ON_ERROR);
        $digests = collect($document['entries'])->pluck('digest')->filter()->unique()->values();
        foreach ($digests->chunk(200) as $chunk) {
            foreach (ChangeLogObject::query()->whereIn('digest', $chunk->all())->get(['digest', 'body']) as $object) {
                $key = self::objectKey($object->digest);
                if (! $disk->exists($key)) {
                    $disk->put($key, $object->body);
                }
            }
        }
        $disk->put($segment->objectKey(), self::segmentFile($segment));
        $disk->put('head.json', json_encode([
            'last_sequence' => (int) $segment->last_sequence, 'digest' => $segment->digest, 'segment' => $segment->objectKey(),
        ], JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR));
    }

    /** A new object store has no bucket yet. Creating it is the one setup step the platform does itself. */
    private static function createMissingBucket(Filesystem $disk, Throwable $exception): bool
    {
        if (! str_contains($exception->getMessage().$exception->getPrevious()?->getMessage(), 'NoSuchBucket') || ! method_exists($disk, 'getClient')) {
            return false;
        }
        $disk->getClient()->createBucket(['Bucket' => (string) config('filesystems.disks.'.config('change_log.disk').'.bucket')]);

        return true;
    }

    public static function objectKey(string $digest): string
    {
        return 'objects/'.substr($digest, 0, 2).'/'.$digest;
    }

    public static function segmentFile(ChangeLogSegment $segment): string
    {
        return '{"digest":"'.$segment->digest.'","signature":"'.$segment->signature.'","document":'.$segment->document.'}';
    }

    public function failed(Throwable $exception): void
    {
        report($exception);
    }
}
