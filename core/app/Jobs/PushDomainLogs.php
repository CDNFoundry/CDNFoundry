<?php

namespace App\Jobs;

use App\Models\Domain;
use App\Models\LogPushDestination;
use App\Support\LogPush\LogDatasets;
use App\Support\LogPush\LogPushSender;
use App\Support\LogPush\LogRowReader;
use App\Support\LogPush\OtlpEncoder;
use App\Support\LogPush\OtlpFailure;
use App\Support\Notifications\EventPublisher;
use App\Support\PlatformSettings;
use Carbon\CarbonImmutable;
use Illuminate\Contracts\Queue\ShouldBeUnique;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Throwable;

/**
 * One bounded push for one destination: reads the domain's own rows after its cursor, sends them as plain NDJSON, and moves the
 * cursor only after the destination accepted the batch. A failure keeps the cursor and backs off. Idle destinations write nothing.
 *
 * Each run has a mark, its start less the ingest margin. The main pass reads rows after the cursor that ClickHouse held by the
 * mark. The late pass reads rows at or behind the cursor that arrived between the previous run's mark and this one, as far back
 * as the lookback; older ones, and any left when the run reaches its batch limit, are counted as missed. Every row therefore
 * falls in exactly one pass of one run.
 */
class PushDomainLogs implements ShouldBeUnique, ShouldQueue
{
    use Queueable;

    private const ZERO_ID = '00000000-0000-0000-0000-000000000000';

    /** The most rows in one OTLP request: a row grows several times in OTLP JSON, and a receiver refuses a request that is too large. */
    private const OTLP_BATCH_ROWS = 5000;

    /** A traced request becomes up to six spans. */
    private const TRACE_BATCH_ROWS = 2000;

    public int $tries = 1;

    public int $timeout = 120;

    public int $uniqueFor = 300;

    public function __construct(public string $destinationId)
    {
        $this->onQueue('log-push');
    }

    public function uniqueId(): string
    {
        return $this->destinationId;
    }

    public function handle(LogRowReader $store, LogPushSender $sender, PlatformSettings $settings): void
    {
        $destination = LogPushDestination::query()->with('domain')->find($this->destinationId);
        if ($destination === null || $destination->domain === null || ! self::mayPush($destination, $settings)) {
            return;
        }
        $now = CarbonImmutable::now('UTC');
        $mark = $now->subSeconds($settings->integer('log_push', 'ingest_margin_seconds'));
        $lookback = $settings->integer('log_push', 'late_lookback_minutes');
        $batchRows = $settings->integer('log_push', 'batch_rows');
        if ($destination->kind === 'otlp') {
            $batchRows = min($batchRows, $destination->sample_percent === null ? self::OTLP_BATCH_ROWS : self::TRACE_BATCH_ROWS);
        }
        $batches = $settings->integer('log_push', 'max_batches_per_run');
        $floor = $now->subDays($settings->integer('telemetry', 'raw_retention_days'));
        $cursors = $destination->cursors ?: [];
        $startedAt = $destination->created_at ?? $now;
        try {
            foreach ($destination->datasets as $dataset) {
                $cursor = $cursors[$dataset] ?? ['at' => $startedAt->format('Y-m-d H:i:s.v'), 'id' => self::ZERO_ID];
                if (CarbonImmutable::parse($cursor['at'], 'UTC')->lt($floor)) {
                    // The destination fell behind the retention window: skip ahead and record the gap.
                    $cursor = ['at' => $floor->format('Y-m-d H:i:s.v'), 'id' => self::ZERO_ID];
                    $cursors[$dataset] = $cursor;
                    $destination->forceFill(['cursors' => $cursors, 'last_gap_at' => $now])->save();
                }
                $refused = null;
                if (isset($cursor['mark'])) {
                    $refused = $this->pushLate($destination, $store, $sender, $dataset, $cursor, CarbonImmutable::parse($cursor['mark'], 'UTC'), $mark, $lookback, $batchRows, $batches, $now);
                }
                // The late window up to this mark is done, so the next run starts after it whatever the main pass does.
                $cursor['mark'] = $mark->format('Y-m-d H:i:s.v');
                $cursors[$dataset] = $cursor;
                $destination->forceFill(['cursors' => $cursors])->save();
                if ($refused !== null) {
                    throw $refused;
                }
                for ($batch = 0; $batch < $batches; $batch++) {
                    $rows = $store->after($dataset, $destination->domain_id, $cursor['at'], $cursor['id'], $mark, $batchRows);
                    if ($rows === []) {
                        break;
                    }
                    $result = $this->deliver($destination, $sender, $dataset, $rows);
                    $last = $rows[count($rows) - 1];
                    $cursor = ['at' => $last['occurred_at'], 'id' => $last['event_id'], 'mark' => $cursor['mark']];
                    $cursors[$dataset] = $cursor;
                    $destination->forceFill(['cursors' => $cursors]);
                    $this->count($destination, $result, count($rows), $now);
                    if ($result['refused'] !== null) {
                        $destination->save();
                        throw $result['refused'];
                    }
                    $destination->forceFill(['lag_seconds' => max(0, $now->diffInSeconds(CarbonImmutable::parse($last['occurred_at'], 'UTC'))), 'next_run_at' => null])->save();
                    if (count($rows) < $batchRows) {
                        break;
                    }
                }
            }
        } catch (Throwable $exception) {
            $this->recordFailure($destination, $exception, $settings, $now);
        }
    }

