<?php

namespace App\Support;

use App\Models\ChangeLogEntry;
use App\Models\Edge;
use Illuminate\Support\Facades\DB;

/**
 * How far the change log that an edge serves is behind the published log, from the sequence the agent last reported.
 * It reads the report only. The count is bounded, so a host that is far behind costs no more than one that is near.
 */
final class EdgeLogPosition
{
    /** Entries counted before the answer is only "more than this". */
    public const COUNT_LIMIT = 1000;

    /**
     * The served sequence is null until the agent has sent one, and 0 while the host serves nothing from the log.
     * The count is null in both cases.
     *
     * @return array{served_sequence: ?int, published_sequence: ?int, entries_behind: ?int, more_behind: bool}
     */
    public static function of(Edge $edge): array
    {
        $served = $edge->change_log_served_sequence === null ? null : (int) $edge->change_log_served_sequence;
        $published = RegionalHubStatus::newestPublishedSequence();
        $behind = null;
        if ($served !== null && $served !== 0) {
            $behind = 0;
            if ($published !== null && $served < $published) {
                $entries = ChangeLogEntry::query()->select('sequence')->where('sequence', '>', $served)
                    ->where('sequence', '<=', $published)->limit(self::COUNT_LIMIT + 1);
                $behind = DB::query()->fromSub($entries, 'entries')->count();
            }
        }

        return [
            'served_sequence' => $served,
            'published_sequence' => $published,
            'entries_behind' => $behind === null ? null : min($behind, self::COUNT_LIMIT),
            'more_behind' => $behind !== null && $behind > self::COUNT_LIMIT,
        ];
    }

    public static function servedLabel(Edge $edge): string
    {
        return match ($served = self::of($edge)['served_sequence']) {
            null => 'Not reported',
            0 => 'Not serving from the log',
            default => number_format($served),
        };
    }

    public static function behindLabel(Edge $edge): string
    {
        $position = self::of($edge);

        return match (true) {
            $position['entries_behind'] === null => 'Not applicable',
            $position['more_behind'] => 'More than '.number_format(self::COUNT_LIMIT).' entries',
            $position['entries_behind'] === 0 => 'Up to date',
            $position['entries_behind'] === 1 => '1 entry',
            default => number_format($position['entries_behind']).' entries',
        };
    }
}
