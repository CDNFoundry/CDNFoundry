<?php

namespace Tests\Feature;

use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgeArtifact;
use App\Models\EdgePool;
use App\Models\EdgeRevision;
use App\Models\OriginPool;
use App\Models\User;
use App\Support\OriginPoolData;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Str;
use Illuminate\Testing\TestResponse;
use Tests\TestCase;

class OriginPoolTest extends TestCase
{
    use RefreshDatabase;

    public function test_a_platform_that_turned_the_switch_off_refuses_new_pools(): void
    {
        $this->turnOff('load_balancing.enabled');
        [$owner, $domain] = $this->proxiedRecord();

        $this->assertFalse(app(PlatformSettings::class)->get('load_balancing', 'enabled'));
        $this->actingAs($owner)->postJson("/api/domains/{$domain->id}/origin-pools", $this->pool())
            ->assertConflict()->assertJsonPath('code', 'load_balancing_unavailable');
        $this->actingAs($owner)->getJson("/api/domains/{$domain->id}/origin-pools")->assertOk()->assertJsonPath('available', false);
        $this->assertSame(0, $domain->originPools()->count());
    }

    public function test_every_origin_of_a_pool_is_validated_including_the_destination(): void
    {
        $this->turnOn();
        [$owner, $domain] = $this->proxiedRecord();
        $url = "/api/domains/{$domain->id}/origin-pools";

        $this->actingAs($owner)->postJson($url, $this->pool(['8.8.8.8', '127.0.0.1', '169.254.169.254', '::1']))
            ->assertUnprocessable()->assertJsonValidationErrors(['origins.1.host', 'origins.2.host', 'origins.3.host']);
        $this->actingAs($owner)->postJson($url, $this->pool(['8.8.8.8', '8.8.8.8']))
            ->assertUnprocessable()->assertJsonValidationErrors('origins.1.host');
        $many = array_map(fn (int $n): string => "8.8.8.$n", range(1, OriginPoolData::MAX_ORIGINS_PER_POOL + 1));
        $this->actingAs($owner)->postJson($url, $this->pool($many))->assertUnprocessable()->assertJsonValidationErrors('origins');
        $pool = $this->pool();
        $pool['origins'][0]['weight'] = 0;
        $this->actingAs($owner)->postJson($url, $pool)->assertUnprocessable()->assertJsonValidationErrors('origins.0.weight');
        $pool = $this->pool();
        $pool['origins'][0]['enabled'] = false;
        $pool['origins'][1]['enabled'] = false;
        $this->actingAs($owner)->postJson($url, $pool)->assertUnprocessable()->assertJsonValidationErrors('origins');
        $this->assertSame(0, $domain->originPools()->count());
    }

    public function test_a_pool_is_managed_only_by_users_of_its_domain_and_limited_per_domain(): void
    {
        Queue::fake();
        $this->turnOn();
        [$owner, $domain, $record] = $this->proxiedRecord();
        $url = "/api/domains/{$domain->id}/origin-pools";
        $id = $this->actingAs($owner)->postJson($url, $this->pool())->assertCreated()->json('data.id');

        $other = User::factory()->create();
        $this->actingAs($other)->getJson($url)->assertNotFound();
        $this->actingAs($other)->deleteJson("$url/$id")->assertNotFound();
        [$second, $secondDomain, $secondRecord] = $this->proxiedRecord();
        $this->actingAs($second)->getJson("/api/domains/{$secondDomain->id}/origin-pools/$id")->assertNotFound();
        $this->actingAs($second)->putJson("/api/domains/{$secondDomain->id}/dns/records/{$secondRecord->id}/load-balancing", ['pools' => [$id]])
            ->assertUnprocessable()->assertJsonValidationErrors('pools');
        $this->actingAs($owner)->putJson("/api/domains/{$domain->id}/dns/records/{$secondRecord->id}/load-balancing", ['pools' => [$id]])->assertNotFound();

        $this->actingAs($owner)->postJson($url, $this->pool())->assertConflict();
        for ($n = 2; $n <= OriginPoolData::MAX_POOLS_PER_DOMAIN; $n++) {
            $this->actingAs($owner)->postJson($url, [...$this->pool(), 'name' => "pool-$n"])->assertCreated();
        }
        $this->actingAs($owner)->postJson($url, [...$this->pool(), 'name' => 'one-more'])->assertConflict();
    }

