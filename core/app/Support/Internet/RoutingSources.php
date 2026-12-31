<?php

namespace App\Support\Internet;

use App\Support\NetworkAddress;
use Carbon\CarbonImmutable;
use Throwable;

/**
 * How the Internet routes a network or an AS number, read from two independent public collections of routing tables: RIPE RIS,
 * through RIPEstat, and RouteViews. Both give the same typed observation. A source without a complete answer throws, so missing
 * sight is never read as a missing route.
 */
class RoutingSources
{
    public const NAMES = ['ris' => 'RIPE RIS', 'routeviews' => 'RouteViews'];

    private const RIPESTAT = 'https://stat.ripe.net/data/';

    private const ROUTEVIEWS = 'https://api.routeviews.org/guest/';

    /** The live table must be this recent to be believed when it shows nothing. */
    private const LIVE_MINUTES = 60;

    private const NETWORKS = 200;

    public function __construct(private readonly PublicSource $source) {}

    /**
     * @param  string  $resource  an address, a network, or an AS number as AS64500
     * @return array{resource: string, state: string, covering_prefix: ?string, origins: list<int>, upstreams: list<array{asn: int, share: float}>, networks: list<string>, paths: list<string>, seen: ?int, observers: ?int, rpki_state: ?string, roas: list<array{origin: int, prefix: string, max_length: int}>, observed_at: string}
     *
     * @throws PublicSourceException
     */
    public function read(string $source, string $resource): array
    {
        $asn = str_starts_with($resource, 'AS') ? (int) substr($resource, 2) : null;

        return match ($source) {
            'ris' => $asn === null ? $this->risNetwork($resource) : $this->risAsn($asn),
            'routeviews' => $asn === null ? $this->routeViewsNetwork($resource) : $this->routeViewsAsn($asn),
            default => throw new PublicSourceException('refused'),
        };
    }

    private function risNetwork(string $resource): array
    {
        $status = $this->ripestat('routing-status', ['resource' => $resource]);
        $network = (string) ($status['resource'] ?? $resource);
        if (! self::isNetwork($network)) {
            throw new PublicSourceException('not_readable');
        }
        $visibility = $status['visibility'][str_contains($network, ':') ? 'v6' : 'v4'] ?? [];
        $observers = (int) ($visibility['total_ris_peers'] ?? 0);
        $live = $this->ripestat('looking-glass', ['resource' => $network]);
        $peers = [];
        foreach ((array) ($live['rrcs'] ?? []) as $collector) {
            foreach ((array) ($collector['peers'] ?? []) as $peer) {
                if (($peer['prefix'] ?? null) === $network) {
                    $peers[] = (string) ($peer['as_path'] ?? '');
                }
            }
        }
        if ($peers === []) {
            // Silence is only a withdrawal when the live table is current and normally sees this many networks.
            try {
                $latest = CarbonImmutable::parse((string) ($live['latest_time'] ?? ''), 'UTC');
            } catch (Throwable) {
                throw new PublicSourceException('not_readable');
            }
            if (! isset($live['rrcs'], $live['latest_time']) || $latest->lt(now('UTC')->subMinutes(self::LIVE_MINUTES)) || $observers === 0) {
                throw new PublicSourceException('stale');
            }
        }
        $covering = collect((array) ($status['less_specifics'] ?? []))->pluck('prefix')->filter(self::isNetwork(...))->sortByDesc(fn (string $prefix): int => (int) explode('/', $prefix)[1])->first();
        $seen = self::paths($peers);
        [$state, $roas] = $this->rpki($network, $seen['origins']);

        return ['resource' => $network, 'state' => $peers === [] ? 'not_announced' : 'announced', 'covering_prefix' => $covering, 'origins' => $seen['origins'], 'upstreams' => $seen['upstreams'],
            'networks' => self::networks(collect((array) ($status['more_specifics'] ?? []))->pluck('prefix')->all()), 'paths' => $seen['paths'],
            'seen' => count($peers), 'observers' => max($observers, count($peers)), 'rpki_state' => $state, 'roas' => $roas, 'observed_at' => now()->toIso8601String()];
    }

