<?php

namespace App\Jobs;

use App\Models\Operation;
use App\Support\Crawlers\CrawlerRanges;
use Illuminate\Contracts\Queue\ShouldBeUniqueUntilProcessing;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Carbon;
use Illuminate\Support\Facades\Log;
use Throwable;

class RefreshCrawlerRanges implements ShouldBeUniqueUntilProcessing, ShouldQueue
{
    use Queueable;

    private const OPERATION = 'crawlers.refresh';

    public int $tries = 1;

    public int $timeout = 180;

    public int $uniqueFor = 900;

    /** @param  list<string>  $accept  crawlers whose sudden size change a person has checked */
    public function __construct(public array $accept = [])
    {
        $this->onQueue('bulk_maintenance');
    }

    public function uniqueId(): string
    {
        return implode(',', $this->accept);
    }

    /**
     * Queues a refresh a person asked for and returns its receipt. Equal requests share one job, so they share one receipt too.
     *
     * @param  list<string>  $accept
     */
    public static function request(array $accept, int $actorId): Operation
    {
        $operation = self::waiting($accept)->first() ?? Operation::receipt(self::OPERATION, ['accept' => implode(',', $accept)], $actorId, 'pending');
        $operation->update(['finished_at' => null]);
        self::dispatch($accept)->afterCommit();

        return $operation;
    }

    public function handle(CrawlerRanges $ranges): void
    {
        $started = now();
        if (! $ranges->enabled()) {
            $this->finish($started, 'failed', 'Verified crawlers are turned off.');

            return;
        }
        $refused = array_filter($ranges->refresh($this->accept));
        if ($refused !== []) {
            Log::warning('crawler_lists_refused', $refused);
        }
        $this->finish($started, $refused === [] ? 'succeeded' : 'failed', $refused === [] ? null : 'Lists that were not accepted: '.implode(', ', array_keys($refused)).'.');
    }

    public function failed(?Throwable $exception): void
    {
        $this->finish(now(), 'failed', mb_substr($exception?->getMessage() ?? 'The download stopped.', 0, 4000));
    }

    /** Closes every receipt that waited for this job. One made after it started waits for the next job. */
    private function finish(Carbon $started, string $status, ?string $error): void
    {
        self::waiting($this->accept)->where('created_at', '<=', $started)->update(['status' => $status, 'error' => $error, 'finished_at' => now()]);
    }

    /**
     * @param  list<string>  $accept
     * @return Builder<Operation>
     */
    private static function waiting(array $accept): Builder
    {
        return Operation::query()->where('type', self::OPERATION)->where('status', 'pending')->where('input->accept', implode(',', $accept));
    }
}
