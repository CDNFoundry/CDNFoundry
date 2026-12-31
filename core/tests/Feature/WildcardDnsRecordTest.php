<?php

namespace Tests\Feature;

use App\Actions\CompileDomainSnapshot;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\DnsRecord;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgeArtifact;
use App\Models\EdgePool;
use App\Models\PlatformDnsSetting;
use App\Models\User;
use App\Support\BindZone;
use App\Support\CacheKey;
use App\Support\EdgeCertificateAuthority;
use App\Support\ManagedCertificateNames;
use App\Support\PlatformSettings;
use App\Support\PowerDnsZone;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Validation\ValidationException;
use Tests\TestCase;

class WildcardDnsRecordTest extends TestCase
{
    use RefreshDatabase;

    private const REFUSAL = 'Wildcard records are turned off. An administrator can turn them on in Platform settings.';

    public function test_wildcard_records_are_refused_for_every_role_while_the_setting_is_off(): void
    {
        $this->turnOff('dns_records.wildcard_records');
        [$user, $domain] = $this->ownedDomain();
        $record = ['type' => 'A', 'name' => '*', 'content' => '192.0.2.10', 'ttl' => 300];

        foreach ([$user, User::factory()->admin()->create()] as $actor) {
            $this->actingAs($actor)->postJson("/api/domains/{$domain->id}/dns/records", $record)
                ->assertUnprocessable()->assertJsonPath('errors.name.0', self::REFUSAL);
            $this->actingAs($actor)->postJson("/api/domains/{$domain->id}/dns/records/bulk", ['actions' => [['action' => 'create', 'record' => $record]]])
                ->assertUnprocessable();
            $this->actingAs($actor)->postJson("/api/domains/{$domain->id}/dns/import", ['zone' => "\$ORIGIN example.com.\n*.shop 300 IN A 192.0.2.10\n"])
                ->assertUnprocessable()->assertJsonValidationErrors('zone');
        }
        $this->assertDatabaseCount('dns_records', 0);
        $this->assertSame(1, $domain->refresh()->revision);
    }

    public function test_only_an_administrator_can_turn_the_setting_on(): void
    {
        $this->turnOff('dns_records.wildcard_records');
        [$user] = $this->ownedDomain();
        $admin = User::factory()->admin()->create();

        $this->actingAs($user)->patchJson('/api/admin/system/settings/dns_records', ['values' => ['wildcard_records' => true]])->assertForbidden();
        $this->actingAs($admin)->getJson('/api/admin/system/settings/dns_records')->assertOk()->assertJsonPath('data.fields.0.value', false);
        $this->actingAs($admin)->patchJson('/api/admin/system/settings/dns_records', ['values' => ['wildcard_records' => true]])->assertOk();
        $this->assertTrue(app(PlatformSettings::class)->get('dns_records', 'wildcard_records'));
    }

    public function test_only_the_whole_first_label_can_be_a_wildcard(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $this->enableWildcards();
        $post = fn (array $record) => $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $record + ['ttl' => 300]);