    public function test_assigning_pools_is_idempotent_reaches_the_edge_and_goes_back(): void
    {
        Queue::fake();
        $this->turnOn();
        [$owner, $domain, $record] = $this->proxiedRecord();
        $pools = "/api/domains/{$domain->id}/origin-pools";
        $url = "/api/domains/{$domain->id}/dns/records/{$record->id}/load-balancing";
        $id = $this->actingAs($owner)->postJson($pools, $this->pool(['8.8.8.8', '2001:4860:4860::8888']))->assertCreated()->json('data.id');
        $this->assertSame(1, $domain->refresh()->revision, 'A pool that no record uses does not reach the edge.');

        $headers = ['Idempotency-Key' => (string) Str::uuid()];
        $this->actingAs($owner)->withHeaders($headers)->putJson($url, ['pools' => [$id]])->assertAccepted();
        $this->actingAs($owner)->withHeaders($headers)->putJson($url, ['pools' => [$id]])->assertAccepted();
        $this->assertSame(2, $domain->refresh()->revision);
        $this->actingAs($owner)->withHeaders($headers)->putJson($url, ['pools' => [$id + 1]])->assertConflict();
        $this->actingAs($owner)->deleteJson("$pools/$id")->assertConflict();

        $compiled = $this->compiled($domain);
        $this->assertSame('8.8.8.8', $compiled['origin']['host'], 'The record keeps its own origin.');
        $this->assertSame(['8.8.8.8', '2001:4860:4860::8888'], array_column($compiled['load_balancing']['pools'][0]['origins'], 'host'));
        $this->assertSame([3, 1], array_column($compiled['load_balancing']['pools'][0]['origins'], 'weight'));

        $this->turnOn(false);
        $domain->refresh()->increment('revision');
        $this->assertArrayNotHasKey('load_balancing', $this->compiled($domain));
        // Going back works with the switch off.
        $this->flushHeaders();
        $this->actingAs($owner)->deleteJson($url)->assertAccepted();
        $this->assertNull($record->refresh()->load_balancing);
        $this->actingAs($owner)->deleteJson("$pools/$id")->assertNoContent();
    }

    public function test_countries_and_continents_name_one_of_the_chosen_pools(): void
    {
        Queue::fake();
        $this->turnOn();
        [$owner, $domain, $record] = $this->proxiedRecord();
        $pools = "/api/domains/{$domain->id}/origin-pools";
        $url = "/api/domains/{$domain->id}/dns/records/{$record->id}/load-balancing";
        $main = $this->actingAs($owner)->postJson($pools, $this->pool())->json('data.id');
        $asia = $this->actingAs($owner)->postJson($pools, [...$this->pool(['9.9.9.9']), 'name' => 'asia'])->json('data.id');

        $this->actingAs($owner)->putJson($url, ['pools' => [$main], 'countries' => ['SG' => $asia]])->assertUnprocessable()->assertJsonValidationErrors('countries.SG');
        $this->actingAs($owner)->putJson($url, ['pools' => [$main, $asia], 'countries' => ['QQ' => $asia]])->assertUnprocessable()->assertJsonValidationErrors('countries');
        $this->actingAs($owner)->putJson($url, ['pools' => [$main, $asia], 'continents' => ['XX' => $asia]])->assertUnprocessable()->assertJsonValidationErrors('continents');
        $this->actingAs($owner)->putJson($url, ['pools' => [$main, $asia], 'countries' => ['sg' => $asia], 'continents' => ['EU' => $main]])->assertAccepted();

        $compiled = $this->compiled($domain)['load_balancing'];
        $this->assertSame([$main, $asia], array_column($compiled['pools'], 'id'));
        $this->assertSame(['SG' => $asia], $compiled['countries']);
        $this->assertSame(['EU' => $main], $compiled['continents']);
    }

