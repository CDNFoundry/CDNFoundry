<?php

namespace Tests\Feature;

use App\Models\Backup;
use App\Models\Edge;
use App\Models\UsageCoverage;
use App\Support\SystemHealth;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use RuntimeException;
use Tests\TestCase;

class HealthApiTest extends TestCase
{
    use RefreshDatabase;

    public function test_fleet_doctor_command_prints_components_and_queues_as_json(): void
    {
        $this->assertSame(0, Artisan::call('cdnf:system:components'));

        $output = Artisan::output();
        $payload = json_decode($output, true, flags: JSON_THROW_ON_ERROR);
        $this->assertContains($payload['status'], ['healthy', 'degraded', 'unavailable']);
        $this->assertArrayHasKey('control_database', $payload['components']);
        $this->assertArrayHasKey('backups', $payload['components']);
        $this->assertIsArray($payload['queues']);
    }

    public function test_a_stopped_prometheus_shows_as_unavailable_on_the_health_page(): void
    {
        Http::fake([config('services.prometheus.url').'/*' => Http::response('', 503), '*' => Http::response('Ok.', 200)]);
        $components = app(SystemHealth::class)->components();
        $this->assertSame('unavailable', $components['prometheus']['status']);
        $this->assertSame('healthy', $components['loki']['status']);
        $this->assertStringContainsString('Metrics and alert rules', json_encode(app(SystemHealth::class)->publicSnapshot($components, []), JSON_THROW_ON_ERROR));
    }

    public function test_a_stopped_loki_shows_as_unavailable_on_the_health_page(): void
    {
        Http::fake([config('services.loki.url').'/*' => Http::failedConnection(), '*' => Http::response('Ok.', 200)]);
        $components = app(SystemHealth::class)->components();
        $this->assertSame('healthy', $components['prometheus']['status']);
        $this->assertSame('unavailable', $components['loki']['status']);
    }

    public function test_a_scheduler_that_stopped_beating_is_degraded(): void
    {
        Http::fake(['*' => Http::response('Ok.', 200)]);
        Cache::put('operations:scheduler_heartbeat', now()->subSeconds(10)->toIso8601String());
        $this->assertSame('healthy', app(SystemHealth::class)->components()['scheduler']['status']);

        Cache::put('operations:scheduler_heartbeat', now()->subDay()->toIso8601String());
        $this->assertSame('degraded', app(SystemHealth::class)->components()['scheduler']['status']);
    }

    public function test_usage_is_degraded_when_no_hour_was_built_for_more_than_three_hours(): void
    {
        Http::fake(['*' => Http::response('Ok.', 200)]);
        $this->travelTo('2026-12-24 14:13:00');
        $this->coverage('2026-12-20 16:00:00', 'finalized');
        $usage = app(SystemHealth::class)->components()['usage'];
        $this->assertSame('degraded', $usage['status']);

        // A quiet hour is built too: it says there was no traffic, not that usage processing stopped.
        $this->coverage('2026-12-24 11:00:00', 'incomplete');
        $usage = app(SystemHealth::class)->components()['usage'];
        $this->assertSame('healthy', $usage['status']);
        $this->assertStringStartsWith('2026-12-24 12:00:00', $usage['details']['last_built_interval']);
        $this->assertStringStartsWith('2026-12-20 17:00:00', $usage['details']['last_finalized_interval']);
    }

    public function test_a_verified_backup_older_than_the_limit_is_degraded(): void
    {
        Http::fake(['*' => Http::response('Ok.', 200)]);
        $backup = Backup::query()->create(['status' => 'succeeded', 'verified_at' => now()->subHours(2)]);
        $this->assertSame('healthy', app(SystemHealth::class)->components()['backups']['status']);

        $backup->update(['verified_at' => now()->subDays(3)]);
        $this->assertSame('degraded', app(SystemHealth::class)->components()['backups']['status']);
    }

    private function coverage(string $hour, string $status): void
    {
        UsageCoverage::query()->create([
            'interval_start' => $hour, 'interval_end' => date('Y-m-d H:i:s', strtotime($hour.' UTC') + 3600), 'status' => $status,
            'domains_with_traffic' => 0, 'built_at' => now(),
        ]);
    }

    public function test_liveness_does_not_require_authentication(): void
    {
        $this->getJson('/api/health')->assertOk()->assertExactJson(['status' => 'ok']);
    }

    public function test_browser_health_link_shows_public_snapshot_and_keeps_json_liveness(): void
    {
        $this->withHeader('Accept', 'text/html')->get('/api/health')->assertRedirect('/health');
        $this->withHeader('Accept', 'text/html')->get('/api/health?format=json')->assertOk()->assertExactJson(['status' => 'ok']);

        $this->get('/health')->assertOk()->assertSee('Status unavailable')->assertSee('No operational snapshot is available yet');

        Cache::put(SystemHealth::PUBLIC_CACHE_KEY, [
            'status' => 'degraded', 'checked_at' => now()->toIso8601String(),
            'groups' => [[
                'key' => 'dns', 'label' => 'DNS', 'description' => 'Authoritative service and zone delivery',
                'status' => 'degraded', 'checks' => [['name' => 'Nameservers', 'status' => 'degraded']],
            ]],
        ], now()->addMinutes(10));
        $this->get('/health')->assertOk()->assertSee('Some systems degraded')->assertSee('Nameservers');

        $this->travel(3)->minutes();
        $this->get('/health')->assertOk()->assertSee('Status unavailable')->assertSee('historical');
    }

