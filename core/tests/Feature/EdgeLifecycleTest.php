<?php

namespace Tests\Feature;

use App\Actions\EvaluateEndpointPublication;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

/** The control plane half of a Fleet node change: what Fleet reads before each step, and the routing changes it asks for. */
class EdgeLifecycleTest extends TestCase
{
    use RefreshDatabase;

    public function test_a_pop_enrolled_withdrawn_is_planned_but_not_published_until_released(): void
    {
        Queue::fake();
        $pool = $this->geoPool();
        [$serving] = $this->endpoint($pool, 'serving', '198.51.100.11');
        EvaluateEndpointPublication::execute();

        $this->assertSame(0, Artisan::call('cdnf:edges:enroll', ['name' => 'new-pop', '--country' => 'DE', '--continent' => 'EU', '--ipv4' => '8.8.4.4', '--withdrawn' => true]));
        $enrolled = json_decode(trim(Artisan::output()), true, flags: JSON_THROW_ON_ERROR);
        $this->assertDatabaseHas('edge_pool_endpoints', ['id' => $enrolled['endpoint_id'], 'withdrawn' => true]);

        $status = $this->lifecycle('status', 'new-pop');
        $this->assertTrue($status['ok']);
        $this->assertSame([['pool' => $pool->name, 'anycast' => false, 'withdrawn' => true, 'published' => false, 'reason' => 'withdrawn', 'other_published' => 1]], $status['endpoints']);
        $this->assertFalse($status['heartbeat_fresh']);

        $released = $this->lifecycle('release', 'new-pop');
        $this->assertSame(1, $released['released_endpoints']);
        $endpoint = EdgePoolEndpoint::query()->findOrFail($enrolled['endpoint_id']);
        $this->assertFalse($endpoint->withdrawn);
        $this->assertSame(2, $endpoint->revision, 'a new revision makes the gateway bind the address before DNS publishes it');
        $this->assertFalse($endpoint->dns_published, 'an endpoint the gateway has not acknowledged stays unpublished');
        $this->assertTrue($serving->fresh()->dns_published);
        $this->assertDatabaseHas('audit_logs', ['action' => 'edge.pool_endpoint_updated']);
    }

    public function test_drain_refuses_the_last_published_pop_of_a_pool_and_removes_any_other(): void
    {
        Queue::fake();
        $pool = $this->geoPool();
        [$first] = $this->endpoint($pool, 'first', '198.51.100.21');
        EvaluateEndpointPublication::execute();

        $refused = $this->lifecycle('drain', 'first', 1);
        $this->assertSame('last_published_endpoint', $refused['error']);
        $this->assertFalse($first->edge->fresh()->drained);

        [$second] = $this->endpoint($pool, 'second', '198.51.100.22');
        EvaluateEndpointPublication::execute();
        $drained = $this->lifecycle('drain', 'first');
        $this->assertTrue($drained['drained']);
        $this->assertTrue($first->edge->fresh()->drained);
        $this->assertFalse($first->fresh()->dns_published, 'publication is decided at once, not at the next heartbeat');
        $this->assertTrue($second->fresh()->dns_published);
        $this->assertSame(1, $drained['status']['endpoints'][0]['other_published']);
        $this->assertDatabaseHas('audit_logs', ['action' => 'edge.drain']);

        $this->assertTrue($this->lifecycle('drain', 'first')['ok'], 'draining again is allowed');
        $this->lifecycle('undrain', 'first');
        $this->assertTrue($first->fresh()->dns_published);
    }

    public function test_retire_needs_a_drained_pop_deletes_it_and_is_repeatable(): void
    {
        Queue::fake();
        $pool = $this->geoPool();
        [$first] = $this->endpoint($pool, 'first', '198.51.100.31');
        $this->endpoint($pool, 'second', '198.51.100.32');
        EvaluateEndpointPublication::execute();

        $this->assertSame('not_drained', $this->lifecycle('retire', 'first', 1)['error']);
        $this->lifecycle('drain', 'first');
        $this->assertTrue($this->lifecycle('retire', 'first')['retired']);
        $this->assertNull(Edge::withHubs()->find($first->edge_id));
        $this->assertDatabaseMissing('edge_pool_endpoints', ['id' => $first->id]);
        $this->assertTrue($this->lifecycle('retire', 'first')['already_absent']);
        $this->assertDatabaseHas('audit_logs', ['action' => 'edge.deleted']);
    }

    public function test_a_hub_reports_its_change_log_position_and_retires_without_a_drain(): void
    {
        Queue::fake();
        $this->assertSame(0, Artisan::call('cdnf:edges:enroll', ['name' => 'hub-1', '--country' => 'DE', '--continent' => 'EU', '--hub' => true]));
        Edge::withHubs()->where('name', 'hub-1')->update(['change_log_verified_sequence' => 7]);

        $status = $this->lifecycle('status', 'hub-1');
        $this->assertSame(Edge::KIND_HUB, $status['kind']);
        $this->assertSame(7, $status['change_log']['verified_sequence']);
        $this->assertSame([], $status['endpoints']);
        $this->assertSame('hub_has_no_endpoint', $this->lifecycle('release', 'hub-1', 1)['error']);
        $this->assertTrue($this->lifecycle('retire', 'hub-1')['retired']);
        $this->assertSame(0, Edge::withHubs()->count());
    }

    public function test_unknown_names_and_actions_are_refused_with_a_code(): void
    {
        $this->assertSame('edge_not_found', $this->lifecycle('status', 'missing', 1)['error']);
        $this->assertSame('unknown_action', $this->lifecycle('delete', 'missing', 1)['error']);
    }

    /** @return array<string, mixed> */
    private function lifecycle(string $action, string $name, int $exit = 0): array
    {
        $this->assertSame($exit, Artisan::call('cdnf:edges:lifecycle', ['action' => $action, 'name' => $name]));

        return json_decode(trim(Artisan::output()), true, flags: JSON_THROW_ON_ERROR);
    }

    private function geoPool(): EdgePool
    {
        $pool = EdgePool::query()->where('kind', 'shared')->firstOrFail();
        $pool->update(['routing_mode' => 'geo_unicast']);

        return $pool->refresh();
    }

    /** @return array{0: EdgePoolEndpoint} */
    private function endpoint(EdgePool $pool, string $name, string $address): array
    {
        $edge = Edge::query()->create([
            'name' => $name, 'country_code' => 'DE', 'continent_code' => 'EU',
            'enabled' => true, 'drained' => false, 'registered_at' => now(), 'last_heartbeat_at' => now(), 'capacity' => ['listener_ready' => true],
        ]);
        $edge->cells()->create(['slot' => 1, 'name' => 'cell-01', 'edge_pool_id' => $pool->id, 'status' => 'ready']);
        $endpoint = $pool->endpoints()->create(['edge_id' => $edge->id, 'ipv4' => $address, 'gateway_state' => 'ready', 'revision' => 1, 'gateway_revision' => 1]);

        return [$endpoint->load('edge')];
    }
}
