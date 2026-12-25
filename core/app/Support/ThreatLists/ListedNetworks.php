<?php

namespace App\Support\ThreatLists;

use App\Exceptions\AnalyticsUnavailableException;
use App\Models\CrawlerRange;
use App\Models\Domain;
use App\Models\EdgePoolEndpoint;
use App\Support\AnalyticsStore;
use App\Support\Investigate\Subject;
use App\Support\IpListData;
use App\Support\PlatformSettings;
use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Validator;

/**
 * Lets a domain act on visitors from the networks of a public list. The edges get one signed document with the active version of
 * each list that is on. Networks that hold an address of the platform or of a known crawler are left out of it.
 */
final class ListedNetworks
{
    public const ACTIONS = ['log', 'challenge', 'block'];

    public const PREVIEW_DAYS = 7;

    /** The most ranges one list may hold in a cell, as the edge agent checks it. */
    private const MAXIMUM_RANGES = 10000;

    private const CACHE_SECONDS = 300;

    /** The lists whose networks may be acted on. Tor exits are not one: using Tor is not abuse. */
    public static function sources(): array
    {
        return array_filter(ThreatLists::sources(), fn (array $source): bool => ($source['actionable'] ?? false) === true);
    }

    /** True while an administrator lets domains act and at least one such list is on. */
    public static function enabled(): bool
    {
        return app(PlatformSettings::class)->valueOrDefault('threat_lists', 'edge_actions') === true && self::active() !== [];
    }

    /** @return array{action: string} */
    public static function validate(array $input): array
    {
        $data = Validator::make($input, ['action' => ['sometimes', 'string', 'in:'.implode(',', self::ACTIONS)]])->validate();

        return ['action' => $data['action'] ?? 'log'];
    }

    /**
     * The document an edge applies, empty while the feature is off. `expires_at` is when a list that could not be read again
     * stops matching. It moves in whole days, so an unchanged list changes the document at most once a day.
     *
     * @return array{schema_version: int, lists: list<array<string, mixed>>}
     */
    public static function document(): array
    {
        $lists = [];
        if (self::enabled()) {
            $states = DB::table('threat_list_sources')->whereIn('source', self::active())->get()->keyBy('source');
            $days = (int) ceil((int) app(PlatformSettings::class)->valueOrDefault('threat_lists', 'stale_after_hours') / 24);
            foreach (self::active() as $source) {
                $state = $states->get($source);
                if ($state === null || (int) $state->entry_count === 0 || $state->succeeded_at === null) {
                    continue;
                }
                $compiled = Cache::remember("listed-networks:{$source}:{$state->version}", self::CACHE_SECONDS, fn (): array => self::compile($source, (int) $state->version));
                if ($compiled['v4'] === [] && $compiled['v6'] === []) {
                    continue;
                }
                $lists[] = [
                    'name' => $source,
                    'expires_at' => CarbonImmutable::parse($state->succeeded_at, 'UTC')->startOfDay()->addDays($days + 1)->getTimestamp(),
                    ...$compiled,
                ];
            }
        }

        return ['schema_version' => 1, 'lists' => $lists];
    }

    /** Requests of the last days from a listed network that nothing else refused first, or null when that cannot be read. */
    public static function recentMatches(Domain $domain): ?int
    {
        try {
            $matches = app(AnalyticsStore::class)->withinWidgetBudget()->ruleMatches((int) $domain->getKey(), CarbonImmutable::now()->subDays(self::PREVIEW_DAYS));
        } catch (AnalyticsUnavailableException) {
            return null;
        }

        return array_sum(array_map(fn (string $source): int => $matches[$source]['enforce'] ?? 0, array_keys(self::sources())));
    }

    /** @return list<string> */
    private static function active(): array
    {
        return array_values(array_filter(array_keys(self::sources()), ThreatLists::enabled(...)));
    }

    /** @return array{v4: list<int>, v6: list<int>} */
    private static function compile(string $source, int $version): array
    {
        $rows = DB::table('threat_list_entries')->where('source', $source)->where('version', $version)->whereNotNull('range_first')
            ->orderBy('id')->limit(self::MAXIMUM_RANGES)->get(['value', 'range_first', 'range_last']);
        $protected = self::protectedRanges();
        $firsts = array_column($protected, 0);
        $furthest = [];
        foreach ($protected as [, $last]) {
            $furthest[] = max($last, $furthest === [] ? '' : $furthest[count($furthest) - 1]);
        }
        $entries = [];
        foreach ($rows as $row) {
            // The protected ranges that start at or before the network's end; one of them reaches into it when its end is far enough.
            $low = 0;
            $high = count($firsts);
            while ($low < $high) {
                $middle = intdiv($low + $high, 2);
                if ($firsts[$middle] <= $row->range_last) {
                    $low = $middle + 1;
                } else {
                    $high = $middle;
                }
            }
            if ($low === 0 || $furthest[$low - 1] < $row->range_first) {
                $entries[] = str_contains($row->value, '/') ? $row->value : $row->value.(str_contains($row->value, ':') ? '/128' : '/32');
            }
        }

        return IpListData::compile($entries);
    }

    /**
     * Addresses no list may act on: the edges, the platform addresses an administrator named, and the crawler lists held here.
     *
     * @return list<array{0: string, 1: string}> sorted by the first address
     */
    private static function protectedRanges(): array
    {
        $values = [
            ...EdgePoolEndpoint::query()->pluck('ipv4')->all(), ...EdgePoolEndpoint::query()->pluck('ipv6')->all(),
            ...(array) app(PlatformSettings::class)->get('origin_safety', 'blocked_origin_addresses'),
            ...CrawlerRange::query()->pluck('prefixes')->flatten()->all(),
        ];
        $ranges = [];
        foreach (array_unique(array_filter($values)) as $value) {
            $ranges[] = array_map(ThreatLists::number(...), Subject::parse($value)->bounds());
        }
        sort($ranges);

        return $ranges;
    }
}