    public function test_a_health_check_is_bounded_and_compiled_with_its_pool(): void
    {
        Queue::fake();
        $this->turnOn();
        [$owner, $domain, $record] = $this->proxiedRecord();
        $url = "/api/domains/{$domain->id}/origin-pools";
        $check = ['path' => '/healthz', 'interval_seconds' => 30, 'failure_threshold' => 3, 'recovery_threshold' => 2, 'hold_down_seconds' => 30];

        foreach ([['path' => "/a\r\nHost: evil"], ['path' => 'healthz'], ['interval_seconds' => 9], ['failure_threshold' => 0], ['hold_down_seconds' => 3601]] as $bad) {
            $this->actingAs($owner)->postJson($url, [...$this->pool(), 'health_check' => [...$check, ...$bad]])
                ->assertUnprocessable()->assertJsonValidationErrors('health_check.'.array_key_first($bad));
        }
        $id = $this->actingAs($owner)->postJson($url, [...$this->pool(), 'health_check' => $check])->assertCreated()->json('data.id');
        $record->update(['load_balancing' => ['pools' => [$id]]]);

        $this->assertSame($check, $this->compiled($domain)['load_balancing']['pools'][0]['health_check']);

        $this->actingAs($owner)->putJson("$url/$id", [...$this->pool(), 'steering' => 'latency'])->assertUnprocessable()->assertJsonValidationErrors('health_check');
        $this->actingAs($owner)->putJson("$url/$id", [...$this->pool(), 'steering' => 'latency', 'health_check' => $check])->assertAccepted();
        $this->actingAs($owner)->putJson("/api/domains/{$domain->id}/dns/records/{$record->id}/load-balancing", ['pools' => [$id], 'affinity' => true])->assertAccepted();
        $compiled = $this->compiled($domain)['load_balancing'];
        $this->assertSame('latency', $compiled['pools'][0]['steering']);
        $this->assertTrue($compiled['affinity']);
    }

    public function test_a_record_that_stops_being_proxied_loses_its_pools(): void
    {
        Queue::fake();
        $this->turnOn();
        [$owner, $domain, $record] = $this->proxiedRecord();
        $id = $this->actingAs($owner)->postJson("/api/domains/{$domain->id}/origin-pools", $this->pool())->json('data.id');
        $record->update(['load_balancing' => ['pools' => [$id]]]);

        $record->update(['mode' => 'dns_only', 'origin' => null]);

        $this->assertNull($record->refresh()->load_balancing);
    }

    public function test_a_rollback_restores_the_choice_of_pools_that_the_revision_served(): void
    {
        Queue::fake();
        $this->turnOn();
        [$owner, $domain, $record] = $this->proxiedRecord();
        $url = "/api/domains/{$domain->id}/dns/records/{$record->id}/load-balancing";
        $main = $this->actingAs($owner)->postJson("/api/domains/{$domain->id}/origin-pools", $this->pool())->json('data.id');
        $asia = $this->actingAs($owner)->postJson("/api/domains/{$domain->id}/origin-pools", [...$this->pool(['9.9.9.9']), 'name' => 'asia'])->json('data.id');
        $plain = $this->retained($domain);
        $choice = ['pools' => [$main, $asia], 'countries' => ['SG' => $asia], 'affinity' => true];
        $record->update(['load_balancing' => $choice]);
        $pooled = $this->retained($domain);

        $this->rollBack($owner, $domain, $plain)->assertAccepted();
        $this->assertNull($record->refresh()->load_balancing);

        $this->rollBack($owner, $domain, $pooled)->assertAccepted();
        $this->assertEquals($choice, $record->refresh()->load_balancing);

        // A pool left out of the snapshot because none of its origins was enabled is still named by its country.
        OriginPool::query()->findOrFail($asia)->origins()->update(['enabled' => false]);
        $partial = $this->retained($domain);
        $record->update(['load_balancing' => null]);
        $this->rollBack($owner, $domain, $partial)->assertAccepted();
        $this->assertEquals($choice, $record->refresh()->load_balancing);
    }

