<?php

namespace Tests\Feature;

use App\Enums\DomainLifecycleState;
use App\Filament\Admin\Widgets\ResponseTime;
use App\Filament\Domain\Widgets\AnalyticsResponseTime;
use App\Models\Domain;
use App\Models\User;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use Livewire\Livewire;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

/**
 * Guards the SQL, scope, bounds, and shape of the response time numbers. The percentiles themselves are qualified on a real
 * ClickHouse by tests/e2e/response_time_queries.py.
 */
class AnalyticsResponseTimeTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        config(['services.clickhouse.url' => 'http://clickhouse.test']);
        // The histograms were added today, so every range here also reads the states from before them.
        Cache::put('analytics:histograms-applied', now()->toDateTimeString(), 3600);
    }

    public function test_a_range_after_the_first_day_with_histograms_reads_no_states_and_asks_for_that_day_once(): void
    {
        Cache::forget('analytics:histograms-applied');
        [$user, $domain] = $this->ownedDomain();
        Http::fake(fn (Request $request) => Http::response(str_contains($request->body(), 'schema_migrations') ? json_encode(['applied' => '2026-11-01 10:15:00']) : ''));
        $url = "/api/domains/{$domain->id}/analytics/response-time?by=country";

        $this->actingAs($user)->getJson("{$url}&from=2026-11-02T00:00:00Z&to=2026-11-20T00:00:00Z")->assertOk();
        $this->actingAs($user)->getJson("{$url}&from=2026-11-01T00:00:00Z&to=2026-11-20T00:00:00Z")->assertOk();

        [$day, $after, $across] = Http::recorded()->map(fn (array $pair): string => $pair[0]->body())->all();
        $this->assertStringContainsString("name = '2026_12_31_response_time_histograms.sql'", $day);
        $this->assertStringNotContainsString('edge_traffic', $after);
        $this->assertStringNotContainsString("toDateTime('", $after);
        $this->assertStringContainsString("interval_start >= toDateTime('2026-11-02 00:00:00', 'UTC')", $across);
        $this->assertStringContainsString("FROM cdnf.edge_traffic_daily WHERE domain_id = {domain_id:UInt64} AND interval_start < toDateTime('2026-11-02 00:00:00', 'UTC')", $across);
    }

    public function test_a_short_range_reads_the_hourly_rollup_and_leaves_out_rows_without_timing(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response(json_encode([
            'total_requests' => '40', 'total_quantiles' => [12.4, 180.6, 900], 'origin_requests' => '0', 'origin_quantiles' => [null, null, null],
        ]))]);

        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time")->assertOk()
            ->assertJsonPath('data.0.total_requests', 40)->assertJsonPath('data.0.total_p50_ms', 12)->assertJsonPath('data.0.total_p95_ms', 181)->assertJsonPath('data.0.total_p99_ms', 900)
            ->assertJsonPath('data.0.origin_requests', 0)->assertJsonPath('data.0.origin_p50_ms', null)->assertJsonPath('data.0.origin_p99_ms', null)
            // A measure the store returned nothing for has no requests and no percentile, never a zero.
            ->assertJsonPath('data.0.ttfb_requests', 0)->assertJsonPath('data.0.ttfb_p50_ms', null)->assertJsonPath('data.0.transfer_p99_ms', null)
            ->assertJsonPath('meta.units.latency', 'milliseconds');

        Http::assertSent(function (Request $request) use ($domain): bool {
            $sql = $request->body();
            parse_str((string) parse_url($request->url(), PHP_URL_QUERY), $query);

            return str_contains($sql, 'SELECT timings FROM cdnf.edge_latency_hourly WHERE domain_id = {domain_id:UInt64}')
                && str_contains($sql, 'measure IN (0, 1, 2, 3, 4, 5, 6, 7)')
                && str_contains($sql, 'sumIf(weight, measure = 0)') && str_contains($sql, 'AS total_requests')
                // History from before the histograms: the states, only up to the migration that added them.
                && str_contains($sql, 'FROM cdnf.edge_traffic_hourly WHERE domain_id = {domain_id:UInt64} AND interval_start < toDateTime('."'".now()->addDay()->toDateString())
                && str_contains($sql, "(edge_latency_q, protocol != '')")
                && str_contains($sql, "sumIf(requests, protocol != '')")
                && ! str_contains($sql, '_daily')
                && (int) $query['param_domain_id'] === $domain->id;
        });
    }

    public function test_a_long_range_reads_whole_days_from_the_daily_rollup_and_both_ends_from_the_hourly_one(): void
    {
        $this->travelTo('2026-12-08 15:30:00');
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response('')]);

        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?by=country&from=2026-11-08T15:30:00Z&to=2026-12-08T15:30:00Z")->assertOk();

        Http::assertSent(function (Request $request): bool {
            $sql = $request->body();
            parse_str((string) parse_url($request->url(), PHP_URL_QUERY), $query);

            return str_contains($sql, 'SELECT country, timings FROM cdnf.edge_latency_hourly WHERE domain_id = {domain_id:UInt64} AND interval_start >= toDateTime(')
                && str_contains($sql, 'AND interval_start < {to:DateTime64} AND NOT (interval_start >= {first_day:DateTime}')
                && str_contains($sql, 'UNION ALL SELECT country, protocol AS protocol')
                && str_contains($sql, 'AND interval_start >= {first_day:DateTime} AND interval_start < {last_day:DateTime}')
                && str_contains($sql, 'GROUP BY country HAVING total_requests > 0 ORDER BY total_requests DESC, country LIMIT 100')
                && $query['param_first_day'] === '2026-11-09 00:00:00'
                && $query['param_last_day'] === '2026-12-08 00:00:00';
        });
    }

    public function test_paths_come_from_raw_events_of_at_most_24_hours(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response(json_encode([
            'hostname' => 'www.timing.example.test', 'path' => '/checkout', 'total_requests' => 3, 'total_quantiles' => [5, 6, 7],
            'origin_requests' => 2, 'origin_quantiles' => [4, 5, 5],
        ]))]);
        $url = "/api/domains/{$domain->id}/analytics/response-time?by=path";

        $this->actingAs($user)->getJson($url.'&order=origin')->assertOk()
            ->assertJsonPath('data.0.path', '/checkout')->assertJsonPath('data.0.origin_p95_ms', 5);
        $this->actingAs($user)->getJson($url.'&from='.now()->subHours(25)->toIso8601ZuluString().'&to='.now()->toIso8601ZuluString())->assertUnprocessable();

        Http::assertSentCount(1);
        Http::assertSent(fn (Request $request): bool => str_contains($request->body(), 'FROM cdnf.edge_events WHERE domain_id = {domain_id:UInt64}')
            && str_contains($request->body(), '(hostname, path) IN (SELECT arrayJoin(topKIf(100, 10)((hostname, path), origin_latency_ms IS NOT NULL)) FROM cdnf.edge_events WHERE domain_id = {domain_id:UInt64}')
            && str_contains($request->url(), 'max_rows_to_read=20000000')
            && str_contains($request->body(), "event_type != 'tls'")
            && str_contains($request->body(), "countIf(server_protocol != '') AS total_requests")
            && str_contains($request->body(), '(ifNull(origin_latency_ms, 0), origin_latency_ms IS NOT NULL)')
            && str_contains($request->body(), 'GROUP BY hostname, path HAVING origin_requests > 0 ORDER BY origin_requests DESC, hostname, path'));
    }

    public function test_a_measure_in_the_latency_pair_reads_its_own_histogram_and_a_waf_time_is_reported_in_milliseconds(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response(json_encode([
            'hostname' => 'www.timing.example.test', 'total_requests' => 9, 'total_quantiles' => [1, 2, 3], 'origin_requests' => 0, 'origin_quantiles' => [null, null, null],
            'waf_requests' => 9, 'waf_quantiles' => [420.0, 2600.0, 14800.0],
        ]))]);

        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?by=hostname&order=waf")->assertOk()
            ->assertJsonPath('data.0.waf_requests', 9)->assertJsonPath('data.0.waf_p50_ms', 0)->assertJsonPath('data.0.waf_p95_ms', 3)->assertJsonPath('data.0.waf_p99_ms', 15);

        Http::assertSent(function (Request $request): bool {
            $sql = $request->body();

            return str_contains($sql, 'FROM cdnf.edge_latency_hourly WHERE domain_id = {domain_id:UInt64}')
                && str_contains($sql, 'measure IN (0, 6, 3)') && str_contains($sql, '(3, sum(waf_samples)')
                && str_contains($sql, 'GROUP BY hostname HAVING waf_requests > 0 ORDER BY waf_requests DESC, hostname LIMIT 100');
        });
    }

    public function test_origin_first_byte_takes_its_states_from_the_traffic_rollup_and_its_samples_from_the_pair(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response('')]);

        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?by=country&order=origin_ttfb")->assertOk();

        Http::assertSent(function (Request $request): bool {
            $sql = $request->body();

            return str_contains($sql, 'ttfb_q AS origin_ttfb_q')
                && str_contains($sql, 'origin_ttfb_samples AS origin_ttfb_samples')
                && str_contains($sql, 'UNION ALL SELECT country')
                && str_contains($sql, '(5, sum(origin_ttfb_samples)');
        });
    }

    public function test_the_cache_filter_limits_every_read_and_refuses_other_values(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response('')]);

        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?cache=HIT")->assertOk();
        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?by=path&cache=MISS")->assertOk();
        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?cache=BYPASS")->assertUnprocessable();
        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?order=speed")->assertUnprocessable();

        $sent = Http::recorded()->map(function (array $pair): array {
            parse_str((string) parse_url($pair[0]->url(), PHP_URL_QUERY), $query);

            return [$pair[0]->body(), $query['param_cache_result'] ?? null];
        });
        $this->assertCount(2, $sent);
        $this->assertSame(['HIT', 'MISS'], $sent->pluck(1)->all());
        foreach ($sent as [$sql]) {
            $this->assertStringContainsString('cache_status = {cache_result:String}', $sql);
        }
    }

    public function test_paths_rank_by_the_measure_and_read_each_sample_from_the_raw_event(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response('')]);

        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?by=path&order=processing")->assertOk();

        Http::assertSent(fn (Request $request): bool => str_contains($request->body(), 'countIf(edge_ttfb_ms IS NOT NULL AND (upstream_connect_ms IS NULL OR upstream_header_ms IS NOT NULL)) AS processing_requests')
            && str_contains($request->body(), 'toUInt32(greatest(toInt64(ifNull(edge_ttfb_ms, 0)) - toInt64(ifNull(upstream_header_ms, 0)), 0))')
            && str_contains($request->body(), 'topKIf(100, 10)((hostname, path), edge_ttfb_ms IS NOT NULL AND (upstream_connect_ms IS NULL OR upstream_header_ms IS NOT NULL))')
            && str_contains($request->body(), 'HAVING processing_requests > 0 ORDER BY processing_requests DESC'));
    }

    public function test_a_domain_user_reads_only_assigned_domains_and_never_edges(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response('')]);

        $this->actingAs(User::factory()->create())->getJson("/api/domains/{$domain->id}/analytics/response-time")->assertNotFound();
        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time?by=edge")->assertUnprocessable();
        $this->actingAs($user)->getJson('/api/admin/analytics/response-time')->assertForbidden();

        Http::assertNothingSent();
    }

    /** @return array<string, array{0: string, 1: string}> */
    public static function administratorBreakdowns(): array
    {
        return ['hostname' => ['hostname', 'GROUP BY hostname '], 'country' => ['country', 'GROUP BY country '], 'edge' => ['edge', 'GROUP BY edge_id ']];
    }

    #[DataProvider('administratorBreakdowns')]
    public function test_the_administrator_api_offers_every_breakdown(string $by, string $grouping): void
    {
        Http::fake(['clickhouse.test*' => Http::response('')]);

        $this->actingAs(User::factory()->admin()->create())->getJson("/api/admin/analytics/response-time?by={$by}")->assertOk()->assertJsonPath('data', []);

        Http::assertSent(fn (Request $request): bool => str_contains($request->body(), $grouping) && ! str_contains($request->body(), 'domain_id'));
    }

    public function test_the_administrator_api_refuses_paths_across_every_domain(): void
    {
        Http::fake(['clickhouse.test*' => Http::response('')]);

        $this->actingAs(User::factory()->admin()->create())->getJson('/api/admin/analytics/response-time?by=path')->assertUnprocessable()->assertJsonPath('errors.domain_id.0', 'Paths are read for one domain at a time. Select one domain.');

        Http::assertNothingSent();
    }

    public function test_an_unreachable_store_answers_with_a_stable_error(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Http::fake(['clickhouse.test*' => Http::response('', 503)]);

        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/analytics/response-time")
            ->assertStatus(503)->assertJsonPath('code', 'analytics_unavailable');
    }

    public function test_the_card_reads_the_overall_figures_and_the_breakdown_with_one_query_once_every_day_has_histograms(): void
    {
        [$user, $domain] = $this->ownedDomain();
        Cache::put('analytics:histograms-applied', now()->subDays(60)->toDateTimeString(), 3600);
        Filament::setCurrentPanel(Filament::getPanel('app'));
        Http::fake(['clickhouse.test*' => Http::response(implode("\n", [
            json_encode(['hostname' => '', 'country' => '', 'total_requests' => 1500, 'total_quantiles' => [10, 20, 30], 'waf_requests' => 7, 'waf_quantiles' => [1000, 2000, 3000]]),
            json_encode(['hostname' => 'www.timing.example.test', 'country' => 'SG', 'total_requests' => 900, 'total_quantiles' => [11, 21, 31], 'waf_requests' => 0, 'waf_quantiles' => [null, null, null]]),
        ]))]);

        Livewire::withoutLazyLoading()->actingAs($user)->test(AnalyticsResponseTime::class, ['pageFilters' => ['range' => '30d', 'domains' => [(string) $domain->id]]])
            ->call('selectTab', 'country')->assertSee('1,500')->assertSee('Singapore')->assertSee('900');

        $queries = Http::recorded()->map(fn (array $pair): string => $pair[0]->body())->filter(fn (string $sql): bool => str_contains($sql, 'edge_latency') && str_contains($sql, 'country'));
        $this->assertCount(1, $queries);
        $this->assertStringContainsString('GROUP BY GROUPING SETS ((country), ()) HAVING total_requests > 0 OR grouping(country) = 1 ORDER BY grouping(country) DESC, total_requests DESC, country LIMIT 101', $queries->first());
    }

    public function test_the_domain_card_shows_every_measure_for_assigned_domains_only(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $other = Domain::query()->create(['name' => 'other.example.test', 'display_name' => 'Other', 'lifecycle_state' => DomainLifecycleState::Active, 'revision' => 1, 'nameservers_verified_at' => now()]);
        Filament::setCurrentPanel(Filament::getPanel('app'));
        Http::fake(['clickhouse.test*' => Http::response(json_encode([
            'hostname' => 'www.timing.example.test', 'total_requests' => 1200, 'total_quantiles' => [10, 20, 30],
            'origin_requests' => 0, 'origin_quantiles' => [null, null, null],
        ]))]);

        Livewire::withoutLazyLoading()->actingAs($user)
            ->test(AnalyticsResponseTime::class, ['pageFilters' => ['range' => '24h', 'domains' => [(string) $domain->id, (string) $other->id]]])
            ->assertSee('Total time includes sending the response to the client.')
            ->assertSee('Requests measured')->assertSee('1,200')->assertSee('No requests measured')->assertSee('Edge processing')->assertSee('WAF')->assertSee('www.timing.example.test')
            ->assertDontSee('Edges')
            ->call('selectTab', 'edge')->assertStatus(404);

        Http::assertSent(function (Request $request) use ($domain): bool {
            parse_str((string) parse_url($request->url(), PHP_URL_QUERY), $query);

            return $query['param_domain_ids'] === "[{$domain->id}]";
        });
    }

    public function test_a_path_breakdown_the_selection_does_not_offer_says_why_and_never_that_nothing_was_measured(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $second = Domain::query()->create(['name' => 'second.example.test', 'display_name' => 'Second', 'lifecycle_state' => DomainLifecycleState::Active, 'revision' => 1, 'nameservers_verified_at' => now()]);
        $second->users()->attach($user, ['created_at' => now()]);
        Filament::setCurrentPanel(Filament::getPanel('app'));
        Http::fake(['clickhouse.test*' => Http::response(json_encode([
            'hostname' => 'www.timing.example.test', 'total_requests' => 1200, 'total_quantiles' => [0, 20, 30], 'waf_requests' => 5, 'waf_quantiles' => [0, 2, 3],
        ]))]);
        $card = fn (array $filters) => Livewire::withoutLazyLoading()->actingAs($user)->test(AnalyticsResponseTime::class, ['pageFilters' => $filters])
            ->set('measure', 'waf')->set('cache', 'MISS')->call('selectTab', 'path');

        $card(['range' => '24h', 'domains' => [(string) $domain->id, (string) $second->id]])
            ->assertSee('Paths are read for one domain at a time.')->assertDontSee('No requests measured for')
            ->assertSee('under 1 ms')->assertSet('measure', 'waf')->assertSet('cache', 'MISS')
            ->call('selectTab', 'hostname')->assertSee('www.timing.example.test')->assertSet('measure', 'waf')->assertSet('cache', 'MISS');
        $card(['range' => 'custom', 'from' => now()->subDays(20)->toDateString(), 'to' => now()->subDays(12)->toDateString(), 'domains' => [(string) $domain->id]])
            ->assertSee('Request details are kept for 7 days')->assertDontSee('No requests measured for');
    }

    public function test_the_administrator_card_breaks_down_by_edge(): void
    {
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        Http::fake(['clickhouse.test*' => Http::response(json_encode([
            'hostname' => 'www.example.test', 'edge_id' => 'edge-not-registered', 'total_requests' => 9, 'total_quantiles' => [1, 2, 3], 'origin_requests' => 4, 'origin_quantiles' => [1, 2, 3],
        ]))]);

        Livewire::withoutLazyLoading()->actingAs(User::factory()->admin()->create())
            ->test(ResponseTime::class, ['pageFilters' => ['range' => '24h']])
            ->call('selectTab', 'edge')->assertSee('edge-not-registered');
    }

    public function test_the_card_reports_an_outage_instead_of_zeros(): void
    {
        [$user] = $this->ownedDomain();
        Filament::setCurrentPanel(Filament::getPanel('app'));
        Http::fake(['clickhouse.test*' => Http::response('', 500)]);

        Livewire::withoutLazyLoading()->actingAs($user)->test(AnalyticsResponseTime::class, ['pageFilters' => ['range' => '24h']])
            ->assertSee('Response times could not be loaded.')->assertDontSee('Requests measured');
    }

    public function test_changing_the_cache_filter_or_measure_during_an_outage_keeps_the_card_loaded(): void
    {
        [$user] = $this->ownedDomain();
        Filament::setCurrentPanel(Filament::getPanel('app'));
        Http::fake(['clickhouse.test*' => Http::response('', 500)]);

        Livewire::withoutLazyLoading()->actingAs($user)->test(AnalyticsResponseTime::class, ['pageFilters' => ['range' => '24h']])
            ->set('cache', 'HIT')->set('measure', 'processing')->call('selectTab', 'country')
            ->assertOk()->assertSee('Response times could not be loaded.')->assertDontSee('Requests measured');
    }

    /** @return array{0: User, 1: Domain} */
    private function ownedDomain(): array
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'timing.example.test', 'display_name' => 'Timing', 'lifecycle_state' => DomainLifecycleState::Active, 'revision' => 1, 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user, ['created_at' => now()]);

        return [$user, $domain];
    }
}