    private function risAsn(int $asn): array
    {
        $status = $this->ripestat('routing-status', ['resource' => "AS{$asn}"]);
        $visibility = $status['visibility'] ?? null;
        if (! isset($visibility['v4']['total_ris_peers'], $visibility['v6']['total_ris_peers'])) {
            throw new PublicSourceException('not_readable');
        }
        $version = $visibility['v4']['ris_peers_seeing'] >= $visibility['v6']['ris_peers_seeing'] ? 'v4' : 'v6';
        $seen = (int) $visibility[$version]['ris_peers_seeing'];
        $announced = $this->ripestat('announced-prefixes', ['resource' => "AS{$asn}"]);
        if (! is_array($announced['prefixes'] ?? null)) {
            throw new PublicSourceException('not_readable');
        }
        $neighbours = collect((array) ($this->ripestat('asn-neighbours', ['resource' => "AS{$asn}"])['neighbours'] ?? []))->filter(fn (mixed $row): bool => is_array($row) && ($row['type'] ?? null) === 'left' && is_int($row['asn'] ?? null));
        $power = max(1, (int) $neighbours->sum('power'));

        return ['resource' => "AS{$asn}", 'state' => $seen === 0 && $announced['prefixes'] === [] ? 'not_announced' : 'announced', 'covering_prefix' => null, 'origins' => [],
            'upstreams' => $neighbours->map(fn (array $row): array => ['asn' => $row['asn'], 'share' => round(100 * (int) ($row['power'] ?? 0) / $power, 1)])->filter(fn (array $row): bool => $row['share'] >= 3)->sortByDesc('share')->take(20)->values()->all(),
            'networks' => self::networks(array_column($announced['prefixes'], 'prefix')), 'paths' => [], 'seen' => $seen, 'observers' => (int) $visibility[$version]['total_ris_peers'],
            'rpki_state' => null, 'roas' => [], 'observed_at' => now()->toIso8601String()];
    }

    private function routeViewsNetwork(string $resource): array
    {
        // It takes a network only, so an address is asked about as the smallest one.
        $asked = str_contains($resource, '/') ? $resource : $resource.(str_contains($resource, ':') ? '/128' : '/32');
        $rows = $this->source->json(self::ROUTEVIEWS."prefix/{$asked}") ?? [];
        if (! array_is_list($rows)) {
            throw new PublicSourceException('not_readable');
        }
        $rows = array_values(array_filter($rows, fn (mixed $row): bool => is_array($row) && self::isNetwork($row['prefix'] ?? null)));
        // An address is answered with the network that covers it; a network that is not announced is answered with a wider one.
        $network = str_contains($resource, '/') ? $resource : ($rows[0]['prefix'] ?? $asked);
        $exact = array_values(array_filter($rows, fn (array $row): bool => $row['prefix'] === $network));
        $peers = $roas = $states = [];
        foreach ($exact as $row) {
            foreach ((array) ($row['reporting_peers'] ?? []) as $peer) {
                $peers[] = (string) ($peer['as_path'] ?? '');
            }
            $states[] = ['valid' => 'valid', 'invalid' => 'invalid'][strtolower((string) ($row['rpki_state'] ?? ''))] ?? (str_starts_with(strtolower((string) ($row['rpki_state'] ?? '')), 'invalid') ? 'invalid' : 'unknown');
            $roas = [...$roas, ...self::roas((array) ($row['rpki_roas'] ?? []), 'asn')];
        }
        $seen = self::paths($peers);

        return ['resource' => $network, 'state' => $peers === [] ? 'not_announced' : 'announced',
            'covering_prefix' => $exact === [] ? ($rows[0]['prefix'] ?? null) : null, 'origins' => $seen['origins'], 'upstreams' => $seen['upstreams'], 'networks' => [], 'paths' => $seen['paths'],
            // RouteViews does not say how many of its peers could have answered.
            'seen' => count($peers), 'observers' => null, 'rpki_state' => $exact === [] ? null : self::worst($states), 'roas' => self::uniqueRoas($roas), 'observed_at' => now()->toIso8601String()];
    }

    private function routeViewsAsn(int $asn): array
    {
        $rows = $this->source->json(self::ROUTEVIEWS."asn/{$asn}") ?? [];
        if (! array_is_list($rows)) {
            throw new PublicSourceException('not_readable');
        }
        $networks = self::networks($rows);

        return ['resource' => "AS{$asn}", 'state' => $networks === [] ? 'not_announced' : 'announced', 'covering_prefix' => null, 'origins' => [], 'upstreams' => [], 'networks' => $networks, 'paths' => [],
            'seen' => null, 'observers' => null, 'rpki_state' => null, 'roas' => [], 'observed_at' => now()->toIso8601String()];
    }

