<?php

namespace App\Filament\Shared\Widgets;

use App\Models\Domain;
use App\Support\AnalyticsStore;
use App\Support\GeoVocabulary;
use App\Support\RawRequestRows;
use Filament\Widgets\Widget;
use Throwable;

/**
 * Response time by measure, with one breakdown at a time. Both panels use this card; each subclass decides which
 * domains, edge, and ranges the signed-in user may read and which breakdowns are offered.
 */
abstract class ResponseTimeWidget extends Widget
{
    /** The measures a reader can pick, in the groups the selector and the table show them. */
    public const MEASURE_GROUPS = [
        'Overview' => ['total', 'ttfb'],
        'CDN' => ['processing', 'waf'],
        'Origin' => ['connect', 'origin_ttfb', 'origin'],
        'Delivery' => ['transfer'],
    ];

    /** What each measure is, in at most two sentences with an example, shown as its tooltip. */
    public const MEASURE_HELP = [
        'total' => 'From the first byte of the request to the last byte of the response. A total time of 300 ms means the visitor waited 300 ms in all.',
        'ttfb' => 'From the first byte of the request to the response headers leaving the cell. It is server-side TTFB, so it leaves out the visitor\'s network.',
        'processing' => 'Time spent in the CDN before the first byte was sent, not counting the wait for the origin. A cache HIT of 4 ms spent all 4 ms here.',
        'waf' => 'Time the web application firewall took to inspect the request. Only requests the WAF inspected are measured.',
        'connect' => 'Time to open a new connection to the origin, including the TLS handshake. Reused connections are not measured.',
        'origin_ttfb' => 'From the cell contacting the origin to the origin\'s response headers. A value of 80 ms means the origin took 80 ms to start answering.',
        'origin' => 'From the cell contacting the origin to the last byte of its response. It adds the body transfer to the origin\'s first byte time.',
        'transfer' => 'Total time minus the time to the first byte. It is the body on its way to the visitor, so slow networks and large files dominate it.',
    ];

    public const PERCENTILE_HELP = [
        'p50' => 'P50: half of the requests finished faster than this. A P50 of 40 ms means 50 of every 100 requests took 40 ms or less.',
        'p95' => 'P95: 95 of every 100 requests finished faster than this. A P95 of 120 ms means 1 request in 20 took longer than 120 ms.',
        'p99' => 'P99: 99 of every 100 requests finished faster than this. A P99 of 900 ms means 1 request in 100 took longer than 900 ms.',
        'requests' => 'The requests the percentiles were measured on. A request without this timing is not counted, and is never read as 0 ms.',
    ];

    /** @return array<string, string> measure key => label, in selector order */
    public static function measures(): array
    {
        $labels = [];
        foreach (self::MEASURE_GROUPS as $keys) {
            foreach ($keys as $key) {
                $labels[$key] = AnalyticsStore::RESPONSE_TIME_MEASURES[$key]['label'];
            }
        }

        return $labels;
    }

    private const PAGE = 10;

    protected string $view = 'filament.shared.widgets.response-time';

    protected int|string|array $columnSpan = 'full';

    public string $tab = 'hostname';

    public string $measure = 'total';

    /** Empty for every request, or HIT or MISS. */
    public string $cache = '';

    public int $limit = self::PAGE;

    /** @return array<string, string> */
    protected function dimensions(): array
    {
        return ['hostname' => 'Hostnames', 'path' => 'Paths', 'country' => 'Countries'];
    }

    /**
     * What this card may read, or null when there is nothing in scope. `raw` is the window for paths, null when request
     * details no longer exist for the range.
     *
     * @return array{domain: Domain|array<int, Domain>|null, edge: ?string, range: array<string, mixed>, raw: ?array<string, mixed>, filtered: ?string}|null
     */
    abstract protected function responseTimeScope(): ?array;

    /** @param list<array<string, mixed>> $rows */
    protected function rowLabels(string $dimension, array $rows): array
    {
        return array_map(fn (array $row): string => match ($dimension) {
            'country' => GeoVocabulary::countryName($row['country'] ?? null),
            'path' => (string) $row['path'],
            default => (string) ($row[$dimension] ?: 'Unknown'),
        }, $rows);
    }

    public function selectTab(string $tab): void
    {
        abort_unless(array_key_exists($tab, $this->dimensions()), 404);
        $this->tab = $tab;
        $this->limit = self::PAGE;
    }

    public function updatedMeasure(): void
    {
        $this->limit = self::PAGE;
    }

    public function updatedCache(): void
    {
        $this->limit = self::PAGE;
    }

    public function showMore(): void
    {
        $this->limit = min(AnalyticsStore::RESPONSE_TIME_ROWS, $this->limit + 20);
    }

    public function showFewer(): void
    {
        $this->limit = self::PAGE;
    }