    /**
     * Sends the rows that arrived after the cursor had passed them, up to the batch limit, and counts the ones it cannot send.
     *
     * @param  array{at: string, id: string, mark?: string}  $cursor
     * @return OtlpFailure|null the answer that dropped a batch; the run records it after the late window is closed
     */
    private function pushLate(LogPushDestination $destination, LogRowReader $store, LogPushSender $sender, string $dataset, array $cursor, CarbonImmutable $previousMark, CarbonImmutable $mark, int $lookback, int $batchRows, int $batches, CarbonImmutable $now): ?OtlpFailure
    {
        if (! $previousMark->lt($mark)) {
            return null;
        }
        $window = ['cursor_at' => $cursor['at'], 'cursor_id' => $cursor['id'], 'from' => CarbonImmutable::parse($cursor['at'], 'UTC')->subMinutes($lookback),
            'previous_mark' => $previousMark, 'mark' => $mark];
        $position = [$window['from']->subMillisecond()->format('Y-m-d H:i:s.v'), self::ZERO_ID];
        $stoppedAt = null;
        $refused = null;
        for ($batch = 0; $batch < $batches; $batch++) {
            $rows = $store->late($dataset, $destination->domain_id, $window, $position[0], $position[1], $batchRows);
            if ($rows === []) {
                break;
            }
            $result = $this->deliver($destination, $sender, $dataset, $rows);
            $last = $rows[count($rows) - 1];
            $position = [$last['occurred_at'], $last['event_id']];
            $this->count($destination, $result, count($rows), $now);
            $destination->save();
            if (($refused = $result['refused']) !== null) {
                $stoppedAt = $position;
                break;
            }
            if (count($rows) < $batchRows) {
                break;
            }
            $stoppedAt = $batch === $batches - 1 ? $position : null;
        }
        $missed = $store->missedLate($dataset, $destination->domain_id, $window, $stoppedAt[0] ?? null, $stoppedAt[1] ?? null);
        if ($missed > 0) {
            $destination->forceFill(['missed_rows' => $destination->missed_rows + $missed, 'last_gap_at' => $now])->save();
        }

        return $refused;
    }

