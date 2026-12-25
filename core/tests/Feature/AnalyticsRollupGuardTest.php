<?php

namespace Tests\Feature;

use App\Models\Domain;
use App\Support\AnalyticsStore;
use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Http;
use Illuminate\Validation\ValidationException;
use ReflectionMethod;
use Tests\TestCase;

/**
 * Panel and API queries across domains read the rollups. Raw request and DNS events are read for one domain and a bounded
 * window, except by the request log itself. This test sends every store call that accepts more than one domain with no
 * domain and with a set of domains, and fails when a call reaches a raw table. A store method that takes a domain scope and
 * is neither listed here nor in one of the raw families below fails the test, so a new query has to say which side it is on.
 */
class AnalyticsRollupGuardTest extends TestCase
{
    /** The request log reads raw events across domains by design; its window is at most 24 hours and one page of rows. */
    private const REQUEST_LOG = ['logs', 'logEvents', 'logOutcomes', 'exportLogEvents'];

    /**
     * Investigate looks up one value in stored events across the viewer's domains by design. Its window is at most seven days
     * (24 hours for a network or AS number over all domains, see InvestigateTest), with a row limit and a shared time budget.
     */
    private const INVESTIGATION = ['subjectTotals', 'subjectBreakdown', 'subjectDecisions', 'subjectRequests', 'subjectDnsQueries'];

    /**
     * The summary the Investigate page opens with ranks client networks, hostnames and rules, which no rollup holds. It reads
     * the refused requests of one day, at most five rows an answer, and each answer is kept (see InvestigateSummaryTest).
     */
    private const INVESTIGATE_SUMMARY = ['refusedRequests'];

    private const RAW_TABLES = ['cdnf.edge_events', 'cdnf.dns_events'];

    /** @return list<string> */
    private function everyMultiDomainEntryPoint(): array
    {
        $names = [];
        foreach ([AnalyticsStore::class] as $class) {
            foreach ((new \ReflectionClass($class))->getMethods(ReflectionMethod::IS_PUBLIC) as $method) {
                $first = $method->getParameters()[0] ?? null;
                if (! $method->isStatic() && $first !== null && $first->getName() === 'domain' && (string) $first->getType() !== Domain::class) {
                    $names[] = $method->getName();
                }
            }
        }

        return $names;
    }

    public function test_every_store_call_that_accepts_a_set_is_covered_by_this_guard(): void
    {
        $covered = [...array_keys($this->calls(new Domain, $this->range())), ...self::REQUEST_LOG, ...self::INVESTIGATION, ...self::INVESTIGATE_SUMMARY];

        $this->assertEqualsCanonicalizing(array_unique($covered), array_unique($this->everyMultiDomainEntryPoint()));
    }

    public function test_no_panel_or_api_view_reads_raw_events_across_domains(): void
    {
        config(['services.clickhouse.url' => 'http://clickhouse.test']);
        Http::fake(['clickhouse.test*' => Http::response('', 200)]);
        $set = [];
        foreach ([7, 8, 9] as $id) {
            $domain = new Domain(['name' => "guard{$id}.example.test"]);
            $domain->id = $id;
            $set[] = $domain;
        }

        foreach ([null, $set] as $scope) {
            foreach ($this->calls($scope, $this->range()) as $name => $calls) {
                foreach ($calls as $label => $call) {
                    Http::fake(['clickhouse.test*' => Http::response('', 200)]);
                    $before = Http::recorded()->count();
                    try {
                        $call(app(AnalyticsStore::class));
                    } catch (ValidationException) {
                        // Refusing the scope is the allowed answer for a view that needs one domain.
                    }
                    foreach (Http::recorded()->skip($before) as [$request]) {
                        foreach (self::RAW_TABLES as $table) {
                            $this->assertStringNotContainsString($table, $request->body(), "{$name} ({$label}) read {$table} across domains");
                        }
                    }
                }
            }
        }
    }

