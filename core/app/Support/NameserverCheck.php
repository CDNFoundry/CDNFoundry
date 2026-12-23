<?php

namespace App\Support;

use App\Models\NameserverAddressProbe;
use App\Models\PlatformDnsSetting;

/**
 * Nameserver addresses that are about to be saved and have not been seen answering for the platform zone from outside
 * the control plane. An edge asks them, as a task, so no web request waits for DNS: a first look reports "waiting" and
 * the answer counts for the next attempt. Addresses already saved were accepted before and are not asked again.
 */
final class NameserverCheck
{
    public const STATUSES = [
        'waiting' => 'Asked, no answer yet',
        'no_answer' => 'Did not answer correctly',
        'no_edge' => 'No edge can ask it',
    ];

    /**
     * @param  array<string, mixed>  $settings  validated DNS identity input
     * @return list<array{field: string, address: string, status: string}>
     */
    public static function unanswered(array $settings): array
    {
        $current = PlatformDnsSetting::query()->find(1);
        $stored = $current === null ? [] : [...$current->nameservers, ...collect($current->customer_nameserver_pairs ?? [])->flatten(1)->all()];
        $saved = collect($stored)
            ->flatMap(fn (array $nameserver): array => [$nameserver['ipv4'] ?? null, $nameserver['ipv6'] ?? null])
            ->filter()->map(fn (string $address): string => NameserverAddressProbe::canonical($address))->all();
        // Ask for the zone the DNS nodes serve now. Before the first save there is none, so nothing can answer for IPv4
        // yet; an IPv6 glue address is still only taken once it answers, as broken IPv6 glue slows every lookup.
        $zone = rtrim((string) ($current->platform_domain ?? $settings['platform_domain'] ?? ''), '.');
        $families = $current === null ? ['ipv6'] : ['ipv4', 'ipv6'];

        $addresses = [];
        foreach ($settings['nameservers'] ?? [] as $index => $nameserver) {
            foreach ($families as $family) {
                $addresses[] = ["nameservers.$index.$family", $nameserver[$family] ?? null];
            }
        }
        foreach ($settings['customer_nameserver_pairs'] ?? [] as $pair => $nameservers) {
            foreach ($nameservers as $index => $nameserver) {
                foreach ($families as $family) {
                    $addresses[] = ["customer_nameserver_pairs.$pair.$index.$family", $nameserver[$family] ?? null];
                }
            }
        }

        $unanswered = [];
        foreach ($addresses as [$field, $address]) {
            if (! is_string($address) || $address === '') {
                continue;
            }
            $canonical = NameserverAddressProbe::canonical($address);
            if (in_array($canonical, $saved, true) || isset($unanswered[$canonical]) || NameserverAddressProbe::isAnswering($canonical)) {
                continue;
            }
            $failed = NameserverAddressProbe::query()->where('address', $canonical)->where('status', 'failed')->where('last_error', '!=', 'no_edge_available')->exists();
            $asked = $zone !== '' && NameserverAddressProbe::request($canonical, $zone);
            $unanswered[$canonical] = ['field' => $field, 'address' => $address, 'status' => match (true) {
                ! $asked => 'no_edge',
                $failed => 'no_answer',
                default => 'waiting',
            }];
        }

        return array_values($unanswered);
    }

    /** @param list<array{field: string, address: string, status: string}> $unanswered */
    public static function describe(array $unanswered): string
    {
        return 'Not seen answering DNS for the platform zone: '.collect($unanswered)
            ->map(fn (array $row): string => $row['address'].' ('.lcfirst(self::STATUSES[$row['status']]).')')->implode(', ').'.';
    }
}
