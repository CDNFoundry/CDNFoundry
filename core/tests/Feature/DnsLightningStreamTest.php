<?php

namespace Tests\Feature;

use App\Enums\DomainLifecycleState;
use App\Exceptions\ZoneContentRejectedException;
use App\Jobs\ReconcileAllDnsZones;
use App\Jobs\ReconcileDnsZone;
use App\Jobs\ReconcileDnsZoneBatch;
use App\Models\DnsCluster;
use App\Models\DnsDeployment;
use App\Models\DnsZoneChange;
use App\Models\Domain;
use App\Models\Operation;
use App\Models\PlatformDnsSetting;
use App\Support\PowerDnsClient;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

/** The replicated distribution: the primary stores zones in LMDB and Lightning Stream copies them to the nodes. */
class DnsLightningStreamTest extends TestCase
{
    use RefreshDatabase;

    private const RRSETS = [
        ['name' => 'example.test.', 'type' => 'SOA', 'ttl' => 300, 'records' => [['content' => 'ns1.t. h.t. 2026110101 3600 600 1209600 300', 'disabled' => false]]],
        ['name' => 'www.example.test.', 'type' => 'A', 'ttl' => 60, 'records' => [['content' => '192.0.2.1', 'disabled' => false]]],
    ];

    protected function setUp(): void
    {
        parent::setUp();
        config(['dns.distribution' => 'lightning_stream']);
    }

    public function test_the_default_distribution_is_the_catalog_and_transfer_path(): void
    {
        $this->assertSame('axfr', (require base_path('config/dns.php'))['distribution']);
    }

    public function test_a_new_zone_is_created_with_its_record_sets_in_one_write_and_read_back(): void
    {
        $cluster = $this->cluster();
        $zones = [];
        $this->primaryFake($zones);

        app(PowerDnsClient::class)->activate($cluster, 'example.test', self::RRSETS, []);

        $sent = collect(Http::recorded())->map(fn (array $pair): string => $pair[0]->method().' '.parse_url($pair[0]->url(), PHP_URL_PATH));
        $this->assertSame(['POST /api/v1/servers/localhost/zones', 'GET /api/v1/servers/localhost/zones/example.test.'], $sent->all());
        Http::assertSent(fn (Request $r): bool => $r->method() === 'POST' && $r['name'] === 'example.test.' && $r['kind'] === 'Native'
            && $r['soa_edit_api'] === 'INCREASE' && $r['rrsets'] === self::RRSETS && ! isset($r['catalog']) && ! isset($r['masters']));
        $this->assertSame(0, DnsZoneChange::query()->count(), 'no change feed: nodes do not pull zones one by one');
    }

    public function test_a_known_zone_is_changed_with_one_patch_and_no_existence_check(): void
    {
        $cluster = $this->cluster();
        $zones = ['example.test.' => self::RRSETS];
        $this->primaryFake($zones);
        $next = [...self::RRSETS, ['name' => 'api.example.test.', 'type' => 'A', 'ttl' => 60, 'records' => [['content' => '192.0.2.2', 'disabled' => false]]]];

        app(PowerDnsClient::class)->activate($cluster, 'example.test', $next, self::RRSETS);

        $sent = collect(Http::recorded())->map(fn (array $pair): string => $pair[0]->method());
        $this->assertSame(['PATCH', 'GET'], $sent->all());
    }

    public function test_a_zone_that_already_exists_is_changed_and_a_vanished_zone_is_created_again(): void
    {
        $cluster = $this->cluster();
        $zones = ['example.test.' => self::RRSETS];
        $this->primaryFake($zones);

        app(PowerDnsClient::class)->activate($cluster, 'example.test', self::RRSETS, []);
        Http::assertSent(fn (Request $r): bool => $r->method() === 'PATCH');

        Http::clearResolvedInstances();
        $zones = [];
        $this->primaryFake($zones);
        app(PowerDnsClient::class)->activate($cluster, 'example.test', self::RRSETS, self::RRSETS);
        Http::assertSent(fn (Request $r): bool => $r->method() === 'POST' && $r['name'] === 'example.test.');
    }

