<?php

namespace App\Console\Commands;

use App\Http\Requests\Admin\PlatformDnsSettingsRequest;
use App\Models\PlatformDnsSetting;
use Illuminate\Console\Command;

/**
 * Lists every address the platform's nameservers and customer nameserver pairs point at, so Fleet can refuse to stop a
 * DNS node that a delegation still sends resolvers to. An anycast address is
 * listed as shared: several DNS nodes answer on it. It reads only; Fleet runs it before a DNS node leaves.
 */
class ShowNameserverAddresses extends Command
{
    protected $signature = 'cdnf:dns:nameserver-addresses';

    protected $description = 'Print the addresses of the platform nameservers and customer nameserver pairs as one JSON line';

    public function handle(): int
    {
        $settings = PlatformDnsSetting::query()->find(1);
        $entries = [];
        foreach ($settings === null ? [] : ($settings->nameservers ?? []) as $nameserver) {
            array_push($entries, ...self::entries($nameserver, 'platform'));
        }
        foreach ($settings === null ? [] : ($settings->customer_nameserver_pairs ?? []) as $index => $pair) {
            foreach ($pair as $nameserver) {
                array_push($entries, ...self::entries($nameserver, 'pair '.($index + 1)));
            }
        }
        $this->line(json_encode(['ok' => true, 'configured' => $settings !== null, 'nameservers' => $entries], JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR));

        return self::SUCCESS;
    }

    /**
     * One entry for each routing the nameserver's addresses have, so an anycast IPv4 address beside a unicast IPv6 address is two.
     *
     * @param  array<string, mixed>  $nameserver
     * @return list<array{hostname: string, use: string, shared: bool, addresses: list<string>}>
     */
    private static function entries(array $nameserver, string $use): array
    {
        $nameserver = PlatformDnsSettingsRequest::withRouting($nameserver);
        $byRouting = [];
        foreach (['ipv4', 'ipv6'] as $family) {
            if (is_string($nameserver[$family] ?? null) && $nameserver[$family] !== '') {
                $byRouting[$nameserver[$family.'_routing'] === 'anycast' ? 1 : 0][] = $nameserver[$family];
            }
        }

        return array_map(fn (int $shared): array => ['hostname' => (string) ($nameserver['hostname'] ?? ''), 'use' => $use, 'shared' => $shared === 1, 'addresses' => $byRouting[$shared]], array_keys($byRouting));
    }
}
