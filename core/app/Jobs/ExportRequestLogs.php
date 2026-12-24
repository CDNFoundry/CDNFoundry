<?php

namespace App\Jobs;

use App\Exceptions\AnalyticsUnavailableException;
use App\Exceptions\ExportStorageFailedException;
use App\Exceptions\ExportStorageFullException;
use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\Operation;
use App\Models\User;
use App\Support\AnalyticsStore;
use App\Support\Cluster;
use App\Support\LogFilters;
use App\Support\PlatformSettings;
use App\Support\Protection\Freeze;
use Carbon\CarbonImmutable;
use Closure;
use Illuminate\Bus\Queueable;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Database\UniqueConstraintViolationException;
use Illuminate\Foundation\Bus\Dispatchable;
use Illuminate\Queue\InteractsWithQueue;
use Illuminate\Queue\SerializesModels;
use Illuminate\Support\Facades\Storage;
use Illuminate\Support\Sleep;
use Throwable;

/**
 * Writes the request events of one bounded window to a private file that the requester downloads. The window, the filters and
 * the domains are fixed when the export is requested, so what the file holds is what the requester was allowed to read then.
 * An export stops at MAX_ROWS or MAX_BYTES and says which, keeps its file for RETENTION_HOURS, and a requester has one
 * unfinished export at a time, held by a unique index. Client addresses stay masked, as on the page.
 *
 * Rows are read in one query along the table's key, highest domain id first and newest first within a domain, so the export
 * reads about the rows it writes once. A read that fails or is cut off goes on from the last row written. Every write is
 * checked and the file is synced before it is renamed: a short or failed write fails the export with export_storage_failed
 * instead of a short file with a full file's hash. All stored exports together stay under MAX_STORED_BYTES.
 */
class ExportRequestLogs implements ShouldQueue
{
    use Dispatchable, InteractsWithQueue, Queueable, SerializesModels;

    public const TYPE = 'logs.export';

    public const FORMATS = ['csv' => 'text/csv; charset=UTF-8', 'ndjson' => 'application/x-ndjson'];

    public const MAX_ROWS = 100000;

    public const MAX_BYTES = 67108864;

    public const RETENTION_HOURS = 24;

    /** The total size of every stored export, finished or being written. A new export needs room for MAX_BYTES more. */
    public const MAX_STORED_BYTES = 2147483648;

    /** A running export that has not finished a page for this long is closed, so its owner can start another. */
    public const STALL_MINUTES = 10;

    /** The export records progress after this many rows; one that stops moving is closed after STALL_MINUTES. */
    protected const PROGRESS_ROWS = 1000;

    private const BUSY = 'An export of yours is still running. Wait for it to finish.';

    /**
     * A failed read is tried again from the last row written after these pauses. Each outlasts the ten seconds for which the
     * store, after a failure, answers unavailable without asking ClickHouse, so every retry is a real query.
     */
    private const RETRY_SECONDS = [11, 11];

    public int $tries = 1;

    public int $timeout = 270;

    public function __construct(public string $operationId)
    {
        // Exports have their own lane with one worker, so they never delay bulk maintenance or each other's owners' changes.
        $this->onQueue('log_exports');
    }

    /**
     * Accepts an export. The domains are the ones the requester may read now: null for every domain.
     *
     * @param  list<int>|null  $domainIds
     * @param  array{from: CarbonImmutable, to: CarbonImmutable}  $window
     */
    public static function request(User $user, ?array $domainIds, ?int $singleDomainId, array $window, LogFilters $filters, string $format, bool $internal, ?string $ipAddress = null): Operation
    {
        // Copying logs out during an incident is evidence, so a freeze does not stop it.
        return Freeze::allow(fn (): Operation => self::accept($user, $domainIds, $singleDomainId, $window, $filters, $format, $internal, $ipAddress));
    }

    private static function accept(User $user, ?array $domainIds, ?int $singleDomainId, array $window, LogFilters $filters, string $format, bool $internal, ?string $ipAddress): Operation
    {
        abort_unless(isset(self::FORMATS[$format]), 422, 'The export format must be csv or ndjson.');
        self::closeStalled($user);
        abort_if(Operation::query()->where('type', self::TYPE)->whereIn('status', ['pending', 'running'])->where('input->user_id', $user->getKey())->exists(), 409, self::BUSY);
        if (! self::hasRoom()) {
            throw new ExportStorageFullException;
        }
        try {
            $operation = Operation::query()->create([
                'actor_id' => $user->getKey(), 'type' => self::TYPE, 'status' => 'pending', 'domain_id' => $singleDomainId,
                'input' => [
                    'user_id' => $user->getKey(), 'domain_ids' => $domainIds, 'format' => $format, 'internal' => $internal,
                    'from' => $window['from']->utc()->toIso8601String(), 'to' => $window['to']->utc()->toIso8601String(), 'filters' => $filters->toArray(),
                ],
            ]);
        } catch (UniqueConstraintViolationException) {
            abort(409, self::BUSY);
        }
        AuditLog::record($user, 'logs.export_requested', $operation, ['domain_id' => $singleDomainId, 'from' => $window['from']->toIso8601String(), 'to' => $window['to']->toIso8601String(), 'format' => $format], $ipAddress);
        self::dispatch($operation->id)->afterCommit();

        return $operation;
    }

