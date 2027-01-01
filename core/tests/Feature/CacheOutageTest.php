<?php

namespace Tests\Feature;

use App\Models\DnsCluster;
use App\Models\Domain;
use App\Models\User;
use Illuminate\Cache\RateLimiter;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Str;
use Tests\TestCase;

/** The cache holds no record, so the control plane keeps working while its Valkey is gone. */
class CacheOutageTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        // Nothing listens on these ports. The stores are the ones production uses with CACHE_STORE=redis.
        $gone = ['host' => '127.0.0.1', 'port' => 1, 'max_retries' => 0];
        config(['database.redis.client' => 'predis', 'database.redis.cache' => [...config('database.redis.cache'), ...$gone], 'database.redis.default' => [...config('database.redis.default'), ...$gone],
            'cache.default' => 'resilient', 'cache.limiter' => 'limits']);
        $this->app->forgetInstance('redis');
        Cache::clearResolvedInstances();
        $this->app->forgetInstance('cache');
        $this->app->forgetInstance('cache.store');
        // The limiter keeps the limits the providers defined; only its store changes.
        $store = Cache::store('limits');
        (function () use ($store): void {
            $this->cache = $store;
        })->call(app(RateLimiter::class));
    }

    public function test_the_api_and_the_panel_answer_without_the_cache(): void
    {
        $administrator = User::factory()->create(['type' => 'admin']);
        $this->actingAs($administrator);
        foreach (['/api/me', '/api/domains', '/api/admin/edges', '/api/admin/operations', '/api/admin/system/health'] as $path) {
            $this->getJson($path)->assertOk();
        }
        $this->get('/admin/domains')->assertOk();
        $this->get('/health')->assertOk();
    }

    public function test_a_change_that_cannot_be_queued_answers_a_stable_503(): void
    {
        config(['queue.default' => 'redis']);
        $this->app->forgetInstance('queue');
        $this->app->forgetInstance('queue.connection');
        // A saved record is queued only for an enabled DNS cluster, which an installation without DNS settings in its environment lacks.
        DnsCluster::query()->delete();
        DnsCluster::query()->create(['name' => 'dns-1', 'location' => 'x', 'enabled' => true, 'api_url' => 'http://pdns.test', 'api_key' => 'k', 'server_id' => 'localhost',
            'nameservers' => [['hostname' => 'ns1.cdnf.test'], ['hostname' => 'ns2.cdnf.test']], 'capacity_zones' => 1000]);
        $this->actingAs(User::factory()->create(['type' => 'admin']));
        $domain = Domain::query()->create(['name' => 'queue.example.test', 'display_name' => 'Queue', 'lifecycle_state' => 'active', 'revision' => 1, 'nameservers_verified_at' => now()]);

        $this->postJson("/api/domains/{$domain->id}/dns/records", ['type' => 'A', 'name' => 'www', 'content' => '192.0.2.10', 'ttl' => 300], ['Idempotency-Key' => (string) Str::uuid()])
            ->assertStatus(503)->assertHeader('Retry-After')->assertJsonPath('code', 'queue_unavailable');
        $this->assertSame(0, $domain->dnsRecords()->count(), 'nothing is half saved');
    }

    public function test_requests_are_still_limited_and_readiness_names_the_lost_cache(): void
    {
        Cache::put('kept', 'value', 60);
        $this->assertSame('value', Cache::get('kept'), 'a value lives as long as the process');
        $limiter = app(RateLimiter::class);
        $limiter->hit('client');
        $this->assertTrue($limiter->tooManyAttempts('client', 1));

        $this->getJson('/api/ready')->assertStatus(503)->assertJsonPath('checks.redis', 'failed')->assertJsonPath('checks.cache', 'failed');
    }
}
