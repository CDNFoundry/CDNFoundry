<?php

namespace Tests\Feature;

use App\Models\AuditLog;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\User;
use App\Support\ControlPlaneGauges;
use App\Support\ControlPlaneMetrics;
use App\Support\IdentityAddresses;
use App\Support\SystemHealth;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Hash;
use Tests\TestCase;

class IdentityMisuseMetricsTest extends TestCase
{
    use RefreshDatabase;

    private function edge(array $attributes = []): Edge
    {
        return Edge::query()->create(['name' => 'edge-singapore', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now(), ...$attributes]);
    }

    private function gauges(): string
    {
        return implode("\n", app(ControlPlaneGauges::class)->lines(app(SystemHealth::class)))."\n";
    }

    public function test_an_identity_used_from_a_new_address_is_reported_once_the_host_is_known(): void
    {
        $edge = $this->edge();
        // The first day teaches: IPv4, IPv6 and a tunnel are all this host.
        IdentityAddresses::record($edge, '198.51.100.7');
        IdentityAddresses::record($edge, '2001:db8:1:2::10');
        $this->assertSame([], IdentityAddresses::newSince(now()->toImmutable()->subHour()));

        $this->travel(25)->hours();
        IdentityAddresses::record($edge, '198.51.100.7');
        // The same network, another address of it.
        IdentityAddresses::record($edge, '2001:db8:1:2::ffff');
        $this->assertStringNotContainsString('cdnfoundry_edge_identity_new_address_recent{', $this->gauges());

        // An address it serves visitors on is its own.
        $pool = EdgePool::query()->create(['name' => 'shared', 'kind' => 'shared', 'enabled' => true]);
        $edge->poolEndpoints()->create(['edge_pool_id' => $pool->id, 'ipv4' => '192.0.2.44']);
        IdentityAddresses::record($edge, '192.0.2.44');
        $this->assertStringNotContainsString('cdnfoundry_edge_identity_new_address_recent{', $this->gauges());

        IdentityAddresses::record($edge, '203.0.113.9');
        IdentityAddresses::record($edge, '203.0.113.9');
        $this->assertStringContainsString("cdnfoundry_edge_identity_new_address_recent{edge=\"{$edge->id}\",pop=\"edge-singapore\"} 1\n", $this->gauges());
        $this->assertSame('203.0.113.9', AuditLog::query()->where('action', 'edge.identity_new_address')->sole()->metadata['address']);

        $this->travel(2)->hours();
        IdentityAddresses::record($edge, '203.0.113.9');
        $this->assertStringNotContainsString('cdnfoundry_edge_identity_new_address_recent{', $this->gauges());
        $this->assertSame(1, AuditLog::query()->where('action', 'edge.identity_new_address')->count());
    }

    public function test_the_list_is_bounded_and_a_broken_cache_stops_nothing(): void
    {
        $edge = $this->edge();
        foreach (range(1, 40) as $host) {
            IdentityAddresses::record($edge, "198.51.100.{$host}");
        }
        $this->assertCount(16, $edge->fresh()->identity_addresses['addresses']);
        IdentityAddresses::record($edge, 'not an address');
        IdentityAddresses::record($edge, null);
        Cache::shouldReceive('add')->andThrow(new \RuntimeException('down'));
        IdentityAddresses::record($edge, '198.51.100.99');
        $this->assertCount(16, $edge->fresh()->identity_addresses['addresses']);
    }

    public function test_a_refused_identity_is_counted_and_a_client_without_one_is_not(): void
    {
        config(['edge.proxy_secret' => 'secret']);
        $headers = ['X-Edge-Proxy-Secret' => 'secret'];
        $this->withHeaders([...$headers, 'X-Edge-Certificate-Verify' => 'NONE'])->getJson('/edge/v1/tasks')->assertUnauthorized();
        $this->assertStringNotContainsString('cdnfoundry_edge_identity_refusals_total', implode("\n", ControlPlaneMetrics::lines()));
        $this->withHeaders([...$headers, 'X-Edge-Certificate-Verify' => 'SUCCESS', 'X-Edge-Certificate-Serial' => 'AB12'])->getJson('/edge/v1/tasks')->assertUnauthorized();
        $this->assertStringContainsString('cdnfoundry_edge_identity_refusals_total{reason="unknown"} 1', implode("\n", ControlPlaneMetrics::lines()));
    }

    public function test_the_end_of_each_internal_certificate_is_reported(): void
    {
        $certificate = function (int $days): string {
            $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
            openssl_x509_export(openssl_csr_sign(openssl_csr_new(['commonName' => 'test'], $key, ['digest_alg' => 'sha256']), null, $key, $days, ['digest_alg' => 'sha256']), $pem);

            return $pem;
        };
        $file = tempnam(sys_get_temp_dir(), 'authority');
        file_put_contents($file, $certificate(10).$certificate(400));
        config(['edge.identity_ca_certificate' => $file, 'edge.server_ca_certificate' => '/dev/null', 'edge.control_server_certificate' => '/absent']);
        $gauges = $this->gauges();
        unlink($file);
        $this->assertMatchesRegularExpression('/^cdnfoundry_internal_certificate_expires_seconds\{certificate="identity-authority"\} 86[34]\d{3}$/m', $gauges);
        $this->assertStringContainsString('{certificate="next-identity-authority"}', $gauges);
        $this->assertStringNotContainsString('{certificate="server-authority"}', $gauges);
        $this->assertStringNotContainsString('{certificate="edge-control"}', $gauges);
    }

    public function test_an_administrator_without_a_second_step_is_reported_and_a_domain_user_is_not(): void
    {
        foreach (['admin', 'user'] as $type) {
            User::factory()->create(['email' => "{$type}@example.test", 'type' => $type, 'password' => Hash::make('a-long-password-1')]);
        }
        $this->postJson('/api/auth/login', ['email' => 'user@example.test', 'password' => 'a-long-password-1'])->assertOk();
        $this->assertStringContainsString("cdnfoundry_admin_logins_without_second_step_recent 0\n", $this->gauges());
        $this->postJson('/api/auth/login', ['email' => 'admin@example.test', 'password' => 'a-long-password-1'])->assertOk();
        $this->assertStringContainsString("cdnfoundry_admin_logins_without_second_step_recent 1\n", $this->gauges());
    }
}
