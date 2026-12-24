<?php

namespace Tests\Feature;

use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\Operation;
use App\Models\User;
use App\Support\Audit\AuditChain;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

class DevelopmentDemoTest extends TestCase
{
    use RefreshDatabase;

    protected function tearDown(): void
    {
        $this->app['env'] = 'testing';
        parent::tearDown();
    }

    public function test_it_refuses_any_environment_but_local(): void
    {
        $this->artisan('cdnf:development:demo')->expectsOutput('Demo items require APP_ENV=local.')->assertFailed();
        $this->assertDatabaseCount('domains', 0);
    }

    public function test_it_creates_many_items_that_start_no_work_and_take_no_part_in_serving(): void
    {
        Queue::fake();
        $this->app['env'] = 'local';
        $user = User::factory()->create();
        $this->artisan('cdnf:development:demo', ['--domains' => 40, '--user-id' => $user->id])->assertSuccessful();

        $this->assertSame(40, Domain::query()->count());
        $this->assertSame(13, $user->domains()->count());
        $this->assertSame(24, Edge::query()->count());
        $this->assertSame(32, Edge::withHubs()->count());
        // A revoked identity is what keeps a PoP out of placement, purges, and tasks.
        $this->assertSame(0, Edge::withHubs()->whereNull('identity_revoked_at')->count());
        $this->assertSame(0, Domain::query()->where('tls_mode', '!=', 'disabled')->count());
        $this->assertSame(0, Domain::query()->where(fn ($query) => $query->whereNull('ns_check_next_at')->orWhere('ns_check_next_at', '<', now()->addYear()))->count());
        $this->assertDatabaseCount('domain_edge_placements', 0);
        $this->assertSame(0, Operation::query()->whereIn('status', ['pending', 'running'])->count());
        Queue::assertNothingPushed();
        foreach (['dns_records', 'security_rules', 'request_rules', 'security_events', 'usage_rollups', 'audit_logs', 'client_reputation'] as $table) {
            $this->assertGreaterThan(30, DB::table($table)->count(), $table);
        }
    }

    public function test_it_can_be_repeated_and_removes_only_its_own_items(): void
    {
        $this->app['env'] = 'local';
        $user = User::factory()->create(['email' => 'keep@example.test']);
        $kept = Domain::query()->create(['name' => 'keep.example', 'display_name' => 'Development demo lookalike']);
        $edge = Edge::query()->create(['name' => 'demo-real-host', 'country_code' => 'SG', 'continent_code' => 'AS']);
        $pools = EdgePool::query()->count();
        $tables = ['domains', 'users', 'edges', 'edge_cells', 'edge_pools', 'dns_records', 'operations', 'usage_rollups', 'platform_rulesets', 'notification_channels', 'client_reputation', 'security_events'];
        $before = array_map(fn (string $table): int => DB::table($table)->count(), array_combine($tables, $tables));

        foreach ([20, 10] as $count) {
            $this->artisan('cdnf:development:demo', ['--domains' => $count])->assertSuccessful();
            $this->assertSame($count + 1, Domain::query()->count());
        }
        $this->artisan('cdnf:development:demo', ['--remove' => true])->assertSuccessful();

        $this->assertSame($before, array_map(fn (string $table): int => DB::table($table)->count(), array_combine($tables, $tables)));
        $this->assertNotNull($kept->fresh());
        $this->assertNotNull($edge->fresh());
        $this->assertNotNull($user->fresh());
        $this->assertSame($pools, EdgePool::query()->count());
        // The audit trail is never edited, so demo entries stay and the chain still holds.
        AuditChain::sealAll();
        $this->assertGreaterThan(30, DB::table('audit_logs')->count());
        $this->assertNull(AuditChain::verify(fromStart: true));
    }

    public function test_the_heartbeat_keeps_only_reporting_demo_pops_current(): void
    {
        $this->app['env'] = 'local';
        $this->artisan('cdnf:development:demo', ['--domains' => 10])->assertSuccessful();
        $real = Edge::query()->create(['name' => 'real-host', 'country_code' => 'SG', 'continent_code' => 'AS', 'last_heartbeat_at' => now()]);
        $this->travel(2)->hours();
        $this->artisan('cdnf:development:demo', ['--heartbeat' => true])->assertSuccessful();

        $this->assertSame(29, Edge::withHubs()->where('last_heartbeat_at', '>=', now()->subMinute())->count());
        $this->assertTrue($real->fresh()->last_heartbeat_at->lt(now()->subHour()));
    }

    public function test_an_amount_out_of_range_changes_nothing(): void
    {
        $this->app['env'] = 'local';
        $this->artisan('cdnf:development:demo', ['--domains' => 5000])->assertFailed();
        $this->assertDatabaseCount('domains', 0);
    }
}