    protected function getViewData(): array
    {
        $dimensions = $this->dimensions();
        $tab = array_key_exists($this->tab, $dimensions) ? $this->tab : 'hostname';
        $measures = self::measures();
        $measure = array_key_exists($this->measure, $measures) ? $this->measure : 'total';
        $cache = in_array($this->cache, AnalyticsStore::RESPONSE_TIME_CACHE_RESULTS, true) ? $this->cache : null;
        $data = [
            'tabs' => $dimensions, 'active' => $tab, 'measures' => $measures, 'groups' => self::MEASURE_GROUPS, 'shown' => $measure, 'filtered' => null,
            'cacheResults' => AnalyticsStore::RESPONSE_TIME_CACHE_RESULTS, 'state' => 'no_data', 'overall' => [], 'split' => null,
            'breakdownState' => 'no_data', 'rows' => [], 'hasMore' => false, 'note' => null,
        ];
        $scope = $this->responseTimeScope();
        if ($scope === null) {
            return $data;
        }
        $data['filtered'] = $scope['filtered'];
        $store = app(AnalyticsStore::class)->withinWidgetBudget();
        $rows = null;
        try {
            if ($tab === 'path') {
                $overall = $store->responseTimes($scope['domain'], $scope['range'], edgeId: $scope['edge'], cache: $cache)[0] ?? null;
            } else {
                ['overall' => $overall, 'rows' => $rows] = $store->responseTimesWithBreakdown($scope['domain'], $scope['range'], $tab, $measure, $scope['edge'], $cache);
            }
        } catch (Throwable) {
            return [...$data, 'state' => 'unavailable'];
        }
        if ($overall === null || array_sum(array_map(fn (string $key): int => (int) $overall["{$key}_requests"], array_keys($measures))) === 0) {
            return $data;
        }
        $data['state'] = 'ready';
        foreach (self::MEASURE_GROUPS as $group => $keys) {
            $data['overall'][] = ['group' => $group, 'rows' => array_map(fn (string $key): array => ['key' => $key, 'label' => $measures[$key], 'help' => self::MEASURE_HELP[$key], ...$this->timings($overall, $key)], $keys)];
        }
        $data['split'] = $this->split($overall);

        if ($tab === 'path' && AnalyticsStore::singleDomain($scope['domain']) === null) {
            return [...$data, 'breakdownState' => 'not_offered', 'note' => 'Paths are read for one domain at a time. Select one domain to see them.'];
        }
        $range = $tab === 'path' ? $scope['raw'] : $scope['range'];
        if ($tab === 'path') {
            $data['note'] = $range === null
                ? 'Request details are kept for 7 days, so this range has no paths. Select a range that ends within the last 7 days.'
                : 'Paths cover the last '.max(1, (int) ceil($range['from']->diffInHours($range['to']))).' hours of the range.';
        }
        // The histograms of a sampled domain are built from its stored rows. Its exact totals are in the summary and the traffic charts.
        if (RawRequestRows::anyPartial($scope['domain'])) {
            $data['note'] = trim($data['note'].' '.RawRequestRows::ESTIMATE_TIMES);
        }
        if ($range === null) {
            return [...$data, 'breakdownState' => 'not_offered'];
        }
        try {
            $rows ??= $store->responseTimes($scope['domain'], $range, $tab, $measure, $scope['edge'], $cache);
        } catch (Throwable) {
            return [...$data, 'breakdownState' => 'unavailable'];
        }
        if ($rows === []) {
            return $data;
        }
        $page = array_slice($rows, 0, $this->limit);

        return [
            ...$data,
            'breakdownState' => 'ready',
            'rows' => array_map(fn (array $row, string $label): array => [
                'label' => $label, 'hostname' => $tab === 'path' ? (string) $row['hostname'] : null, ...$this->timings($row, $measure),
            ], $page, $this->rowLabels($tab, $page)),
            'hasMore' => count($rows) > $this->limit,
        ];
    }

    /**
     * What a reader sees for one measure. A value of 0 with requests behind it is a response under the clock's one
     * millisecond resolution ("under 1 ms"), and a measure with no requests is "No requests measured", never 0.
     *
     * @return array{requests: string, measured: bool, p50: string, p95: string, p99: string}
     */
    private function timings(array $row, string $measure): array
    {
        $requests = (int) $row["{$measure}_requests"];
        $format = fn (?int $value): string => $value === null ? '' : ($value < 1 ? 'under 1 ms' : number_format($value));

        return [
            'requests' => number_format($requests), 'measured' => $requests > 0,
            'p50' => $format($row["{$measure}_p50_ms"]), 'p95' => $format($row["{$measure}_p95_ms"]), 'p99' => $format($row["{$measure}_p99_ms"]),
        ];
    }

    /**
     * The median request split into the CDN's own time, the wait for the origin, and the content transfer. Medians of
     * separate measures do not add up exactly, so the bar is a picture of proportion and says so. Absent when no
     * part has a sample.
     *
     * @return list<array{key: string, label: string, ms: int, text: string, share: float}>|null
     */
    private function split(array $overall): ?array
    {
        $parts = [];
        foreach (['processing' => 'Edge processing', 'origin_ttfb' => 'Origin TTFB', 'transfer' => 'Content transfer'] as $key => $label) {
            if ((int) $overall["{$key}_requests"] > 0 && $overall["{$key}_p50_ms"] !== null) {
                $parts[] = ['key' => $key, 'label' => $label, 'ms' => (int) $overall["{$key}_p50_ms"]];
            }
        }
        $sum = array_sum(array_column($parts, 'ms'));
        if ($parts === [] || $sum === 0) {
            return null;
        }

        return array_map(fn (array $part): array => [...$part, 'text' => $part['ms'] < 1 ? 'under 1 ms' : number_format($part['ms']).' ms', 'share' => round(100 * $part['ms'] / $sum, 1)], $parts);
    }
}
