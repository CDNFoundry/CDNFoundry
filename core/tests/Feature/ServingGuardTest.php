<?php

namespace Tests\Feature;

use App\Models\AuditLog;
use App\Models\DnsCluster;
use App\Models\EarlierValue;
use App\Models\EdgePool;
use App\Models\User;
use App\Support\ServingGuard;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\Queue;
use Tests\Support\BuildsServingEdges;
use Tests\TestCase;

/** An operator change may not remove the last thing that serves domains unless the object's name is typed. */
class ServingGuardTest extends TestCase
{
    use BuildsServingEdges, RefreshDatabase;

    private User $admin;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->admin = User::factory()->admin()->create();
        $this->pool = $this->sharedPool();
    }

    public function test_three_edges_serve_and_the_third_drain_is_refused_until_the_name_is_typed(): void
    {
        [$first, $second, $third] = [$this->pop('pop-1', 1), $this->pop('pop-2', 2), $this->pop('pop-3', 3)];
        $this->domain('example.com');
        $this->actingAs($this->admin);

        $this->postJson("/api/admin/edges/{$first->edge_id}/drain")->assertOk();
        $this->postJson("/api/admin/edges/{$second->edge_id}/drain")->assertOk();
        $this->postJson("/api/admin/edges/{$third->edge_id}/drain")->assertStatus(409)
            ->assertJsonPath('code', 'last_serving_path')
            ->assertJsonPath('details.domains', 1)
            ->assertJsonPath('details.confirm_name', 'pop-3')
            ->assertJsonPath('details.pools.0.families', ['IPv4', 'IPv6']);
        $this->postJson("/api/admin/edges/{$third->edge_id}/disable", ['confirm_name' => 'pop-1'])->assertStatus(409);
        $this->assertFalse($third->edge->fresh()->drained);
        $this->assertTrue($third->edge->fresh()->enabled);
        $this->assertDatabaseMissing('audit_logs', ['action' => 'platform.safeguard_overridden']);

        $this->postJson("/api/admin/edges/{$third->edge_id}/drain", ['confirm_name' => 'pop-3'])->assertOk();
        $this->assertTrue($third->edge->fresh()->drained);
        $override = AuditLog::query()->where('action', 'platform.safeguard_overridden')->sole();
        $this->assertSame(1, $override->metadata['domains']);
        $this->assertSame($this->admin->id, $override->actor_id);
    }

    public function test_a_change_that_leaves_something_serving_needs_nothing_extra(): void
    {
        [$sick] = [$this->pop('pop-1', 1), $this->pop('pop-2', 2)];
        $this->domain('example.com');
        $this->actingAs($this->admin);

        $impact = ServingGuard::impact(['edges' => [$sick->edge_id => ['drained' => true]]]);
        $this->assertFalse($impact->refused());
        $this->assertSame(1, $impact->reaches);
        $this->assertSame([$this->pool->name => 1], $impact->remaining);
        $this->postJson("/api/admin/edges/{$sick->edge_id}/drain")->assertOk();
        $this->assertTrue($sick->edge->fresh()->drained);
    }

    public function test_every_other_way_of_removing_the_last_path_is_refused(): void
    {
        $only = $this->pop('pop-1', 1);
        $this->domain('example.com');
        $this->actingAs($this->admin);
        $cell = $only->edge->cells()->firstOrFail();
        $requests = [
            ['patchJson', "/api/admin/edge-pools/{$this->pool->id}/endpoints/{$only->id}", ['withdrawn' => true], 'pop-1'],
            ['postJson', "/api/admin/edge-pools/{$this->pool->id}/withdraw", [], $this->pool->name],
            ['postJson', "/api/admin/edge-pools/{$this->pool->id}/maintenance", ['duration_minutes' => 5], $this->pool->name],
            ['postJson', "/api/admin/edge-cells/{$cell->id}/drain", [], $cell->name],
        ];
        foreach ($requests as [$method, $uri, $body, $name]) {
            $this->{$method}($uri, $body)->assertStatus(409)->assertJsonPath('code', 'last_serving_path')->assertJsonPath('details.confirm_name', $name);
        }
        $this->assertFalse($only->fresh()->withdrawn);
        $this->assertFalse($this->pool->fresh()->withdrawn);
        $this->assertFalse($cell->fresh()->drained);
        $this->assertDatabaseCount('emergency_modes', 0);

        foreach ($requests as [$method, $uri, $body, $name]) {
            if (str_ends_with($uri, '/drain')) {
                $this->{$method}($uri, [...$body, 'confirm_name' => $name])->assertStatus(202);
            }
        }
        $this->assertTrue($cell->fresh()->drained);
    }

    public function test_the_last_ipv6_path_counts_while_ipv4_stays(): void
    {
        $dual = $this->pop('pop-1', 1);
        $this->pop('pop-2', 2, ipv6: false);
        $this->domain('example.com');

        $impact = ServingGuard::impact(['edges' => [$dual->edge_id => ['drained' => true]]]);

        $this->assertTrue($impact->refused());
        $this->assertSame(['IPv6'], $impact->lost[0]['families']);
    }

    public function test_simple_anycast_pools_follow_the_same_rule(): void
    {
        $this->pool->update(['routing_mode' => 'simple_anycast', 'anycast_ipv4' => '198.51.100.80', 'anycast_ipv6' => '2001:db8::80']);
        [$first, $second] = [$this->pop('pop-1', 1), $this->pop('pop-2', 2)];
        $this->domain('example.com');

        $this->assertFalse(ServingGuard::impact(['edges' => [$first->edge_id => ['drained' => true]]])->refused());
        $second->edge->update(['drained' => true]);
        $this->assertTrue(ServingGuard::impact(['edges' => [$first->edge_id => ['drained' => true]]])->refused());
        $this->assertSame(1, Artisan::call('cdnf:edges:lifecycle', ['action' => 'drain', 'name' => 'pop-1']));
        $this->assertStringContainsString('last_published_endpoint', Artisan::output());
    }

    public function test_removing_an_anycast_address_takes_its_family_away_and_needs_the_pool_name(): void
    {
        $this->pool->update(['routing_mode' => 'simple_anycast', 'anycast_ipv4' => '8.8.4.80', 'anycast_ipv6' => '2001:4860:4860::80']);
        $this->pop('pop-1', 1);
        $this->domain('example.com');
        $this->actingAs($this->admin);
        $url = "/api/admin/edge-pools/{$this->pool->id}";

        // Another address is not a loss.
        $this->patchJson($url, ['anycast_ipv6' => '2001:4860:4860::81'])->assertOk();
        $this->patchJson($url, ['anycast_ipv6' => null])->assertStatus(409)->assertJsonPath('code', 'last_serving_path')
            ->assertJsonPath('details.confirm_name', $this->pool->name)->assertJsonPath('details.pools.0.families', ['IPv6']);
        $this->patchJson($url, ['anycast_ipv4' => null])->assertStatus(409)->assertJsonPath('details.pools.0.families', ['IPv4']);
        $this->assertSame('2001:4860:4860::81', $this->pool->fresh()->anycast_ipv6);

        $this->patchJson($url, ['anycast_ipv6' => null, 'confirm_name' => $this->pool->name])->assertOk();
        $this->assertNull($this->pool->fresh()->anycast_ipv6);
        $this->assertDatabaseHas('audit_logs', ['action' => 'platform.safeguard_overridden']);
    }

    public function test_returning_a_pool_to_values_without_an_address_needs_the_pool_name(): void
    {
        $this->pool->update(['routing_mode' => 'simple_anycast', 'anycast_ipv4' => '8.8.4.80']);
        $this->pool->update(['anycast_ipv6' => '2001:4860:4860::80']);
        $this->pop('pop-1', 1);
        $this->domain('example.com');
        $this->actingAs($this->admin);
        $restore = '/api/admin/earlier-values/'.EarlierValue::query()->where('subject', 'pool')->latest('id')->value('id').'/restore';

        $this->postJson($restore)->assertStatus(409)->assertJsonPath('code', 'last_serving_path')->assertJsonPath('details.pools.0.families', ['IPv6']);
        $this->assertSame('2001:4860:4860::80', $this->pool->fresh()->anycast_ipv6);
        $this->postJson($restore, ['confirm_name' => $this->pool->name])->assertSuccessful();
        $this->assertNull($this->pool->fresh()->anycast_ipv6);
    }

    public function test_taking_the_last_participating_cell_out_of_a_pool_needs_the_cell_name(): void
    {
        $only = $this->pop('pop-1', 1);
        // A drained neighbour satisfies the minimum-ready count and serves nothing.
        $only->edge->cells()->create(['slot' => 2, 'name' => 'cell-02', 'edge_pool_id' => $this->pool->id, 'status' => 'ready', 'drained' => true]);
        $this->domain('example.com');
        $this->actingAs($this->admin);
        $cell = $only->edge->cells()->where('slot', 1)->firstOrFail();
        $url = "/api/admin/edge-pools/{$this->pool->id}/cells/{$cell->id}";

        $this->deleteJson($url)->assertStatus(409)->assertJsonPath('code', 'last_serving_path')->assertJsonPath('details.confirm_name', 'cell-01');
        $this->assertSame($this->pool->id, $cell->fresh()->edge_pool_id);
        $this->deleteJson($url, ['confirm_name' => 'cell-01'])->assertNoContent();
        $this->assertNull($cell->fresh()->edge_pool_id);
    }

    public function test_taking_a_cell_out_counts_the_ipv6_path_on_its_own(): void
    {
        $dual = $this->pop('pop-1', 1);
        $this->pop('pop-2', 2, ipv6: false);
        $dual->edge->cells()->create(['slot' => 2, 'name' => 'cell-02', 'edge_pool_id' => $this->pool->id, 'status' => 'ready', 'drained' => true]);
        $this->domain('example.com');
        $this->actingAs($this->admin);
        $cell = $dual->edge->cells()->where('slot', 1)->firstOrFail();

        $this->deleteJson("/api/admin/edge-pools/{$this->pool->id}/cells/{$cell->id}")->assertStatus(409)->assertJsonPath('details.pools.0.families', ['IPv6']);
    }

    public function test_a_pool_nothing_uses_can_be_withdrawn(): void
    {
        $this->pop('pop-1', 1);
        $spare = EdgePool::query()->create(['name' => 'spare', 'kind' => 'reserved', 'enabled' => true]);
        $this->pop('pop-2', 2, pool: $spare);
        $this->domain('example.com');
        $this->actingAs($this->admin);

        $this->postJson("/api/admin/edge-pools/{$spare->id}/withdraw")->assertStatus(202);
    }

    public function test_the_only_enabled_dns_primary_needs_its_name_to_be_disabled(): void
    {
        $cluster = DnsCluster::query()->create([
            'name' => 'primary', 'location' => 'Frankfurt', 'api_url' => 'http://pdns.test:8081', 'api_key' => 'secret-api-key',
            'transfer_endpoint' => '192.0.2.10:5300', 'nameservers' => [], 'enabled' => true,
        ]);
        $this->domain('example.com');
        $this->actingAs($this->admin);

        $this->postJson("/api/admin/dns/clusters/{$cluster->id}/disable")->assertStatus(409)
            ->assertJsonPath('code', 'last_dns_primary')->assertJsonPath('details.domains', 1);
        $this->assertTrue($cluster->fresh()->enabled);
        $this->postJson("/api/admin/dns/clusters/{$cluster->id}/disable", ['confirm_name' => 'primary'])->assertOk();
        $this->assertFalse($cluster->fresh()->enabled);
    }

    public function test_a_domain_user_cannot_override(): void
    {
        $only = $this->pop('pop-1', 1);
        $this->actingAs(User::factory()->create());

        $this->postJson("/api/admin/edges/{$only->edge_id}/drain", ['confirm_name' => 'pop-1'])->assertForbidden();
        $this->assertFalse($only->edge->fresh()->drained);
    }
}
