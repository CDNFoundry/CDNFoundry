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

class EdgeRouteHealthTest extends TestCase
{
    use RefreshDatabase;

    public static Edge $edge;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        self::$edge = Edge::query()->create(['name' => 'singapore-1', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now(), 'capacity' => []]);
        self::$edge->cells()->create(['slot' => 1, 'status' => 'unassigned']);
        app('router')->aliasMiddleware('edge.auth', RouteHealthEdgeAuth::class);
        $this->withoutMiddleware(['throttle:edge-agent']);
    }

    private function heartbeat(array $extra = [])
    {
        return $this->postJson('/edge/v1/heartbeat', ['agent_version' => '2.0.0', 'listener_ready' => false, 'active_sequence' => 0, 'cells' => [['name' => 'cell-01', 'status' => 'stopped', 'capacity' => ['active_connections' => 0]]], ...$extra]);
    }

    private function gauges(): string
    {
        $snapshot = app(ControlPlaneGauges::class)->refresh(app(SystemHealth::class));
        $this->assertNotNull($snapshot);

        return $snapshot['lines'];
    }

    public function test_the_report_is_recorded_and_exported_and_a_host_without_it_has_no_series(): void
    {
        $this->heartbeat()->assertOk();
        $this->assertStringNotContainsString('cdnfoundry_edge_route_', $this->gauges());

        $this->heartbeat(['route_health' => ['state' => 'withdraw', 'reasons' => ['store_stale'], 'since' => now()->timestamp, 'store_lag_seconds' => 75]])->assertOk();
        $this->assertSame('withdraw', self::$edge->refresh()->capacity['route_health']['state']);
        $text = $this->gauges();
        $this->assertStringContainsString('cdnfoundry_edge_route_withdrawn{edge="'.self::$edge->id.'",pop="singapore-1"} 1', $text);
        $this->assertStringContainsString('reason="store_stale"} 1', $text);

        $this->heartbeat(['route_health' => ['state' => 'serve', 'reasons' => [], 'since' => now()->timestamp, 'store_lag_seconds' => 0]])->assertOk();
        $this->assertStringContainsString('pop="singapore-1"} 0', $this->gauges());

        // Turning the feature off on the host removes the report.
        $this->heartbeat()->assertOk();
        $this->assertNull(self::$edge->refresh()->capacity['route_health']);
    }

    public function test_an_unknown_state_or_reason_is_refused(): void
    {
        $this->heartbeat(['route_health' => ['state' => 'announce']])->assertStatus(422);
        $this->heartbeat(['route_health' => ['state' => 'withdraw', 'reasons' => ['made_up']]])->assertStatus(422);
    }

    public function test_a_drained_or_disabled_edge_is_asked_to_withdraw(): void
    {
        $this->heartbeat()->assertOk()->assertJsonPath('data.route_withdraw', false);
        self::$edge->update(['drained' => true]);
        $this->heartbeat()->assertOk()->assertJsonPath('data.route_withdraw', true);
        self::$edge->update(['drained' => false, 'enabled' => false]);
        $this->heartbeat()->assertOk()->assertJsonPath('data.route_withdraw', true);
    }
}

class RouteHealthEdgeAuth
{
    public function handle(Request $request, Closure $next): mixed
    {
        $request->attributes->set('edge', EdgeRouteHealthTest::$edge->refresh());

        return $next($request);
    }
}
