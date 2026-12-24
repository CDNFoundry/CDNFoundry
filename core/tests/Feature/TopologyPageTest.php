<?php

namespace Tests\Feature;

use App\Filament\Admin\Pages\Topology;
use App\Models\Edge;
use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use Livewire\Livewire;
use Tests\TestCase;

class TopologyPageTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Http::fake();
        Cache::flush();
    }

    public function test_only_administrators_open_the_topology_page(): void
    {
        $this->get('/admin/topology')->assertRedirect();
        $this->actingAs(User::factory()->create())->get('/admin/topology')->assertForbidden();
        $this->actingAs(User::factory()->admin()->create())->get('/admin/topology')->assertOk()->assertSee('Platform topology');
    }

    public function test_the_page_draws_each_pop_with_its_state_word_and_a_link_to_its_page(): void
    {
        $edge = Edge::query()->create(['name' => 'pop-fresh', 'country_code' => 'SG', 'continent_code' => 'AS', 'region' => 'as', 'agent_version' => 'v2.11.0', 'last_heartbeat_at' => now()]);
        Edge::query()->create(['name' => 'pop-silent', 'country_code' => 'SG', 'continent_code' => 'AS', 'region' => 'as', 'last_heartbeat_at' => now()->subDay()]);

        $this->actingAs(User::factory()->admin()->create())->get('/admin/topology')->assertOk()
            ->assertSee('pop-fresh, edge, Healthy')->assertSee('pop-silent, edge, Failed')
            ->assertSee('data-activity="live"', false)->assertSee('data-activity="failed"', false)

            ->assertSee('edges\\\\\\/'.$edge->getRouteKey(), false);
    }

    public function test_the_poll_returns_state_by_id_without_rendering_the_page(): void
    {
        Edge::query()->create(['name' => 'pop-fresh', 'country_code' => 'SG', 'continent_code' => 'AS', 'last_heartbeat_at' => now()]);
        $this->actingAs(User::factory()->admin()->create());

        $component = Livewire::test(Topology::class);
        $state = $component->instance()->liveState();

        $this->assertSame('healthy', collect($state['nodes'])->first(fn (string $status, string $id): bool => str_starts_with($id, 'edge:')));
        $this->assertArrayHasKey('heartbeat:control:self>'.collect($state['nodes'])->keys()->first(fn (string $id): bool => str_starts_with($id, 'edge:')), $state['links']);
        $this->assertSame(32, strlen($state['ids']));
    }

    public function test_the_page_loads_while_clickhouse_and_vector_are_down(): void
    {
        Http::fake(fn () => throw new ConnectionException('down'));

        $this->actingAs(User::factory()->admin()->create())->get('/admin/topology')->assertOk()->assertSee('ClickHouse, telemetry, Failed');
    }
}
