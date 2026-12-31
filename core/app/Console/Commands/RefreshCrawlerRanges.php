<?php

namespace App\Console\Commands;

use App\Jobs\RefreshCrawlerRanges as RefreshJob;
use App\Support\Crawlers\CrawlerRanges;
use Illuminate\Console\Command;

class RefreshCrawlerRanges extends Command
{
    protected $signature = 'cdnf:crawlers:refresh {--accept-size-change=* : A crawler whose much smaller or larger list you have checked}';

    protected $description = 'Queue the download of the verified crawler address lists';

    public function handle(CrawlerRanges $ranges): int
    {
        $accept = array_values(array_map('strval', (array) $this->option('accept-size-change')));
        $unknown = array_diff($accept, array_keys(config('crawlers.crawlers')));
        if ($unknown !== []) {
            $this->error('Unknown crawler: '.implode(', ', $unknown));

            return self::INVALID;
        }
        if (! $ranges->enabled()) {
            $this->info('Verified crawlers are off; nothing was downloaded.');

            return self::SUCCESS;
        }
        RefreshJob::dispatch($accept);
        $this->info('The download is queued.');

        return self::SUCCESS;
    }
}
