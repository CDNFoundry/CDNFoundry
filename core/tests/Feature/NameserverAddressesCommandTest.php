<?php

namespace Tests\Feature;

use App\Models\PlatformDnsSetting;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Tests\TestCase;

/** Fleet reads these addresses before a DNS node leaves, so a node behind a customer pair is never stopped. */
class NameserverAddressesCommandTest extends TestCase
{
    use RefreshDatabase;

    public function test_it_lists_platform_nameservers_and_every_customer_pair(): void
    {
        PlatformDnsSetting::query()->create(['id' => 1, 'platform_domain' => 'cdnf.test', 'proxy_hostname' => 'proxy.cdnf.test',
            'nameservers' => [['hostname' => 'ns1.cdnf.test', 'ipv4' => '192.0.2.1', 'ipv6' => '2001:db8::1'], ['hostname' => 'ns2.cdnf.test', 'ipv4' => '192.0.2.2', 'shared' => true]],
            'customer_nameserver_pairs' => [
                [['hostname' => 'ns1.cdnf.test', 'ipv4' => '192.0.2.1'], ['hostname' => 'ns2.cdnf.test', 'ipv4' => '192.0.2.2']],
                [['hostname' => 'ns3.cdnf.test', 'ipv4' => '192.0.2.3', 'ipv6' => '2001:db8::3', 'shared' => true], ['hostname' => 'ns4.cdnf.test', 'ipv4' => '192.0.2.4', 'ipv6' => '2001:db8::4', 'ipv4_routing' => 'anycast', 'ipv6_routing' => 'unicast', 'shared' => true]],
            ],
            'soa_primary' => 'ns1.cdnf.test', 'soa_mailbox' => 'hostmaster.cdnf.test', 'soa_refresh' => 3600, 'soa_retry' => 600,
            'soa_expire' => 604800, 'soa_minimum_ttl' => 300, 'default_ttl' => 300]);

        $answer = $this->answer();

        $this->assertTrue($answer['ok']);
        $this->assertTrue($answer['configured']);
        $this->assertCount(7, $answer['nameservers']);
        $this->assertSame(['hostname' => 'ns1.cdnf.test', 'use' => 'platform', 'shared' => false, 'addresses' => ['192.0.2.1', '2001:db8::1']], $answer['nameservers'][0]);
        $this->assertTrue($answer['nameservers'][1]['shared']);
        $this->assertSame(['hostname' => 'ns3.cdnf.test', 'use' => 'pair 2', 'shared' => true, 'addresses' => ['192.0.2.3', '2001:db8::3']], $answer['nameservers'][4]);
        // Only the anycast address of a mixed nameserver is shared.
        $this->assertSame([[true, ['192.0.2.4']], [false, ['2001:db8::4']]], array_map(fn (array $entry): array => [$entry['shared'], $entry['addresses']], array_slice($answer['nameservers'], 5)));
    }

    public function test_it_answers_with_no_nameservers_before_the_identity_is_set(): void
    {
        $this->assertSame(['ok' => true, 'configured' => false, 'nameservers' => []], $this->answer());
    }

    /** @return array<string, mixed> */
    private function answer(): array
    {
        $this->assertSame(0, Artisan::call('cdnf:dns:nameserver-addresses'));
        $lines = array_values(array_filter(explode("\n", trim(Artisan::output()))));

        return json_decode((string) end($lines), true, flags: JSON_THROW_ON_ERROR);
    }
}
