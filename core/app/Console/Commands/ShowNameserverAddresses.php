<?php

namespace App\Console\Commands;

use App\Models\PlatformDnsSetting;
use Illuminate\Console\Command;

/**
 * Lists every address the platform's nameservers and customer nameserver pairs point at, so Fleet can refuse to stop a
 * DNS node that a delegation still sends resolvers to. An address marked shared is announced by several DNS nodes. It reads only; Fleet runs it before a DNS node leaves.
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
            $entries[] = self::entry($nameserver, 'platform');
        }
        foreach ($settings === null ? [] : ($settings->customer_nameserver_pairs ?? []) as $index => $pair) {
            foreach ($pair as $nameserver) {
                $entries[] = self::entry($nameserver, 'pair '.($index + 1));
            }
        }
        $this->line(json_encode(['ok' => true, 'configured' => $settings !== null, 'nameservers' => $entries], JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR));

        return self::SUCCESS;
    }

    /**
     * @param  array<string, mixed>  $nameserver
     * @return array{hostname: string, use: string, shared: bool, addresses: list<string>}
     */
    private static function entry(array $nameserver, string $use): array
    {
        $addresses = array_values(array_filter([$nameserver['ipv4'] ?? null, $nameserver['ipv6'] ?? null], fn (mixed $address): bool => is_string($address) && $address !== ''));

        return ['hostname' => (string) ($nameserver['hostname'] ?? ''), 'use' => $use, 'shared' => ($nameserver['shared'] ?? false) === true, 'addresses' => $addresses];
    }
}
