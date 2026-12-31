<?php

namespace App\Support\Crawlers;

use App\Models\CrawlerRange;
use App\Models\SystemSetting;
use App\Support\IpListData;
use App\Support\PlatformSettings;
use Carbon\CarbonInterface;

/**
 * The verified crawler data set: refreshed from the operators' files and compiled into the one document every edge applies.
 */
final class CrawlerRanges
{
    public function __construct(private readonly CrawlerListDownload $download, private readonly PlatformSettings $settings) {}

    public function enabled(): bool
    {
        // Until the additive migration has run there is no setting, and the feature is off.
        return SystemSetting::query()->find('crawlers') !== null && $this->settings->get('crawlers', 'enabled') === true;
    }

    /** True when at least one offered crawler has a list the operator calls complete, so a false crawler can be named. */
    public static function falseCrawlerAvailable(): bool
    {
        return collect(config('crawlers.crawlers'))->contains(fn (array $crawler): bool => $crawler['complete'] === true);
    }

    /**
     * Reads every operator file once. A refused file keeps the list held. $accept names crawlers whose sudden size change a
     * person has checked.
     *
     * @param  list<string>  $accept
     * @return array<string, ?string> the refusal of each crawler, null when its list was read
     */
    public function refresh(array $accept = []): array
    {
        $results = [];
        foreach (config('crawlers.crawlers') as $name => $crawler) {
            $row = CrawlerRange::query()->find($name) ?? new CrawlerRange(['crawler' => $name]);
            $row->attempted_at = now();
            try {
                $prefixes = $this->download->fetch($crawler['url']);
                if (! in_array($name, $accept, true) && CrawlerListDownload::sizeChangedSuddenly($row->prefixes ?? [], $prefixes)) {
                    throw new CrawlerListRejected('size_change');
                }
                if ($row->prefixes !== $prefixes) {
                    $row->changed_at = now();
                }
                $row->fill(['prefixes' => $prefixes, 'prefix_count' => count($prefixes), 'fetched_at' => now(), 'failure' => null]);
                $results[$name] = null;
            } catch (CrawlerListRejected $rejected) {
                $row->failure = $rejected->reason;
                $results[$name] = $rejected->reason;
            }
            $row->save();
        }

        return $results;
    }

    /**
     * The document an edge applies, empty while the feature is off. `current_until` is when a list that could not be read again
     * stops naming false crawlers.
     *
     * @return array{schema_version: int, crawlers: list<array<string, mixed>>}
     */
    public function document(): array
    {
        $crawlers = [];
        if ($this->enabled()) {
            $days = (int) $this->settings->get('crawlers', 'stale_after_days');
            $rows = CrawlerRange::query()->get()->keyBy('crawler');
            foreach (config('crawlers.crawlers') as $name => $crawler) {
                $row = $rows->get($name);
                if ($row === null || $row->fetched_at === null || ($row->prefixes ?? []) === []) {
                    continue;
                }
                $crawlers[] = [
                    'name' => $name, 'group' => $crawler['group'], 'agent' => $crawler['agent'], 'complete' => $crawler['complete'] === true,
                    'current_until' => self::currentUntil($row->fetched_at, $days)->getTimestamp(),
                    ...IpListData::compile($row->prefixes),
                ];
            }
        }

        return ['schema_version' => 1, 'crawlers' => $crawlers];
    }

    /**
     * When a list stops being current, for the edge and the administrator alike: 00:00 UTC, the configured number of days after
     * the day it was read. Whole days, so an unchanged list changes the edge document at most once a day.
     */
    private static function currentUntil(CarbonInterface $fetchedAt, int $days): CarbonInterface
    {
        return $fetchedAt->copy()->utc()->startOfDay()->addDays($days);
    }

    /**
     * What the administrator sees for each offered crawler.
     *
     * @return list<array<string, mixed>>
     */
    public function status(): array
    {
        $rows = CrawlerRange::query()->get()->keyBy('crawler');
        $days = (int) $this->settings->get('crawlers', 'stale_after_days');

        return collect(config('crawlers.crawlers'))->map(function (array $crawler, string $name) use ($rows, $days): array {
            $row = $rows->get($name);

            return [
                'crawler' => $name, 'label' => $crawler['label'], 'operator' => $crawler['operator'], 'group' => $crawler['group'],
                'source' => $crawler['url'], 'complete' => $crawler['complete'] === true,
                'networks' => (int) ($row->prefix_count ?? 0), 'read_at' => $row?->fetched_at?->toIso8601String(),
                'changed_at' => $row?->changed_at?->toIso8601String(), 'failure' => $row?->failure,
                'current' => $row?->fetched_at !== null && now()->lessThan(self::currentUntil($row->fetched_at, $days)),
            ];
        })->values()->all();
    }
}