    /** @return array<string, mixed> */
    private function ripestat(string $call, array $query): array
    {
        $answer = $this->source->json(self::RIPESTAT."{$call}/data.json?".http_build_query($query));
        if (($answer['status'] ?? null) !== 'ok' || ! is_array($answer['data'] ?? null)) {
            throw new PublicSourceException('refused');
        }

        return $answer['data'];
    }

    /**
     * The worst state over the origins: one origin without a right to announce the network is what matters.
     *
     * @param  list<int>  $origins
     * @return array{0: ?string, 1: list<array{origin: int, prefix: string, max_length: int}>}
     */
    private function rpki(string $network, array $origins): array
    {
        $states = $roas = [];
        // Several origins at once are rare. Two are checked, which keeps a reading within its number of questions.
        foreach (array_slice($origins, 0, 2) as $origin) {
            $data = $this->ripestat('rpki-validation', ['resource' => $origin, 'prefix' => $network]);
            $status = (string) ($data['status'] ?? '');
            $states[] = $status === 'valid' ? 'valid' : (str_starts_with($status, 'invalid') ? 'invalid' : 'unknown');
            $roas = [...$roas, ...self::roas((array) ($data['validating_roas'] ?? []), 'origin')];
        }

        return [$states === [] ? null : self::worst($states), self::uniqueRoas($roas)];
    }

    /** @param list<string> $states */
    private static function worst(array $states): string
    {
        return in_array('invalid', $states, true) ? 'invalid' : (in_array('unknown', $states, true) || $states === [] ? 'unknown' : 'valid');
    }

    /** @return list<array{origin: int, prefix: string, max_length: int}> */
    private static function roas(array $given, string $origin): array
    {
        return array_values(array_map(fn (array $roa): array => ['origin' => (int) $roa[$origin], 'prefix' => $roa['prefix'], 'max_length' => (int) ($roa['max_length'] ?? explode('/', $roa['prefix'])[1])],
            array_filter($given, fn (mixed $roa): bool => is_array($roa) && is_numeric($roa[$origin] ?? null) && self::isNetwork($roa['prefix'] ?? null))));
    }

    private static function uniqueRoas(array $roas): array
    {
        return array_slice(array_values(array_unique($roas, SORT_REGULAR)), 0, 20);
    }

    /**
     * @param  list<string>  $given
     * @return array{origins: list<int>, upstreams: list<array{asn: int, share: float}>, paths: list<string>}
     */
    public static function paths(array $given): array
    {
        $origins = $upstreams = $shown = [];
        $total = 0;
        foreach ($given as $path) {
            // An AS set stands for several networks at once, so it names no origin.
            $hops = array_values(array_filter(preg_split('/\s+/', trim($path)) ?: [], fn (string $hop): bool => ctype_digit($hop)));
            if ($hops === []) {
                continue;
            }
            $total++;
            $origin = (int) end($hops);
            $origins[$origin] = ($origins[$origin] ?? 0) + 1;
            $before = array_values(array_filter($hops, fn (string $hop): bool => (int) $hop !== $origin));
            if ($before !== []) {
                $upstreams[(int) end($before)] = ($upstreams[(int) end($before)] ?? 0) + 1;
            }
            $text = implode(' ', $hops);
            $shown[$text] = ($shown[$text] ?? 0) + 1;
        }
        arsort($origins);
        arsort($upstreams);
        arsort($shown);

        return ['origins' => array_slice(array_keys($origins), 0, 10),
            'upstreams' => collect($upstreams)->map(fn (int $count, int $asn): array => ['asn' => $asn, 'share' => round(100 * $count / $total, 1)])->filter(fn (array $row): bool => $row['share'] >= 3)->take(20)->values()->all(),
            'paths' => array_map(strval(...), array_slice(array_keys($shown), 0, 5))];
    }

    /** @return list<string> */
    private static function networks(array $given): array
    {
        $networks = array_values(array_unique(array_filter($given, self::isNetwork(...))));
        sort($networks, SORT_NATURAL);

        return array_slice($networks, 0, self::NETWORKS);
    }

    private static function isNetwork(mixed $value): bool
    {
        if (! is_string($value) || preg_match('#^([0-9a-fA-F.:]+)/(\d{1,3})$#', $value, $match) !== 1) {
            return false;
        }

        return NetworkAddress::inCidr($match[1], $value);
    }
}
