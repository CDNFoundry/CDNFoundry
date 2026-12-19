<?php

namespace App\Actions;

use App\Models\ChangeLogEntry;
use App\Models\ChangeLogSegment;
use App\Support\ArtifactSigner;
use Illuminate\Support\Facades\DB;

/**
 * Cuts the next segment of the log: the pending entries after the last segment, in order, at most the
 * configured count. The segment is signed once, names the digest of the segment before it, and is stored
 * unpublished. The document holds no clock, so cutting the same entries again gives the same bytes.
 */
final class CutChangeLogSegment
{
    public static function execute(): ?ChangeLogSegment
    {
        return DB::transaction(function (): ?ChangeLogSegment {
            $previous = ChangeLogSegment::query()->orderByDesc('last_sequence')->first();
            if ($previous !== null && $previous->published_at === null) {
                // The last cut is not delivered yet: deliver it before cutting anything after it.
                return null;
            }
            $entries = ChangeLogEntry::query()->where('sequence', '>', $previous === null ? 0 : $previous->last_sequence)
                ->orderBy('sequence')->limit((int) config('change_log.segment_entries'))->get();
            if ($entries->isEmpty()) {
                return null;
            }
            $first = (int) $entries->first()->sequence;
            $last = (int) $entries->last()->sequence;
            $document = ArtifactSigner::encode([
                'version' => 1,
                'first_sequence' => $first,
                'last_sequence' => $last,
                'previous_digest' => $previous?->digest,
                'entries' => $entries->map(fn (ChangeLogEntry $entry): array => [
                    'sequence' => (int) $entry->sequence, 'kind' => $entry->kind, 'key' => $entry->key,
                    'digest' => $entry->digest, 'previous_digest' => $entry->previous_digest, 'tombstone' => (bool) $entry->tombstone,
                ])->all(),
            ]);
            $digest = hash('sha256', $document);

            return ChangeLogSegment::query()->create([
                'first_sequence' => $first, 'last_sequence' => $last, 'entry_count' => $entries->count(),
                'digest' => $digest, 'previous_digest' => $previous?->digest, 'document' => $document,
                'signature' => ArtifactSigner::signSegment($digest, $first, $last, $previous?->digest),
                'created_at' => now(),
            ]);
        });
    }
}