    /** A worker killed while writing leaves its export running; after STALL_MINUTES without a page it is closed. */
    public static function closeStalled(User $user): void
    {
        Operation::query()->where('type', self::TYPE)->where('status', 'running')->where('input->user_id', $user->getKey())
            ->where('updated_at', '<', now()->subMinutes(self::STALL_MINUTES))->get()
            ->each(function (Operation $operation): void {
                $operation->update(['status' => 'failed', 'finished_at' => now(), 'error' => 'export_stalled: The export stopped making progress. Request a new one.']);
                Storage::disk('local')->delete(self::path($operation).'.part');
            });
    }

    /** Set by tests only, so their result does not depend on how full the machine they run on is. */
    public static ?Closure $freeBytes = null;

    /** Room for one more export of the largest size, both under the total for stored exports and on the disk itself. */
    public static function hasRoom(): bool
    {
        $disk = Storage::disk('local');
        $stored = 0;
        foreach ($disk->files('log-exports') as $file) {
            $stored += (int) $disk->size($file);
        }
        $free = self::$freeBytes === null ? @disk_free_space($disk->path('')) : (self::$freeBytes)();

        return $stored + self::MAX_BYTES <= self::MAX_STORED_BYTES && ($free === false || $free >= self::MAX_BYTES);
    }

    public static function path(Operation $operation): string
    {
        return "log-exports/{$operation->id}.{$operation->input['format']}";
    }

    public function handle(AnalyticsStore $store): void
    {
        $operation = Operation::query()->find($this->operationId);
        if ($operation === null || $operation->status !== 'pending') {
            return;
        }
        if (! app(PlatformSettings::class)->requestLogsEnabled()) {
            $operation->update(['status' => 'failed', 'finished_at' => now(), 'error' => 'request_logs_disabled: Request logs are turned off by the administrator.']);

            return;
        }
        // With several nodes the request may have been accepted on a host that does not keep the files, so the room is checked here again.
        if (Cluster::enabled() && ! self::hasRoom()) {
            $operation->update(['status' => 'failed', 'finished_at' => now(), 'error' => 'export_storage_full: Export storage is full. Try again later.']);

            return;
        }
        $operation->update(['status' => 'running', 'started_at' => now()]);
        $disk = Storage::disk('local');
        $final = self::path($operation);
        $partial = "{$final}.part";
        try {
            $disk->makeDirectory('log-exports');
            $result = $this->write($store, $operation, $disk->path($partial));
            if (! @$disk->move($partial, $final) || ! $disk->exists($final) || (int) $disk->size($final) !== $result['bytes']) {
                throw new ExportStorageFailedException('The finished export could not be moved into place.');
            }
            $operation->update(['status' => 'succeeded', 'finished_at' => now(), 'result' => [
                ...$result, 'available' => true, 'expires_at' => now()->addHours(self::RETENTION_HOURS)->toIso8601String(),
            ]]);
        } catch (Throwable $exception) {
            $disk->delete([$partial, $final]);
            $error = match (true) {
                $exception instanceof AnalyticsUnavailableException => 'analytics_unavailable: Analytics are temporarily unavailable.',
                $exception instanceof ExportStorageFailedException => 'export_storage_failed: The export could not be stored. Try again later.',
                default => 'export_failed: The export could not be written.',
            };
            $operation->update(['status' => 'failed', 'finished_at' => now(), 'error' => $error]);
            if (! $exception instanceof AnalyticsUnavailableException) {
                report($exception);
            }
        }
    }

    /** A job that dies outside the writer, or runs past its timeout, must not leave the export waiting and block the next one. */
    public function failed(Throwable $exception): void
    {
        Operation::query()->whereKey($this->operationId)->whereIn('status', ['pending', 'running'])
            ->update(['status' => 'failed', 'finished_at' => now(), 'error' => 'export_failed: The export could not be written.']);
        Storage::disk('local')->delete(self::path(Operation::query()->findOrFail($this->operationId)).'.part');
    }

