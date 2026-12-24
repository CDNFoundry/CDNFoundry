<?php

namespace App\Jobs;

use App\Support\Crawlers\CrawlerRanges;
use Illuminate\Contracts\Queue\ShouldBeUniqueUntilProcessing;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Facades\Log;

class RefreshCrawlerRanges implements ShouldBeUniqueUntilProcessing, ShouldQueue
{
    use Queueable;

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

    public function handle(CrawlerRanges $ranges): void
    {
        if (! $ranges->enabled()) {
            return;
        }
        $refused = array_filter($ranges->refresh($this->accept));
        if ($refused !== []) {
            Log::warning('crawler_lists_refused', $refused);
        }
    }
}
