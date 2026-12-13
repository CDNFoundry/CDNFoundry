<?php

namespace Tests\Feature;

use App\Filament\Admin\Widgets\EdgeHealthTable;
use App\Http\Controllers\EdgeAgentController;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgeArtifact;
use App\Models\EdgePool;
use App\Models\User;
use App\Support\SystemHealth;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Tests\TestCase;

/** A PoP that is loading a configuration change keeps serving the previous one; it reads as updating, not degraded. */
class EdgeListenerConvergenceTest extends TestCase
{
    use RefreshDatabase;

    private function edge(array $capacity = ['listener_ready' => true]): Edge
    {
        $edge = Edge::query()->create([
            'name' => 'converging-pop', 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true,
            'registered_at' => now(), 'last_heartbeat_at' => now(), 'active_sequence' => 0, 'capacity' => $capacity,
        ]);
        $pool = EdgePool::query()->create(['name' => 'converging-pool']);
        $edge->cells()->create(['slot' => 1, 'name' => 'cell-01', 'status' => 'ready', 'edge_pool_id' => $pool->id]);

        return $edge;
    }

    private function heartbeat(Edge $edge, bool $listenerReady, bool $gatewayReady = true): void
    {
        $request = Request::create('/edge/v1/heartbeat', 'POST', [
            'agent_version' => '2.6.3', 'listener_ready' => $listenerReady, 'active_sequence' => 0,
            'gateway' => ['ready' => $gatewayReady, 'active_revision' => 0],
            'cells' => [['name' => 'cell-01', 'status' => 'ready', 'capacity' => ['active_connections' => 0]]],
        ]);
        $request->attributes->set('edge', $edge);
        $this->assertSame(200, app(EdgeAgentController::class)->heartbeat($request)->getStatusCode());
    }

    public function test_the_heartbeat_keeps_the_start_of_a_not_ready_spell_and_clears_it_when_ready(): void
    {
        Queue::fake();
        $edge = $this->edge();

        $this->travelTo(now()->startOfMinute());
        $this->heartbeat($edge, false);
        $started = $edge->refresh()->capacity['listener_not_ready_since'];
        $this->assertNotNull($started);

        $this->travel(30)->seconds();
        $this->heartbeat($edge, false);
        $this->assertSame($started, $edge->refresh()->capacity['listener_not_ready_since'], 'A longer spell keeps its start.');
        $this->assertSame('updating', $edge->listenerState());

        $this->heartbeat($edge, true);
        $this->assertNull($edge->refresh()->capacity['listener_not_ready_since']);
        $this->assertSame('ready', $edge->listenerState());
    }

    public function test_the_listener_state_separates_a_change_in_progress_from_a_fault(): void
    {
        $since = fn (int $seconds): string => now()->subSeconds($seconds)->toIso8601String();
        $state = fn (array $capacity): string => (new Edge(['capacity' => $capacity]))->listenerState();

        $this->assertSame('unknown', $state([]));
        $this->assertSame('ready', $state(['listener_ready' => true]));
        $this->assertSame('updating', $state(['listener_ready' => false, 'listener_not_ready_since' => $since(30), 'gateway' => ['ready' => true]]));
        $this->assertSame('not_ready', $state(['listener_ready' => false, 'listener_not_ready_since' => $since(Edge::LISTENER_CONVERGENCE_SECONDS + 5), 'gateway' => ['ready' => true]]),
            'A change that does not load within the window is a fault.');
        $this->assertSame('not_ready', $state(['listener_ready' => false, 'listener_not_ready_since' => $since(5), 'gateway' => ['ready' => false]]),
            'A gateway that is down is never only updating.');
        $this->assertSame('not_ready', $state(['listener_ready' => false, 'gateway' => ['ready' => true]]), 'A report from before the start time was kept.');
    }

    public function test_system_health_and_the_edge_table_show_updating_until_the_window_passes(): void
    {
        Http::fake(['*' => Http::response('Ok.', 200)]);
        $edge = $this->edge(['listener_ready' => false, 'listener_not_ready_since' => now()->subSeconds(20)->toIso8601String(), 'gateway' => ['ready' => true]]);
        $domain = Domain::query()->create(['name' => 'converging.example', 'display_name' => 'Converging', 'lifecycle_state' => 'active', 'revision' => 1]);
        $artifact = EdgeArtifact::query()->create([
            'edge_id' => $edge->id, 'domain_id' => $domain->id, 'revision' => 1, 'kind' => 'domain',
            'checksum' => str_repeat('a', 64), 'signature' => 'aa', 'payload' => [],
        ]);
        DB::table('edge_artifacts')->where('id', $artifact->id)->update(['created_at' => now()->subSeconds(20)]);
        $this->assertGreaterThan($edge->active_sequence, $artifact->refresh()->sequence);
        $admin = User::factory()->admin()->create();

        $components = app(SystemHealth::class)->components();
        $this->assertSame('healthy', $components['edge_listeners']['status']);
        $this->assertSame(1, $components['edge_listeners']['details']['updating']);
        $this->assertSame('healthy', $components['edge_configuration']['status'], 'An artifact issued seconds ago is still loading.');
        Livewire::actingAs($admin)->test(EdgeHealthTable::class, ['pageFilters' => ['range' => '24h', 'compare' => false]])
            ->assertSee('Updating')->assertDontSee('Degraded');

        $this->travel(Edge::LISTENER_CONVERGENCE_SECONDS + 1)->seconds();
        $edge->update(['last_heartbeat_at' => now()]);
        $components = app(SystemHealth::class)->components();
        $this->assertSame('degraded', $components['edge_listeners']['status']);
        $this->assertSame('degraded', $components['edge_configuration']['status']);
        Livewire::actingAs($admin)->test(EdgeHealthTable::class, ['pageFilters' => ['range' => '24h', 'compare' => false]])
            ->assertSee('Degraded')->assertDontSee('Updating');
    }
}
