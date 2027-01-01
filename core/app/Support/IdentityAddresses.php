<?php

namespace App\Support;

use App\Models\AuditLog;
use App\Models\Edge;
use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\DB;
use Throwable;

/**
 * Remembers from which addresses each host uses its identity. A copied identity works from anywhere, so its first use from an
 * address this host never had is worth a look. The list is a few addresses long and is written at most once an hour per address.
 *
 * Stored in `edges.identity_addresses`: {"since": timestamp, "addresses": {"<address or IPv6 /64>": [first, last, new]}}.
 */
final class IdentityAddresses
{
    /** A host reaches the control plane over IPv4, IPv6, or a tunnel. What it uses in its first day is its own. */
    private const LEARNING_SECONDS = 86400;

    private const KEPT = 16;

    private const FORGOTTEN_SECONDS = 30 * 86400;

    public static function record(Edge $edge, ?string $remote): void
    {
        $address = self::normalize($remote);
        if ($address === null) {
            return;
        }
        try {
            if (! Cache::add("edge-identity-address:{$edge->id}:{$address}", 1, 3600)) {
                return;
            }
            $new = DB::transaction(fn (): bool => self::remember($edge, $address));
            if ($new) {
                AuditLog::record(null, 'edge.identity_new_address', $edge, ['address' => $address], $remote);
            }
        } catch (Throwable $exception) {
            // Watching an identity never stops the host that uses it.
            report($exception);
        }
    }

    private static function remember(Edge $edge, string $address): bool
    {
        $locked = Edge::withHubs()->lockForUpdate()->find($edge->id, ['id', 'identity_addresses']);
        if ($locked === null) {
            return false;
        }
        $now = now()->getTimestamp();
        $list = $locked->identity_addresses ?? ['since' => $now, 'addresses' => []];
        $known = array_filter($list['addresses'], fn (array $seen): bool => $seen[1] > $now - self::FORGOTTEN_SECONDS);
        $new = false;
        if (isset($known[$address])) {
            $known[$address][1] = $now;
        } else {
            $new = $list['since'] < $now - self::LEARNING_SECONDS && ! self::registered($edge, $address);
            $known[$address] = [$now, $now, $new];
        }
        uasort($known, fn (array $a, array $b): int => $b[1] <=> $a[1]);
        // Not an edit of the host: its timestamps and its revision stay as they are.
        DB::table('edges')->where('id', $edge->id)->update(['identity_addresses' => json_encode(['since' => $list['since'], 'addresses' => array_slice($known, 0, self::KEPT, true)], JSON_THROW_ON_ERROR)]);

        return $new;
    }

    /** An address the host serves visitors on belongs to it. */
    private static function registered(Edge $edge, string $address): bool
    {
        return $edge->poolEndpoints()->toBase()->get(['ipv4', 'ipv6'])->flatMap(fn (object $endpoint): array => array_values((array) $endpoint))
            ->contains(fn (?string $own): bool => self::normalize($own) === $address);
    }

    /**
     * Hosts whose identity was first used from a new address since the given time.
     *
     * @return array<string, string> id => name
     */
    public static function newSince(CarbonImmutable $since): array
    {
        $hosts = [];
        foreach (Edge::withHubs()->whereNotNull('identity_addresses')->orderBy('id')->limit(1000)->get(['id', 'name', 'identity_addresses']) as $edge) {
            /** @var array<string, array{0: int, 1: int, 2: bool}> $addresses */
            $addresses = $edge->identity_addresses['addresses'] ?? [];
            foreach ($addresses as $seen) {
                if ($seen[2] && $seen[0] >= $since->getTimestamp()) {
                    $hosts[$edge->id] = $edge->name;
                }
            }
        }

        return $hosts;
    }

    /** An IPv6 host changes the last half of its address by itself, so its /64 counts as one address. */
    private static function normalize(?string $address): ?string
    {
        $packed = $address === null ? false : @inet_pton($address);
        if ($packed === false) {
            return null;
        }

        return strlen($packed) === 4 ? inet_ntop($packed) : inet_ntop(substr($packed, 0, 8).str_repeat("\0", 8)).'/64';
    }
}