    public function test_a_rollback_is_refused_when_its_pools_cannot_be_restored(): void
    {
        Queue::fake();
        $this->turnOn();
        [$owner, $domain, $record] = $this->proxiedRecord();
        $id = $this->actingAs($owner)->postJson("/api/domains/{$domain->id}/origin-pools", $this->pool())->json('data.id');
        $record->update(['load_balancing' => ['pools' => [$id]]]);
        $pooled = $this->retained($domain);

        $this->turnOn(false);
        $record->update(['load_balancing' => null]);
        $revision = $domain->refresh()->revision;
        $this->rollBack($owner, $domain, $pooled)->assertConflict();
        $this->assertNull($record->refresh()->load_balancing);

        $this->turnOn();
        OriginPool::query()->findOrFail($id)->delete();
        $this->rollBack($owner, $domain, $pooled)->assertConflict();
        $this->assertNull($record->refresh()->load_balancing);
        $this->assertSame($revision, $domain->refresh()->revision, 'A refused rollback changes nothing.');
    }

    /** Compiles the domain and keeps the result as a validated revision, as a deployment would. */
    private function retained(Domain $domain): int
    {
        $domain->refresh()->increment('revision');
        $this->compiled($domain);
        EdgeRevision::query()->where('domain_id', $domain->id)->where('revision', $domain->revision)->update(['status' => 'validated']);
        $revision = $domain->revision;
        $domain->increment('revision');

        return $revision;
    }

    private function rollBack(User $owner, Domain $domain, int $revision): TestResponse
    {
        $this->flushHeaders();

        return $this->actingAs($owner)->postJson("/api/domains/{$domain->id}/rollback", ['revision' => $revision]);
    }

    private function turnOn(bool $enabled = true): void
    {
        app(PlatformSettings::class)->update('load_balancing', ['enabled' => $enabled]);
    }

    /** @return array<string, mixed> */
    private function compiled(Domain $domain): array
    {
        $edge = Edge::query()->firstOrCreate(['name' => 'pool-edge'], ['country_code' => 'SG', 'continent_code' => 'AS']);
        $pool = EdgePool::query()->where('kind', 'shared')->firstOrFail();
        if ($edge->cells()->count() === 0) {
            $edge->cells()->create(['slot' => 1, 'edge_pool_id' => $pool->id, 'status' => 'assigned']);
            $pool->endpoints()->create(['edge_id' => $edge->id, 'ipv4' => '1.0.0.1']);
        }
        $domain->edgePlacement()->firstOrCreate([], ['target_pool_id' => $pool->id, 'desired_revision' => $domain->revision, 'state' => 'deploying']);
        $domain->update(['lifecycle_state' => 'active']);
        (new ReconcileEdgeDomain($domain->id))->handle();

        return EdgeArtifact::query()->where('edge_id', $edge->id)->where('domain_id', $domain->id)->latest('sequence')->firstOrFail()->payload['hostnames'][0];
    }

    private function proxiedRecord(): array
    {
        $owner = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'pools-'.uniqid().'.example', 'display_name' => 'Pools', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $domain->users()->attach($owner);
        $record = $domain->dnsRecords()->create([
            'type' => 'A', 'name' => 'www.'.$domain->name, 'content' => '8.8.8.8',
            'content_hash' => hash('sha256', '8.8.8.8'), 'ttl' => 60, 'mode' => 'proxied', 'origin' => $this->origin('8.8.8.8'),
        ]);

        return [$owner, $domain, $record];
    }

    /** @param  list<string>  $hosts */
    private function pool(array $hosts = ['8.8.8.8', '1.1.1.1']): array
    {
        return ['name' => 'primary', 'origins' => array_map(fn (string $host, int $index): array => [...$this->origin($host), 'weight' => $index === 0 ? 3 : 1], $hosts, array_keys($hosts))];
    }

    private function origin(string $host): array
    {
        return [
            'host' => $host, 'port' => 80, 'scheme' => 'http', 'host_header' => 'origin.example', 'sni' => null, 'verify_tls' => false,
            'connect_timeout_ms' => 500, 'response_timeout_ms' => 1000, 'retry_count' => 0, 'websocket' => false,
        ];
    }
}