    public function test_public_health_snapshot_exposes_only_safe_states(): void
    {
        $health = app(SystemHealth::class);
        $snapshot = $health->publicSnapshot([
            'authoritative_dns' => ['status' => 'degraded', 'details' => ['api_key' => 'never-public']],
            'control_database' => ['status' => 'healthy', 'details' => ['host' => 'private-db']],
        ], ['interactive' => ['status' => 'unavailable', 'depth' => 123]]);

        $this->assertSame('degraded', $snapshot['groups'][0]['status']);
        $this->assertSame('outage', $snapshot['status']);
        $this->assertStringNotContainsString('never-public', json_encode($snapshot, JSON_THROW_ON_ERROR));
        $this->assertStringNotContainsString('private-db', json_encode($snapshot, JSON_THROW_ON_ERROR));
        $this->assertStringNotContainsString('123', json_encode($snapshot, JSON_THROW_ON_ERROR));
    }

    public function test_scheduler_command_publishes_a_bounded_status_snapshot(): void
    {
        Http::fake(['*' => Http::response('Ok.', 200)]);
        $edge = Edge::query()->create(['name' => 'private-edge-label', 'country_code' => 'SG', 'continent_code' => 'AS']);
        $edge->cells()->create(['slot' => 1, 'capacity' => ['memory_usage' => 90, 'memory_limit' => 100]]);
        $edge->cells()->create(['slot' => 2, 'capacity' => ['memory_usage' => 50, 'memory_limit' => 100]]);

        $this->artisan('cdnf:health:publish')->assertExitCode(0);
        $snapshot = Cache::get(SystemHealth::PUBLIC_CACHE_KEY);
        $assistantSnapshot = Cache::get(SystemHealth::ASSISTANT_CACHE_KEY);

        $this->assertCount(7, $snapshot['groups']);
        $this->assertArrayHasKey('checked_at', $snapshot);
        $this->assertArrayNotHasKey('details', $snapshot['groups'][0]['checks'][0]);
        $this->assertSame($snapshot['checked_at'], $assistantSnapshot['observed_at']);
        $this->assertArrayHasKey('edge_capacity', $assistantSnapshot['counts']);
        $this->assertArrayNotHasKey('counts', $snapshot);
        $this->assertSame([$edge->id => 1], $assistantSnapshot['pressured_edges']);
        $this->assertFalse($assistantSnapshot['pressured_edges_truncated']);
        $this->assertArrayNotHasKey('pressured_edges', $snapshot);
        $this->assertStringNotContainsString('private-edge-label', json_encode($assistantSnapshot, JSON_THROW_ON_ERROR));
    }

    public function test_a_full_runtime_counter_dictionary_is_not_edge_capacity_pressure(): void
    {
        Http::fake(['*' => Http::response('Ok.', 200)]);
        $edge = Edge::query()->create(['name' => 'counter-edge', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true]);
        $edge->cells()->create(['slot' => 1, 'capacity' => ['cache_usage' => 9_437_184, 'cache_limit' => 10_485_760, 'memory_usage' => 10, 'memory_limit' => 100]]);

        $capacity = app(SystemHealth::class)->components()['edge_capacity'];

        $this->assertSame('healthy', $capacity['status']);
        $this->assertSame(0, $capacity['details']['pressured_cells']);
        $this->assertSame(1, $capacity['details']['scanned_cells']);

        $edge->cells()->create(['slot' => 2, 'capacity' => ['active_connections' => 3_500, 'connection_limit' => 4_096]]);
        $this->assertSame(1, app(SystemHealth::class)->components()['edge_capacity']['details']['pressured_cells']);
    }

    public function test_public_status_page_degrades_without_exposing_cache_errors(): void
    {
        Cache::shouldReceive('get')->once()->andThrow(new RuntimeException('private-cache-address'));

        $this->get('/health')->assertOk()->assertSee('Status unavailable')->assertDontSee('private-cache-address');
    }

    public function test_request_id_is_accepted_when_bounded_and_generated_when_invalid(): void
    {
        $this->withHeader('X-Request-ID', 'edge-sync:abc-123')
            ->getJson('/api/health')
            ->assertHeader('X-Request-ID', 'edge-sync:abc-123');

        $response = $this->withHeader('X-Request-ID', str_repeat('x', 97))->getJson('/api/health');
        $this->assertMatchesRegularExpression('/\A[0-9a-f-]{36}\z/', (string) $response->headers->get('X-Request-ID'));

        $this->withHeader('X-Request-ID', 'failed-request-123')
            ->getJson('/api/does-not-exist')
            ->assertNotFound()
            ->assertHeader('X-Request-ID', 'failed-request-123');
    }
}