        foreach (['*', '*.shop', '*.shop.example.com.'] as $name) {
            $post(['type' => 'A', 'name' => $name, 'content' => '192.0.2.'.strlen($name)])->assertCreated();
        }
        $this->assertDatabaseHas('dns_records', ['name' => '*.example.com']);
        $this->assertDatabaseHas('dns_records', ['name' => '*.shop.example.com']);
        foreach (['a*', '*a', 'www.*', '*.*', 'www.*.shop'] as $name) {
            $post(['type' => 'A', 'name' => $name, 'content' => '192.0.2.1'])->assertUnprocessable();
        }
        $post(['type' => 'CNAME', 'name' => 'www', 'content' => '*.example.net'])->assertUnprocessable();
    }

    public function test_types_modes_and_conflicts_of_wildcard_records(): void
    {
        [, $domain] = $this->ownedDomain();
        $admin = User::factory()->admin()->create();
        $this->enableWildcards();
        $post = fn (array $record) => $this->actingAs($admin)->postJson("/api/domains/{$domain->id}/dns/records", $record + ['ttl' => 300]);

        $post(['type' => 'NS', 'name' => '*', 'content' => 'ns1.example.net'])->assertUnprocessable()->assertJsonPath('errors.name.0', 'NS and SRV records cannot use a wildcard name.');
        $post(['type' => 'SRV', 'name' => '*._tcp', 'content' => 'sip.example.net', 'priority' => 1, 'weight' => 1, 'port' => 5060])->assertUnprocessable();
        $post(['type' => 'A', 'name' => '*', 'content' => '192.0.2.1'])->assertCreated();
        $post(['type' => 'AAAA', 'name' => '*', 'content' => '2001:db8::1'])->assertCreated();
        $post(['type' => 'MX', 'name' => '*', 'content' => 'mail.example.net', 'priority' => 10])->assertCreated();
        $post(['type' => 'TXT', 'name' => '*', 'content' => 'hello'])->assertCreated();
        $post(['type' => 'CAA', 'name' => '*', 'content' => '0 issue example.net'])->assertCreated();
        $post(['type' => 'CNAME', 'name' => '*', 'content' => 'www.example.net'])->assertUnprocessable()->assertJsonValidationErrors('records');
        $post(['type' => 'CNAME', 'name' => '*.alias', 'content' => 'www.example.net'])->assertCreated();
        $post(['type' => 'A', 'name' => '*.alias', 'content' => '192.0.2.2'])->assertUnprocessable()->assertJsonValidationErrors('records');
        // A name with its own record lives beside the wildcard.
        $post(['type' => 'CNAME', 'name' => 'www', 'content' => 'www.example.net'])->assertCreated();
    }

    public function test_switching_off_keeps_existing_records_which_can_only_be_deleted(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $this->enableWildcards();
        $records = "/api/domains/{$domain->id}/dns/records";
        $id = $this->actingAs($user)->postJson($records, ['type' => 'A', 'name' => '*', 'content' => '192.0.2.1', 'ttl' => 300])->assertCreated()->json('data.id');
        $this->enableWildcards(false);

        $this->actingAs($user)->patchJson("$records/$id", ['content' => '192.0.2.2'])->assertUnprocessable()->assertJsonValidationErrors('name');
        $this->actingAs($user)->postJson("$records/bulk", ['actions' => [['action' => 'update', 'id' => $id, 'record' => ['ttl' => 60]]]])->assertUnprocessable();
        // Other records of the domain stay editable while a wildcard record is in place.
        $this->actingAs($user)->postJson($records, ['type' => 'A', 'name' => 'www', 'content' => '192.0.2.3', 'ttl' => 300])->assertCreated();
        $this->assertDatabaseHas('dns_records', ['id' => $id, 'name' => '*.example.com', 'content' => '192.0.2.1', 'ttl' => 300]);
        $this->actingAs($user)->deleteJson("$records/$id")->assertNoContent();
    }

    public function test_a_wildcard_can_answer_by_location_and_follows_the_switch(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now()])->save();
        $this->enableWildcards();
        $this->configureDnsIdentity();
        $records = "/api/domains/{$domain->id}/dns/records";
        $geo = ['default' => ['192.0.2.1'], 'countries' => ['SG' => ['192.0.2.2']]];
        $id = $this->actingAs($user)->postJson($records, ['type' => 'A', 'name' => '*', 'ttl' => 60, 'mode' => 'geo_dns', 'geo' => $geo])->assertCreated()->json('data.id');
        $this->actingAs($user)->putJson("$records/$id/geo", ['default' => ['192.0.2.3']])->assertOk();
        $rrset = collect(PowerDnsZone::render($domain->refresh()))->firstWhere('name', '*.example.com.');
        $this->assertSame('LUA', $rrset['type']);

        $this->enableWildcards(false);
        $this->actingAs($user)->putJson("$records/$id/geo", ['default' => ['192.0.2.4']])->assertUnprocessable()->assertJsonValidationErrors('name');
        $this->assertSame(['192.0.2.3'], DnsRecord::query()->findOrFail($id)->geo_config['default']);
        $this->actingAs($user)->deleteJson("$records/$id")->assertNoContent();
    }

    public function test_a_proxied_wildcard_waits_for_edges_that_can_serve_it(): void
    {
        $this->turnOff('dns_records.wildcard_records');
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now()])->save();
        $records = "/api/domains/{$domain->id}/dns/records";
        $record = $this->proxied('*');
        $this->actingAs($user)->postJson($records, $record)->assertUnprocessable()->assertJsonPath('errors.name.0', self::REFUSAL);
        $this->enableWildcards();

        $edge = Edge::query()->create(['name' => 'old-edge', 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true]);
        $edge->forceFill(['registered_at' => now()])->save();
        $this->actingAs($user)->postJson($records, $record)->assertUnprocessable()
            ->assertJsonPath('errors.name.0', 'A proxied wildcard record needs every enabled edge to run a release that serves it. Upgrade the edges first.');
        $edge->forceFill(['capacity' => ['wildcard_hosts' => true]])->save();
        $this->actingAs($user)->postJson($records, $record)->assertCreated()->assertJsonPath('data.origin.host_header', '*.example.com');
        $this->assertDatabaseHas('dns_records', ['name' => '*.example.com', 'mode' => 'proxied']);
    }

    public function test_only_a_wildcard_record_may_send_its_own_name_to_the_origin(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now()])->save();
        $this->enableWildcards();
        $records = "/api/domains/{$domain->id}/dns/records";

        $this->actingAs($user)->postJson($records, $this->proxied('www', '*.example.com'))->assertUnprocessable();
        $this->actingAs($user)->postJson($records, $this->proxied('*', '*.other.example.com'))->assertUnprocessable();
        $this->actingAs($user)->postJson($records, $this->proxied('*', 'app.example.com'))->assertCreated();
    }

    public function test_switching_off_keeps_a_proxied_wildcard_and_refuses_changes_to_it(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now()])->save();
        $this->enableWildcards();
        $records = "/api/domains/{$domain->id}/dns/records";
        $id = $this->actingAs($user)->postJson($records, $this->proxied('*'))->assertCreated()->json('data.id');
        $this->enableWildcards(false);

        $this->actingAs($user)->putJson("$records/$id/origin", $this->proxied('*')['origin'])->assertUnprocessable()->assertJsonValidationErrors('name');
        $this->actingAs($user)->deleteJson("$records/$id")->assertNoContent();
    }

    public function test_a_wildcard_is_compiled_with_the_limits_of_added_subdomains(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now()])->save();
        $this->enableWildcards();
        foreach (['*', '*.shop', '*.deep.shop', 'www'] as $name) {
            $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->proxied($name))->assertCreated();
        }
        $hostnames = fn (): array => collect(CompileDomainSnapshot::execute($domain->refresh()->load(['dnsRecords', 'activeTlsCertificate', 'tlsCertificates']), $domain->revision, null, [], $domain->dnsRecords->where('mode', 'proxied')->sortBy('name')->values())['hostnames'])
            ->mapWithKeys(fn (array $host): array => [$host['hostname'] => array_intersect_key($host, ['shadowed' => 1, 'excluded' => 1])])->all();

        // `*.shop` and `*.deep.shop` make `shop` and `deep.shop` names that exist, so the wildcard above leaves them out.
        $before = [
            '*.example.com' => ['excluded' => ['shop.example.com']],
            '*.shop.example.com' => ['excluded' => ['deep.shop.example.com']],
        ];
        $this->assertSame($before, array_filter($hostnames()));
        $child = Domain::query()->create(['name' => 'shop.example.com', 'display_name' => 'shop.example.com', 'lifecycle_state' => 'pending_verification', 'revision' => 1]);
        // A claim nobody has proved yet takes nothing from the parent.
        $this->assertSame($before, array_filter($hostnames()));
        Queue::fake();
        $child->forceFill(['nameservers_verified_at' => now(), 'lifecycle_state' => 'active'])->save();
        Queue::assertPushed(ReconcileEdgeDomain::class, fn (ReconcileEdgeDomain $job): bool => $job->domainId === $domain->id);

        $this->assertSame([
            '*.deep.shop.example.com' => ['shadowed' => true], '*.example.com' => ['excluded' => ['shop.example.com']],
            '*.shop.example.com' => ['shadowed' => true], 'www.example.com' => [],
        ], $hostnames());
    }

    public function test_a_name_that_exists_is_not_served_by_a_proxied_wildcard(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now()])->save();
        $this->enableWildcards();
        $records = "/api/domains/{$domain->id}/dns/records";
        $this->actingAs($user)->postJson($records, $this->proxied('*'))->assertCreated();
        $this->actingAs($user)->postJson($records, $this->proxied('www'))->assertCreated();
        $this->actingAs($user)->postJson($records, ['type' => 'TXT', 'name' => 'note', 'content' => 'own', 'ttl' => 60])->assertCreated();
        $this->actingAs($user)->postJson($records, ['type' => 'A', 'name' => 'a.branch', 'content' => '192.0.2.1', 'ttl' => 60])->assertCreated();
        $excluded = function () use ($domain): array {
            $domain->refresh()->load(['dnsRecords', 'activeTlsCertificate', 'tlsCertificates']);
            $snapshot = CompileDomainSnapshot::execute($domain, $domain->revision, null, [], $domain->dnsRecords->where('mode', 'proxied')->sortBy('name')->values());

            return collect($snapshot['hostnames'])->firstWhere('hostname', '*.example.com')['excluded'] ?? [];
        };

        // A name with a record and an empty non-terminal. The proxied name is served by its own entry.
        $this->assertSame(['branch.example.com', 'note.example.com'], $excluded());

        // An import reaches the edges too.
        Queue::fake();
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/import", ['zone' => "\$ORIGIN example.com.\nimported 300 IN A 192.0.2.2\n"])->assertOk();
        Queue::assertPushed(ReconcileEdgeDomain::class);
        $this->assertContains('imported.example.com', $excluded());
    }

    public function test_an_edge_that_cannot_route_a_wildcard_is_not_sent_one(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now(), 'lifecycle_state' => 'active'])->save();
        $this->enableWildcards();
        $pool = EdgePool::query()->where('kind', 'shared')->firstOrFail();
        $edge = Edge::query()->create(['name' => 'edge', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true]);
        $edge->cells()->create(['slot' => 1, 'status' => 'ready', 'edge_pool_id' => $pool->id]);
        $pool->endpoints()->create(['edge_id' => $edge->id, 'ipv4' => '1.0.0.1']);
        Queue::fake();
        foreach (['*', 'www'] as $name) {
            $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->proxied($name))->assertCreated();
        }
        $delivered = function () use ($domain, $edge): array {
            (new ReconcileEdgeDomain($domain->id))->handle();
            (new ReconcileEdgeDomain($domain->id))->handle();

            return array_column(EdgeArtifact::query()->where('edge_id', $edge->id)->latest('sequence')->firstOrFail()->payload['hostnames'], 'hostname');
        };

        // An edge that has reported nothing yet gets everything; one that says it cannot gets the exact names only.
        $this->assertSame(['*.example.com', 'www.example.com'], $delivered());
        $edge->forceFill(['capacity' => ['wildcard_hosts' => false]])->save();
        $this->assertSame(['www.example.com'], $delivered());
        $edge->forceFill(['capacity' => ['wildcard_hosts' => true]])->save();
        $this->assertSame(['*.example.com', 'www.example.com'], $delivered());
    }

    public function test_an_edge_that_changes_what_it_can_route_gets_wildcard_domains_compiled_again(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now()])->save();
        $this->enableWildcards();
        $edge = Edge::query()->create(['name' => 'reporting', 'country_code' => 'SG', 'continent_code' => 'AS']);
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        openssl_csr_export(openssl_csr_new(['commonName' => $edge->id], $key, ['digest_alg' => 'sha256']), $request);
        $signed = EdgeCertificateAuthority::sign($request, $edge->id);
        $edge->update(['identity_certificate' => $signed['certificate'], 'identity_certificate_serial' => $signed['serial'], 'identity_certificate_expires_at' => now()->addDay()]);
        $edge->cells()->create(['slot' => 1, 'status' => 'ready']);
        Queue::fake();
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->proxied('*'))->assertCreated();
        $heartbeat = fn (array $extra) => $this->withHeaders(['X-Edge-Proxy-Secret' => config('edge.proxy_secret'), 'X-Edge-Certificate-Verify' => 'SUCCESS',
            'X-Edge-Certificate-Serial' => $signed['serial'], 'X-Edge-Certificate-Pem' => rawurlencode($signed['certificate'])])
            ->postJson('/edge/v1/heartbeat', ['agent_version' => '1.0.0', 'listener_ready' => false, 'active_sequence' => 0,
                'cells' => [['name' => 'cell-01', 'status' => 'stopped', 'capacity' => ['active_connections' => 0]]], ...$extra])->assertOk();
        $compiles = fn (): int => Queue::pushed(ReconcileEdgeDomain::class, fn (ReconcileEdgeDomain $job): bool => $job->bulk)->count();

        // The first report of a current agent changes nothing.
        $heartbeat(['wildcard_hosts' => true]);
        $this->assertSame(0, $compiles());
        // An agent of an older release, as after a rollback, and the upgrade again.
        $heartbeat([]);
        $this->assertSame(1, $compiles());
        $this->assertFalse($edge->refresh()->capacity['wildcard_hosts']);
    }

    public function test_certificates_and_purge_of_wildcard_hostnames(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $domain->forceFill(['nameservers_verified_at' => now()])->save();
        $this->enableWildcards();
        foreach (['*', '*.shop', 'a.shop', 'www', 'b.deep'] as $name) {
            $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->proxied($name))->assertCreated();
        }

        $this->assertSame([['example.com', '*.example.com'], ['*.shop.example.com', 'b.deep.example.com']], ManagedCertificateNames::requiredSets($domain->refresh()));
        $this->assertSame('https|anna.example.com|/a', CacheKey::fromUrl($domain, 'https://anna.example.com/a'));
        $this->expectException(ValidationException::class);
        CacheKey::fromUrl($domain, 'https://*.example.com/a');
    }

    public function test_a_zone_with_wildcards_exports_and_imports(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $this->enableWildcards();
        $zone = "\$ORIGIN example.com.\n* 300 IN A 192.0.2.1\n*.shop 300 IN AAAA 2001:db8::1\n";

        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/import", ['zone' => $zone])->assertOk()->assertJsonPath('data.imported', 2);
        $export = BindZone::export($domain->refresh());
        $this->assertStringContainsString("*\t300\tIN\tA\t192.0.2.1", $export);
        $this->assertStringContainsString("*.shop\t300\tIN\tAAAA\t2001:db8::1", $export);
        $this->assertSame(['*.example.com', '*.shop.example.com'], array_column(BindZone::parse($export, 'example.com'), 'name'));
    }

    /** @return array<string, mixed> */
    private function proxied(string $name, ?string $hostHeader = null): array
    {
        $own = $name === 'www' ? 'www.example.com' : "$name.example.com";

        return ['type' => 'A', 'name' => $name, 'ttl' => 60, 'mode' => 'proxied', 'origin' => [
            'host' => '8.8.8.8', 'port' => 443, 'scheme' => 'https', 'host_header' => $hostHeader ?? $own, 'verify_tls' => false,
            'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0,
        ]];
    }

    private function configureDnsIdentity(): void
    {
        PlatformDnsSetting::query()->create([
            'id' => 1, 'platform_domain' => 'cdn.test', 'proxy_hostname' => 'proxy.cdn.test',
            'nameservers' => [['hostname' => 'ns1.cdn.test', 'ipv4' => '192.0.2.1'], ['hostname' => 'ns2.cdn.test', 'ipv4' => '192.0.2.2']],
            'soa_primary' => 'ns1.cdn.test', 'soa_mailbox' => 'hostmaster.cdn.test', 'soa_refresh' => 3600,
            'soa_retry' => 600, 'soa_expire' => 1209600, 'soa_minimum_ttl' => 60, 'default_ttl' => 300,
            'revision' => 1,
        ]);
    }

    private function enableWildcards(bool $enabled = true): void
    {
        app(PlatformSettings::class)->update('dns_records', ['wildcard_records' => $enabled]);
    }

    /** @return array{User,Domain} */
    private function ownedDomain(): array
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'example.com', 'display_name' => 'example.com', 'lifecycle_state' => 'pending_verification', 'revision' => 1]);
        $domain->users()->attach($user);

        return [$user, $domain];
    }
}
