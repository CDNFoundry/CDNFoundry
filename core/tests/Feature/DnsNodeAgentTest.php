<?php

namespace Tests\Feature;

use App\Models\DnsCluster;
use App\Models\Edge;
use App\Support\EdgeCertificateAuthority;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\Queue;
use Illuminate\Testing\TestResponse;
use Tests\TestCase;

/** A DNS-only host enrolls an agent that pulls zones: it is no PoP and reaches only what a zone transfer needs. */
class DnsNodeAgentTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
    }

    public function test_a_dns_node_enrolls_without_a_location_cells_or_a_pool(): void
    {
        $payload = $this->enrol('dns-1');
        $node = Edge::withHubs()->findOrFail($payload['edge_id']);

        $this->assertSame([Edge::KIND_DNS, Edge::UNPLACED_CODE, 0, null], [$node->kind, $node->country_code, $node->cells()->count(), $payload['pool_id']]);
        $this->assertSame([], Edge::query()->pluck('id')->all(), 'no serving query sees it');
        $this->assertDatabaseHas('audit_logs', ['action' => 'edge.dns_node_created']);
    }

    public function test_enrolling_again_before_registration_issues_a_new_token_and_afterwards_is_refused(): void
    {
        $first = $this->enrol('dns-1');
        $second = $this->enrol('dns-1');

        $this->assertSame($first['edge_id'], $second['edge_id']);
        $this->assertNotSame($first['bootstrap_token'], $second['bootstrap_token']);
        $this->assertSame(hash('sha256', $second['bootstrap_token']), Edge::withHubs()->findOrFail($first['edge_id'])->bootstrap_token_hash);

        Edge::withHubs()->whereKey($first['edge_id'])->update(['registered_at' => now()]);
        $this->assertSame(1, Artisan::call('cdnf:edges:enroll', ['name' => 'dns-1', '--dns' => true]));
    }

    public function test_a_dns_node_name_cannot_take_over_a_pop(): void
    {
        $this->assertSame(0, Artisan::call('cdnf:edges:enroll', ['name' => 'pop-1', '--country' => 'DE', '--continent' => 'EU']));

        $this->assertSame(1, Artisan::call('cdnf:edges:enroll', ['name' => 'pop-1', '--dns' => true]));
        $this->assertSame(1, Edge::withHubs()->count());
    }

    public function test_it_reads_the_transfer_settings_and_zone_changes_and_nothing_of_a_pop_or_a_hub(): void
    {
        DnsCluster::query()->create(['name' => 'primary', 'location' => 'Frankfurt', 'enabled' => true, 'api_url' => 'http://pdns-primary:8081', 'api_key' => 'k', 'server_id' => 'localhost',
            'nameservers' => ['ns1.example.test'], 'transfer_endpoint' => '192.0.2.10:5300']);
        $headers = $this->identity($this->enrol('dns-1')['edge_id']);

        $this->withHeaders($headers)->getJson('/edge/v1/dns/transfer')->assertOk()->assertJsonPath('data.primary', '192.0.2.10:5300')->assertJsonStructure(['data' => ['catalog', 'key_name', 'secret']]);
        $this->withHeaders($headers)->getJson('/edge/v1/dns/changes')->assertOk()->assertJsonPath('cursor', 0);
        foreach (['/edge/v1/change-log/segments', '/edge/v1/purge-log', '/edge/v1/config/manifest', '/edge/v1/tasks', '/edge/v1/key-epochs', '/edge/v1/gateway/config'] as $path) {
            $this->withHeaders($headers)->getJson($path)->assertForbidden();
        }
        $this->withHeaders($headers)->postJson('/edge/v1/heartbeat', [])->assertForbidden();
        $this->withHeaders($headers)->postJson('/edge/v1/hub/heartbeat', [])->assertForbidden();
    }

    public function test_its_heartbeat_records_the_zone_position_and_a_pop_may_not_use_it(): void
    {
        $node = $this->enrol('dns-1')['edge_id'];

        $this->withHeaders($this->identity($node))->postJson('/edge/v1/dns/heartbeat', ['agent_version' => '2.12.0', 'dns' => ['cursor' => 4, 'latest' => 5, 'pending' => 1]])->assertOk();
        $record = Edge::withHubs()->findOrFail($node);
        $this->assertSame([4, 5, 1], [$record->capacity['dns']['cursor'], $record->capacity['dns']['latest'], $record->capacity['dns']['pending']]);
        $this->assertNull($record->bootstrap_token_hash);
        $this->assertTrue($record->controlLinkFresh());
        $this->withHeaders($this->identity($node))->postJson('/edge/v1/dns/heartbeat', ['agent_version' => '2.12.0'])->assertUnprocessable();

        Artisan::call('cdnf:edges:enroll', ['name' => 'pop-1', '--country' => 'DE', '--continent' => 'EU']);
        $pop = Edge::query()->where('name', 'pop-1')->value('id');
        $this->withHeaders($this->identity($pop))->postJson('/edge/v1/dns/heartbeat', ['agent_version' => '2.12.0', 'dns' => ['cursor' => 1]])->assertForbidden();
    }

    public function test_it_reports_its_lifecycle_status_and_retires_without_a_drain(): void
    {
        $this->enrol('dns-1');

        $this->assertSame(0, Artisan::call('cdnf:edges:lifecycle', ['action' => 'status', 'name' => 'dns-1']));
        $this->assertSame(Edge::KIND_DNS, json_decode(trim(Artisan::output()), true)['kind']);
        $this->assertSame(1, Artisan::call('cdnf:edges:lifecycle', ['action' => 'release', 'name' => 'dns-1']));
        $this->assertSame(0, Artisan::call('cdnf:edges:lifecycle', ['action' => 'retire', 'name' => 'dns-1']));
        $this->assertSame(0, Edge::withHubs()->count());
    }

    public function test_only_the_certificate_of_a_dns_node_carries_the_mark_a_hub_refuses(): void
    {
        $node = $this->enrol('dns-1');
        $this->assertSame(0, Artisan::call('cdnf:edges:enroll', ['name' => 'pop-1', '--country' => 'DE', '--continent' => 'EU']));
        $pop = json_decode(trim(Artisan::output()), true, flags: JSON_THROW_ON_ERROR);

        $this->assertSame('URI:urn:cdnfoundry:dns-node', $this->alternativeName($this->register($node)->assertCreated()->json('data.identity_certificate')));
        $this->assertNull($this->alternativeName($this->register($pop)->assertCreated()->json('data.identity_certificate')));
    }

    public function test_a_host_replaces_its_identity_only_once_the_previous_one_is_retired(): void
    {
        $old = $this->enrol('dns-1')['edge_id'];
        $new = $this->enrol('dns-2');

        $this->register($new, $old)->assertConflict();
        $this->assertNull(Edge::withHubs()->findOrFail($new['edge_id'])->bootstrap_consumed_at, 'the token is still usable');

        $this->assertSame(0, Artisan::call('cdnf:edges:lifecycle', ['action' => 'retire', 'name' => 'dns-1']));
        $this->register($new, $old)->assertCreated()->assertJsonPath('data.previous_identity_retired', 'true');
    }

    /** @param  array{edge_id: string, bootstrap_token: string}  $enrollment */
    private function register(array $enrollment, ?string $previous = null): TestResponse
    {
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        openssl_csr_export(openssl_csr_new(['commonName' => $enrollment['edge_id']], $key, ['digest_alg' => 'sha256']), $csr);

        return $this->postJson('/edge/v1/register', array_filter([
            'edge_id' => $enrollment['edge_id'], 'bootstrap_token' => $enrollment['bootstrap_token'], 'agent_version' => '2.12.0',
            'certificate_request' => $csr, 'previous_edge_id' => $previous,
        ]));
    }

    private function alternativeName(string $certificate): ?string
    {
        return openssl_x509_parse($certificate)['extensions']['subjectAltName'] ?? null;
    }

    /** @return array{edge_id: string, bootstrap_token: string, pool_id: ?string} */
    private function enrol(string $name): array
    {
        $this->assertSame(0, Artisan::call('cdnf:edges:enroll', ['name' => $name, '--dns' => true]));

        return json_decode(trim(Artisan::output()), true, flags: JSON_THROW_ON_ERROR);
    }

    /** @return array<string, string> the headers the edge control proxy adds for a registered agent */
    private function identity(string $id): array
    {
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        $csr = openssl_csr_new(['commonName' => $id], $key, ['digest_alg' => 'sha256']);
        openssl_csr_export($csr, $csrPem);
        $signed = EdgeCertificateAuthority::sign($csrPem, $id);
        Edge::withHubs()->findOrFail($id)->update(['identity_certificate' => $signed['certificate'], 'identity_certificate_serial' => $signed['serial'], 'identity_certificate_expires_at' => $signed['expires_at']]);

        return ['X-Edge-Proxy-Secret' => config('edge.proxy_secret'), 'X-Edge-Certificate-Verify' => 'SUCCESS', 'X-Edge-Certificate-Serial' => $signed['serial'], 'X-Edge-Certificate-Pem' => rawurlencode($signed['certificate'])];
    }
}
