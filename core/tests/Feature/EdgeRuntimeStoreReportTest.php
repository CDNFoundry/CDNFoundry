<?php

namespace Tests\Feature;

use App\Models\Edge;
use App\Support\ControlPlaneGauges;
use App\Support\SystemHealth;
use Closure;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

class EdgeRuntimeStoreReportTest extends TestCase
{
    use RefreshDatabase;

    public static Edge $edge;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        self::$edge = Edge::query()->create(['name' => 'singapore-1', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now(), 'capacity' => []]);
        self::$edge->cells()->create(['slot' => 1, 'status' => 'unassigned']);
        app('router')->aliasMiddleware('edge.auth', RuntimeStoreEdgeAuth::class);
        $this->withoutMiddleware(['throttle:edge-agent']);
    }

    private function heartbeat(array $extra = [], array $capacity = [])
    {
        return $this->postJson('/edge/v1/heartbeat', ['agent_version' => '2.0.0', 'listener_ready' => false, 'active_sequence' => 0,
            'cells' => [['name' => 'cell-01', 'status' => 'stopped', 'capacity' => ['active_connections' => 0, ...$capacity]]], ...$extra]);
    }

    private function gauges(): string
    {
        $snapshot = app(ControlPlaneGauges::class)->refresh(app(SystemHealth::class));
        $this->assertNotNull($snapshot);

        return $snapshot['lines'];
    }

    public function test_the_report_is_recorded_and_exported_per_host_and_cell(): void
    {
        $this->heartbeat(['store' => ['data_bytes' => 16, 'map_bytes' => 64, 'write_failures' => 3, 'last_write_failed' => true]], ['store_errors' => 2])->assertOk();

        $text = $this->gauges();
        $labels = 'edge="'.self::$edge->id.'",pop="singapore-1"';
        $this->assertStringContainsString('cdnfoundry_edge_store_used_ratio{'.$labels.'} 0.250000', $text);
        $this->assertStringContainsString('cdnfoundry_edge_store_write_failed{'.$labels.'} 1', $text);
        $this->assertStringContainsString('cdnfoundry_edge_store_write_failures_total{'.$labels.'} 3', $text);
        $this->assertStringContainsString('cdnfoundry_cell_store_errors_total{'.$labels.',pool="unassigned",cell="cell-01"} 2', $text);
    }

    public function test_the_ratio_uses_the_volume_when_it_is_smaller_than_the_map(): void
    {
        $this->heartbeat(['store' => ['data_bytes' => 16, 'map_bytes' => 64000, 'volume_bytes' => 32, 'write_failures' => 0, 'last_write_failed' => false]])->assertOk();

        $this->assertStringContainsString('cdnfoundry_edge_store_used_ratio{edge="'.self::$edge->id.'",pop="singapore-1"} 0.500000', $this->gauges());
    }

    public function test_a_full_cell_report_still_fits_the_capacity_limit_and_cell_counts_are_validated(): void
    {
        // Every key a cell reports besides `listen_digest`, which the agent removes before it forwards the report.
        $report = array_fill_keys(['assigned_domain_count', 'security_domains_dropped', 'active_revision', 'active_generation', 'openresty_version',
            'ruleset_versions', 'dataset_versions', 'requests_per_second', 'origin_connections', 'cpu_usage', 'memory_usage', 'memory_limit',
            'cache_size_bytes', 'cache_usage', 'cache_limit', 'cache_free_bytes', 'connection_limit', 'temporary_storage_usage',
            'telemetry_buffer_usage', 'rejected_requests', 'last_restart_at'], null);
        unset($report['ruleset_versions'], $report['dataset_versions']);
        $report = [...$report, 'ruleset_versions' => [], 'dataset_versions' => ['ip_lists' => str_repeat('a', 64)], 'store_errors' => 0];

        $this->heartbeat(capacity: $report)->assertOk();
        $this->heartbeat(capacity: ['store_errors' => -1])->assertUnprocessable();
        $this->heartbeat(capacity: ['store_errors' => 'many'])->assertUnprocessable();
    }

    public function test_an_agent_without_the_report_has_no_series_and_a_malformed_report_never_fails_the_heartbeat(): void
    {
        $this->heartbeat()->assertOk();
        $this->assertNull(self::$edge->refresh()->capacity['store']);
        $this->assertStringNotContainsString('_store_', $this->gauges());

        $this->heartbeat(['store' => ['map_bytes' => 'large']])->assertOk();
        $this->assertNull(self::$edge->refresh()->capacity['store']);
    }
}

class RuntimeStoreEdgeAuth
{
    public function handle(Request $request, Closure $next): mixed
    {
        $request->attributes->set('edge', EdgeRuntimeStoreReportTest::$edge->refresh());

        return $next($request);
    }
}