    /**
     * Sends one batch. A retryable failure is thrown, so the batch is sent again later. An OTLP answer that forbids a retry is
     * returned, so the cursor moves past the batch and its rows are counted as rejected.
     *
     * @param  list<array<string, mixed>>  $rows
     * @return array{bytes: int, rejected: int, message: ?string, refused: ?OtlpFailure}
     */
    private function deliver(LogPushDestination $destination, LogPushSender $sender, string $dataset, array $rows): array
    {
        if ($destination->kind !== 'otlp') {
            $bytes = $sender->send($destination, $dataset, $this->encode($rows, $dataset, $destination->truncate_client_ip), (string) $rows[0]['event_id']);

            return ['bytes' => $bytes, 'rejected' => 0, 'message' => null, 'refused' => null];
        }
        try {
            $domain = (string) Domain::nameFor($destination->domain_id);
            [$signal, $body] = $dataset === LogDatasets::TRACES
                ? ['traces', OtlpEncoder::traces($rows, $domain, $destination->truncate_client_ip)]
                : ['logs', OtlpEncoder::logs($rows, $dataset, $domain, $destination->truncate_client_ip)];

            return [...$sender->otlp($destination, $signal, $body), 'refused' => null];
        } catch (OtlpFailure $failure) {
            if ($failure->retryable) {
                throw $failure;
            }

            return ['bytes' => 0, 'rejected' => count($rows), 'message' => null, 'refused' => $failure];
        }
    }

    /**
     * Adds one batch to the destination's counters. A dropped batch is a gap, and it does not clear the failure count.
     *
     * @param  array{bytes: int, rejected: int, message: ?string, refused: ?OtlpFailure}  $result
     */
    private function count(LogPushDestination $destination, array $result, int $rows, CarbonImmutable $now): void
    {
        $rejected = min($result['rejected'], $rows);
        if ($rejected > 0) {
            $destination->forceFill(['rejected_rows' => $destination->rejected_rows + $rejected, 'last_gap_at' => $now]);
        }
        if ($result['refused'] !== null) {
            return;
        }
        $destination->forceFill([
            'last_delivery_at' => $now, 'rows_pushed' => $destination->rows_pushed + $rows - $rejected, 'bytes_pushed' => $destination->bytes_pushed + $result['bytes'],
            'consecutive_failures' => 0,
            'last_error' => $rejected > 0 ? mb_substr("The receiver rejected {$rejected} rows".($result['message'] ? ": {$result['message']}" : '.'), 0, 500) : null,
        ]);
    }

    /** Whether the administrator switches allow this kind of destination. */
    public static function allowed(string $kind, PlatformSettings $settings): bool
    {
        return $settings->get('log_push', 'domain_user_log_push') === true && ($kind !== 'otlp' || $settings->get('log_push', 'otlp_export') === true);
    }

    /** A destination pushes only while the administrator switches allow it and it is active. */
    public static function mayPush(LogPushDestination $destination, PlatformSettings $settings): bool
    {
        return $destination->status === 'active' && self::allowed($destination->kind, $settings)
            && ($destination->sample_percent === null || $settings->get('tracing', 'enabled') === true);
    }

    /** @param list<array<string, mixed>> $rows */
    private function encode(array $rows, string $dataset, bool $truncate): string
    {
        $lines = [];
        foreach ($rows as $row) {
            $out = ['dataset' => $dataset, 'event_id' => $row['event_id'], 'occurred_at' => $row['occurred_at']];
            foreach (LogDatasets::fields($dataset) as $field) {
                $value = $row[$field] ?? null;
                $out[$field] = $truncate && $field === 'client_ip' ? LogDatasets::truncateAddress((string) $value) : $value;
            }
            $lines[] = json_encode($out, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE);
        }

        return implode("\n", $lines)."\n";
    }

    private function recordFailure(LogPushDestination $destination, Throwable $exception, PlatformSettings $settings, CarbonImmutable $now): void
    {
        $failures = $destination->consecutive_failures + 1;
        $destination->forceFill([
            'consecutive_failures' => $failures, 'failures_total' => $destination->failures_total + 1, 'last_error' => mb_substr($exception->getMessage(), 0, 500),
            // Backoff doubles from one minute up to thirty, and the cursor stays where the last accepted batch left it. A receiver
            // that asks for a longer wait gets it, up to one hour.
            'next_run_at' => $now->addSeconds(max(min(1800, 60 * (2 ** min($failures - 1, 5))), $exception instanceof OtlpFailure ? min(3600, (int) $exception->retryAfter) : 0)),
        ])->save();
        if ($failures === $settings->integer('log_push', 'failure_notify_after')) {
            EventPublisher::publish('log_push.failing', $destination->domain, "Log push is failing for {$destination->domain->name}", "{$destination->name}: ".mb_substr($exception->getMessage(), 0, 200));
        }
    }
}