    /**
     * @return array{format: string, rows: int, bytes: int, sha256: string, truncated: bool, stopped_by: ?string, covered_from: string, covered_to: string, domains_complete: int, domains_total: int}
     */
    private function write(AnalyticsStore $store, Operation $operation, string $file): array
    {
        $input = $operation->input;
        $format = $input['format'];
        $internal = (bool) $input['internal'];
        $filters = LogFilters::parse($input['filters'], 'requests', $internal);
        $range = ['from' => CarbonImmutable::parse($input['from'])->utc(), 'to' => CarbonImmutable::parse($input['to'])->utc(), 'raw' => true];
        // The domains the export covers: every domain, or the requester's domains then that still exist. An empty set reads nothing.
        $ids = $input['domain_ids'] === null
            ? Domain::query()->orderByDesc('id')->pluck('id')->all()
            : Domain::query()->whereKey($input['domain_ids'])->orderByDesc('id')->limit(AnalyticsStore::MAX_SCOPE_DOMAINS)->pluck('id')->all();
        $scope = $input['domain_ids'] === null ? null : array_map(fn (int $id): Domain => tap(new Domain, fn (Domain $domain) => $domain->id = $id), $ids);
        $scope = is_array($scope) && count($scope) === 1 ? $scope[0] : $scope;
        $handle = @fopen($file, 'wb') ?: throw new ExportStorageFailedException('The export file could not be opened.');
        $hash = hash_init('sha256');
        $bytes = $rows = 0;
        $stoppedBy = $after = $next = null;
        $emit = function (string $line) use ($handle, $hash, &$bytes): void {
            if (@fwrite($handle, $line) !== strlen($line)) {
                throw new ExportStorageFailedException('A write to the export file was short.');
            }
            hash_update($hash, $line);
            $bytes += strlen($line);
        };
        try {
            $header = false;
            $failures = 0;
            // Each read asks for one row more than the file may still take, to tell a full file from a finished one. A read that
            // ends early was cut off or found the last row; the next read from the last row written tells which.
            do {
                $received = 0;
                try {
                    foreach ($store->exportLogEvents($scope, $range, $filters, $after, $internal, static::MAX_ROWS - $rows + 1) as $row) {
                        if ($rows >= static::MAX_ROWS || $bytes >= static::MAX_BYTES) {
                            $stoppedBy = $rows >= static::MAX_ROWS ? 'rows' : 'bytes';
                            $next = $row;
                            break;
                        }
                        if ($format === 'csv' && ! $header) {
                            $emit(self::csvLine(array_keys($row)));
                            $header = true;
                        }
                        $emit($format === 'csv' ? self::csvLine(array_values($row)) : json_encode($row, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE)."\n");
                        $after = ['domain_id' => (int) $row['domain_id'], 'occurred_at' => (string) $row['occurred_at'], 'event_id' => (string) $row['event_id']];
                        $rows++;
                        $received++;
                        $failures = 0;
                        if ($rows % static::PROGRESS_ROWS === 0) {
                            $operation->touch();
                        }
                    }
                } catch (AnalyticsUnavailableException $exception) {
                    if ($failures >= count(self::RETRY_SECONDS)) {
                        throw $exception;
                    }
                    Sleep::for(self::RETRY_SECONDS[$failures++])->seconds();
                    $received = 1;
                }
                $operation->touch();
            } while ($stoppedBy === null && $received > 0);
            if (! @fflush($handle) || ! @fsync($handle)) {
                throw new ExportStorageFailedException('The export file could not be synced to disk.');
            }
        } finally {
            $closed = @fclose($handle);
        }
        clearstatcache(true, $file);
        if (! $closed || filesize($file) !== $bytes) {
            throw new ExportStorageFailedException('The export file is not the size that was written.');
        }
        // A stopped file holds every domain above the one it stopped in; that domain's newest rows are in it as well.
        $complete = $next === null ? count($ids) : count(array_filter($ids, fn (int $id): bool => $id > (int) $next['domain_id']));

        return [
            'format' => $format, 'rows' => $rows, 'bytes' => $bytes, 'sha256' => hash_final($hash), 'truncated' => $stoppedBy !== null, 'stopped_by' => $stoppedBy,
            // With one domain a stopped file holds the newest rows, from covered_from to the end of the window.
            'covered_from' => $stoppedBy !== null && $after !== null ? CarbonImmutable::parse($after['occurred_at'], 'UTC')->toIso8601String() : $range['from']->toIso8601String(),
            'covered_to' => $range['to']->toIso8601String(), 'domains_complete' => $complete, 'domains_total' => count($ids),
        ];
    }

    /**
     * One CSV line. A cell a spreadsheet would read as a formula starts with an apostrophe: paths and user agents come from
     * clients, so any of them can begin with `=`, `+`, `-` or `@`.
     *
     * @param  list<mixed>  $cells
     */
    private static function csvLine(array $cells): string
    {
        $cells = array_map(function (mixed $cell): string {
            $text = is_array($cell) ? json_encode($cell, JSON_UNESCAPED_SLASHES) : (string) $cell;

            return $text !== '' && ! is_numeric($text) && str_contains("=+-@\t\r", $text[0]) ? "'{$text}" : $text;
        }, $cells);
        $stream = fopen('php://memory', 'w+b');
        fputcsv($stream, $cells, ',', '"', '');
        rewind($stream);
        $line = stream_get_contents($stream);
        fclose($stream);

        return $line;
    }
}