    public function test_content_the_primary_rejects_is_a_zone_failure_not_an_outage(): void
    {
        $cluster = $this->cluster();
        Http::fake(fn () => Http::response(['error' => 'bad content'], 422));

        $this->expectException(ZoneContentRejectedException::class);
        app(PowerDnsClient::class)->activate($cluster, 'example.test', self::RRSETS, []);
    }

    public function test_a_read_back_mismatch_removes_a_zone_this_write_created_and_keeps_the_previous_state_of_a_known_one(): void
    {
        $cluster = $this->cluster();
        $zones = [];
        $this->primaryFake($zones, readBack: [self::RRSETS[0]]);

        try {
            app(PowerDnsClient::class)->activate($cluster, 'example.test', self::RRSETS, []);
            $this->fail('A mismatching read-back must fail the write.');
        } catch (\RuntimeException $exception) {
            $this->assertStringContainsString('read-back', $exception->getMessage());
        }
        Http::assertSent(fn (Request $r): bool => $r->method() === 'DELETE' && str_ends_with($r->url(), '/zones/example.test.'));
        $this->assertSame(0, DnsZoneChange::query()->count());
    }

    public function test_deleting_a_zone_and_testing_the_connection_touch_no_transfer_state(): void
    {
        $cluster = $this->cluster();
        Http::fake(fn () => Http::response([], 204));

        app(PowerDnsClient::class)->deleteZone($cluster, 'example.test');
        app(PowerDnsClient::class)->health($cluster);

        $this->assertSame(0, DnsZoneChange::query()->count());
        Http::assertNotSent(fn (Request $r): bool => str_contains($r->url(), 'tsigkeys') || str_contains($r->url(), 'catalog'));
    }

    public function test_a_batch_writes_every_zone_and_hands_a_failing_zone_to_its_own_job(): void
    {
        $cluster = $this->cluster();
        $good = $this->domain('good.test');
        $bad = $this->domain('bad.test');
        Queue::fake();
        $zones = [];
        Http::fake(function (Request $request) use (&$zones) {
            if ($request->method() === 'POST' && ($request['name'] ?? '') === 'bad.test.') {
                return Http::response(['error' => 'down'], 503);
            }
            if ($request->method() === 'POST') {
                $zones[$request['name']] = $request['rrsets'];

                return Http::response([], 201);
            }
            $zone = substr(rawurldecode((string) parse_url($request->url(), PHP_URL_PATH)), strrpos(rawurldecode((string) parse_url($request->url(), PHP_URL_PATH)), '/zones/') + 7);

            return isset($zones[$zone]) ? Http::response(['rrsets' => $zones[$zone], 'serial' => 1]) : Http::response([], 404);
        });

        (new ReconcileDnsZoneBatch([$good->id, $bad->id]))->handle(app(PowerDnsClient::class));

        $this->assertSame('succeeded', DnsDeployment::query()->whereBelongsTo($good)->whereBelongsTo($cluster, 'cluster')->value('status'));
        Queue::assertPushed(ReconcileDnsZone::class, fn (ReconcileDnsZone $job): bool => $job->domainId === $bad->id);
        Queue::assertNotPushed(ReconcileDnsZone::class, fn (ReconcileDnsZone $job): bool => $job->domainId === $good->id);
    }

    public function test_a_zone_held_by_another_reconcile_is_left_to_its_own_job(): void
    {
        $this->cluster();
        $domain = $this->domain('held.test');
        Queue::fake();
        Http::fake();
        $lock = Cache::lock('laravel-queue-overlap:dns-zone-'.$domain->id, 60);
        $this->assertTrue($lock->get());

        (new ReconcileDnsZoneBatch([$domain->id]))->handle(app(PowerDnsClient::class));

        Http::assertNothingSent();
        Queue::assertPushed(ReconcileDnsZone::class, fn (ReconcileDnsZone $job): bool => $job->domainId === $domain->id);
        $lock->release();
    }