    public function test_raw_events_are_read_for_one_domain_when_the_view_needs_the_event_rows(): void
    {
        config(['services.clickhouse.url' => 'http://clickhouse.test']);
        Http::fake(['clickhouse.test*' => Http::response('', 200)]);
        $domain = new Domain(['name' => 'guard.example.test']);
        $domain->id = 7;

        app(AnalyticsStore::class)->topUrls([$domain], $this->range());
        app(AnalyticsStore::class)->aggregate($domain, $this->range(), 'security-agents');

        $queries = Http::recorded()->map(fn (array $pair): string => $pair[0]->body());
        $this->assertCount(2, $queries);
        foreach ($queries as $sql) {
            $this->assertStringContainsString('cdnf.edge_events', $sql);
            $this->assertStringContainsString('domain_id', $sql);
        }
    }

    public function test_the_platform_compression_view_reads_the_hourly_rollup(): void
    {
        config(['services.clickhouse.url' => 'http://clickhouse.test']);
        Http::fake(['clickhouse.test*' => Http::response('', 200)]);

        app(AnalyticsStore::class)->aggregate(null, $this->range(), 'compression');

        Http::assertSent(fn ($request): bool => str_contains($request->body(), 'FROM cdnf.edge_compression_hourly') && ! str_contains($request->body(), 'cdnf.edge_events'));
    }

    /** @return array{from: CarbonImmutable, to: CarbonImmutable, raw: bool} */
    private function range(): array
    {
        $to = CarbonImmutable::now('UTC')->startOfHour();

        return ['from' => $to->subDays(30), 'to' => $to, 'raw' => false];
    }

    /**
     * @param  Domain|array<int, Domain>|null  $scope
     * @return array<string, array<string, callable(AnalyticsStore): mixed>>
     */
    private function calls(Domain|array|null $scope, array $range): array
    {
        $views = ['timeseries', 'traffic', 'status-codes', 'cache', 'countries', 'hostnames', 'origin', 'edges', 'domains', 'compression', 'volume-edges', 'volume-cells',
            'volume-domains', 'volume-countries', 'security-bands', 'security-actions', 'security-countries', 'security-asns', 'security-paths', 'security-agents', 'dns'];
        $day = [...$range, 'from' => $range['to']->subDay(), 'raw' => true];

        return [
            'summary' => ['summary' => fn (AnalyticsStore $store) => $store->summary($scope, $range, true)],
            'aggregate' => array_combine($views, array_map(fn (string $view): callable => fn (AnalyticsStore $store) => $store->aggregate($scope, $view === 'security-paths' || $view === 'security-agents' ? $day : $range, $view), $views)),
            'operationalTrafficSeries' => ['hour' => fn (AnalyticsStore $store) => $store->operationalTrafficSeries($scope, $range)],
            'operationalDnsSeries' => ['hour' => fn (AnalyticsStore $store) => $store->operationalDnsSeries($scope, $range)],
            'investigation' => array_combine(['traffic', 'cache', 'origin', 'dns'], array_map(fn (string $view): callable => fn (AnalyticsStore $store) => $store->investigation($scope, $range, $day, $view, '5xx'), ['traffic', 'cache', 'origin', 'dns'])),
            'responseTimes' => array_combine(['all', 'hostname', 'path', 'country', 'edge'], array_map(fn (?string $by): callable => fn (AnalyticsStore $store) => $store->responseTimes($scope, $by === 'path' ? $day : $range, $by === 'all' ? null : $by), ['all', 'hostname', 'path', 'country', 'edge'])),
            'refusalTotals' => ['day' => fn (AnalyticsStore $store) => $store->refusalTotals($scope, $range['to'])],
            'refusedAsNumbers' => ['day' => fn (AnalyticsStore $store) => $store->refusedAsNumbers($scope, $range['to'])],
            'topUrls' => ['paths' => fn (AnalyticsStore $store) => $store->topUrls($scope ?? [], $day)],
        ];
    }
}
