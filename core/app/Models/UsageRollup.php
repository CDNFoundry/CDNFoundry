<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use App\Models\Concerns\StoredInUsageDatabase;
use Carbon\CarbonInterface;
use Illuminate\Database\Eloquent\Attributes\Fillable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/**
 * @property int $counted_requests
 * @property int $counted_bytes_in
 * @property int $counted_bytes_out
 * @property int $counted_cache_hits
 * @property int $counted_cache_bytes
 * @property int $counted_origin_requests
 * @property int $counted_mitigations
 * @property string|null $counter_state
 * @property array<string, mixed>|null $reconciliation
 */
#[Fillable(['domain_id', 'interval_start', 'interval_end', 'granularity', 'requests', 'bytes_in', 'bytes_out', 'cache_hits', 'dns_queries', 'status', 'source_finalized_at', 'domain_name', 'owner_user_ids', 'corrections', 'counted_requests', 'counted_bytes_in', 'counted_bytes_out', 'counted_cache_hits', 'counted_cache_bytes', 'counted_origin_requests', 'counted_mitigations', 'counter_state', 'reconciliation'])]
class UsageRollup extends Model
{
    use BindsIntegerRouteKeys;
    use StoredInUsageDatabase;

    /**
     * The one word a usage interval shows, and why. The word follows what the two measurements proved, never a color alone.
     *
     * @return array{label: string, tone: string, title: string|null}
     */
    public function stateBadge(): array
    {
        $reconciliation = is_array($this->reconciliation) ? ($this->reconciliation['state'] ?? null) : null;

        return match (true) {
            $this->status === 'corrected' => ['label' => 'Corrected', 'tone' => 'warning', 'title' => 'A late report changed this interval'],
            $reconciliation === 'disagreed' => ['label' => 'Differs', 'tone' => 'warning', 'title' => 'Cell counters and analytics differ by more than 1 percent'],
            $this->status === 'reconciled' => ['label' => 'Reconciled', 'tone' => 'success', 'title' => 'Cell counters and analytics agree'],
            $reconciliation === 'counted' => ['label' => 'Counted', 'tone' => 'info', 'title' => 'Analytics had nothing for this interval, so the values are the cell counters'],
            $reconciliation === 'partial' => ['label' => 'Not compared', 'tone' => 'neutral', 'title' => 'The cell counters do not cover this whole hour'],
            default => ['label' => 'Finalized', 'tone' => 'success', 'title' => null],
        };
    }

    private const MEASURES = ['requests' => 'Requests', 'bytes_in' => 'Bytes received', 'bytes_out' => 'Bytes sent', 'cache_hits' => 'Cache hits'];

    /**
     * Why the interval carries its state, for a state that needs a reason: which data each measurement had, and for a disagreement
     * every measure that differs with both values. Null when there is nothing to explain.
     *
     * @return array{title: string, reason: string, complete: array{analytics: bool, counters: bool}, differences: list<array{measure: string, analytics: int, counted: int, delta: int, percent: float}>}|null
     */
    public function stateReason(): ?array
    {
        $record = is_array($this->reconciliation) ? $this->reconciliation : [];
        $state = $record['state'] ?? null;
        $complete = ['analytics' => $state !== 'counted' && $this->source_finalized_at !== null, 'counters' => $this->counter_state === 'complete'];
        $explain = static fn (string $title, string $reason, array $differences = []): array => ['title' => $title, 'reason' => $reason, 'complete' => $complete, 'differences' => $differences];
        if ($this->status === 'corrected') {
            return $explain('Why corrected', 'Events arrived after this hour was first stored, so the totals were built again. The totals shown include them.');
        }

        return match ($state) {
            'disagreed' => $explain('What differs', self::likelyCause($differences = self::differences($record)), $differences),
            'counted' => $explain('Why counted', 'Analytics had no data for this hour, for example because ClickHouse was down. The values come from the cell counters, which cover the whole hour.'),
            'partial' => $explain('Why not compared', 'A cell or an edge did not report its counters for part of this hour. The analytics values are shown, and nothing says that they are wrong.'),
            default => null,
        };
    }

    /** @return list<array{measure: string, analytics: int, counted: int, delta: int, percent: float}> */
    private static function differences(array $record): array
    {
        $rows = [];
        foreach (self::MEASURES as $key => $label) {
            $values = $record['differences'][$key] ?? null;
            if (is_array($values)) {
                [$analytics, $counted] = [(int) $values['analytics'], (int) $values['counted']];
                $rows[] = ['measure' => $label, 'analytics' => $analytics, 'counted' => $counted, 'delta' => $analytics - $counted, 'percent' => round(100 * (float) $values['ratio'], 1)];
            }
        }

        return $rows;
    }

    /** The usual reasons for a difference in one direction. They are possibilities, not a finding. */
    private static function likelyCause(array $differences): string
    {
        $kept = 'The analytics values are kept and shown.';
        $signs = array_unique(array_map(static fn (array $row): int => $row['delta'] <=> 0, $differences));

        return match (true) {
            $differences === [] => 'The two measurements differ by more than 1 percent. The values of this older comparison were not stored. '.$kept,
            $signs === [1] => 'Analytics counted more than the cells. Events may have been delivered twice after a collector restart. '.$kept,
            $signs === [-1] => 'Analytics counted less than the cells. Events may have been lost or delayed on the way to ClickHouse. '.$kept,
            default => 'Analytics counted more of one measure and less of another. '.$kept,
        };
    }

    /**
     * What the cell counters proved for the hourly rows of a range: hours they covered completely or only in part, and how many
     * intervals agree with, differ from, or were supplied instead of the analytics values. Null when no counter reached the range.
     *
     * @param  list<int>|null  $domainIds
     * @return array{covered: int, partial: int, agreed: int, differ: int, counted: int}|null
     */
    public static function counterSummary(CarbonInterface $from, CarbonInterface $to, ?array $domainIds = null): ?array
    {
        $rows = static fn () => self::query()->where('granularity', 'hour')->where('interval_start', '>=', $from)->where('interval_start', '<', $to)
            ->when($domainIds !== null, fn ($query) => $query->whereIn('domain_id', $domainIds === [] ? [0] : $domainIds));
        $hours = $rows()->whereNotNull('counter_state')->selectRaw('counter_state, count(distinct interval_start) as total')->groupBy('counter_state')->pluck('total', 'counter_state');
        if ($hours->isEmpty()) {
            return null;
        }
        $state = static fn (string $name): int => $rows()->where('reconciliation->state', $name)->count();

        return ['covered' => (int) ($hours['complete'] ?? 0), 'partial' => (int) ($hours['partial'] ?? 0), 'agreed' => $state('agreed'), 'differ' => $state('disagreed'), 'counted' => $state('counted')];
    }

    /** The domain lives on the control database. A plain belongsTo would inherit this model's usage connection, so the query is built on the domain's own. */
    public function domain(): BelongsTo
    {
        return new BelongsTo(Domain::query(), $this, 'domain_id', 'id', 'domain');
    }

    protected function casts(): array
    {
        return ['interval_start' => 'immutable_datetime', 'interval_end' => 'immutable_datetime', 'source_finalized_at' => 'immutable_datetime', 'owner_user_ids' => 'array', 'corrections' => 'array', 'reconciliation' => 'array'];
    }
}