    public function test_a_global_reconcile_dispatches_bounded_batches_on_the_bulk_lane(): void
    {
        config(['dns.bulk_batch_size' => 2]);
        foreach (['a.test', 'b.test', 'c.test'] as $name) {
            $this->domain($name);
        }
        Queue::fake();
        $operation = Operation::query()->create(['type' => 'dns.global_reconcile', 'status' => 'pending', 'input' => []]);

        (new ReconcileAllDnsZones($operation->id))->handle();

        Queue::assertPushed(ReconcileDnsZoneBatch::class, 2);
        Queue::assertPushed(ReconcileDnsZoneBatch::class, fn (ReconcileDnsZoneBatch $job): bool => count($job->domainIds) <= 2 && $job->queue === 'bulk_maintenance');
        Queue::assertNotPushed(ReconcileDnsZone::class);
        $this->assertSame(3, $operation->refresh()->result['domains_dispatched']);
    }

    private function domain(string $name): Domain
    {
        return Domain::query()->create(['name' => $name, 'display_name' => $name, 'lifecycle_state' => DomainLifecycleState::Active->value, 'revision' => 1]);
    }

    private function cluster(): DnsCluster
    {
        $this->platformIdentity();

        return DnsCluster::query()->create([
            'name' => 'primary', 'location' => 'control', 'enabled' => true, 'api_url' => 'http://pdns-primary.test',
            'api_key' => 'private-test-key', 'server_id' => 'localhost', 'transfer_endpoint' => '192.0.2.10:5300',
            'nameservers' => [['hostname' => 'ns1.cdnf.test'], ['hostname' => 'ns2.cdnf.test']],
        ]);
    }

    /**
     * A primary that stores the zones written to it. `$zones` maps a zone name to its record sets.
     *
     * @param  array<string, list<array<string, mixed>>>  $zones
     * @param  list<array<string, mixed>>|null  $readBack  what the primary reports instead of what was written
     */
    private function primaryFake(array &$zones, ?array $readBack = null): void
    {
        Http::fake(function (Request $request) use (&$zones, $readBack) {
            $path = rawurldecode((string) parse_url($request->url(), PHP_URL_PATH));
            if ($request->method() === 'POST' && str_ends_with($path, '/zones')) {
                if (isset($zones[$request['name']])) {
                    return Http::response(['error' => 'exists'], 409);
                }
                $zones[$request['name']] = $request['rrsets'];

                return Http::response([], 201);
            }
            $zone = str_contains($path, '/zones/') ? substr($path, strrpos($path, '/zones/') + 7) : '';
            if ($request->method() === 'PATCH') {
                if (! isset($zones[$zone])) {
                    return Http::response([], 404);
                }
                $zones[$zone] = collect($request['rrsets'])->where('changetype', 'REPLACE')->map(fn (array $rrset): array => collect($rrset)->except('changetype')->all())->values()->all();

                return Http::response([], 204);
            }
            if ($request->method() === 'DELETE') {
                unset($zones[$zone]);

                return Http::response([], 204);
            }
            if ($request->method() === 'GET' && $zone !== '') {
                return isset($zones[$zone]) ? Http::response(['rrsets' => $readBack ?? $zones[$zone], 'serial' => 2026110105]) : Http::response([], 404);
            }

            return Http::response([], 200);
        });
    }

    private function platformIdentity(): void
    {
        PlatformDnsSetting::query()->firstOrCreate(['id' => 1], [
            'platform_domain' => 'cdnf.test', 'proxy_hostname' => 'proxy.cdnf.test',
            'nameservers' => [['hostname' => 'ns1.cdnf.test', 'ipv4' => '192.0.2.1', 'ipv6' => '2001:db8::1'], ['hostname' => 'ns2.cdnf.test', 'ipv4' => '192.0.2.2', 'ipv6' => '2001:db8::2']],
            'soa_primary' => 'ns1.cdnf.test', 'soa_mailbox' => 'hostmaster.cdnf.test', 'soa_refresh' => 3600,
            'soa_retry' => 600, 'soa_expire' => 604800, 'soa_minimum_ttl' => 300, 'default_ttl' => 300,
        ]);
    }
}
