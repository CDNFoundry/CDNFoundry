<?php

namespace App\Support\Internet;

use App\Support\NetworkAddress;
use App\Support\RegistrationExpiryLookup;
use Illuminate\Support\Facades\Cache;

/**
 * Who holds an address, a network, an AS number or a domain, from the registry itself over RDAP. IANA's lists say which of the
 * five regional registries to ask. People are not read: only the organisation, the country and the dates.
 */
final class Registry
{
    public const HOSTS = ['rdap.afrinic.net', 'rdap.apnic.net', 'rdap.arin.net', 'rdap.lacnic.net', 'rdap.db.ripe.net'];

    private const NAMES = ['rdap.afrinic.net' => 'AFRINIC', 'rdap.apnic.net' => 'APNIC', 'rdap.arin.net' => 'ARIN', 'rdap.lacnic.net' => 'LACNIC', 'rdap.db.ripe.net' => 'RIPE NCC'];

    public function __construct(private readonly PublicSource $source, private readonly RegistrationExpiryLookup $domains) {}

    /**
     * @return array<string, mixed> `state` is found, not_found or unavailable
     */
    public function read(string $kind, string $value): array
    {
        if ($kind === 'host') {
            $details = $this->domains->details($value);

            return $details['state'] === 'found' ? $details : ['state' => $details['state'] === 'unsupported' ? 'unsupported' : 'unavailable'];
        }
        try {
            $base = $this->registry($kind, $value);
            if ($base === null) {
                return ['state' => 'not_found'];
            }
            $data = $this->source->json($base.($kind === 'asn' ? 'autnum/'.substr($value, 2) : 'ip/'.$value));

            return $data === null ? ['state' => 'not_found', 'registry' => self::NAMES[parse_url($base, PHP_URL_HOST)]] : self::present($data, self::NAMES[parse_url($base, PHP_URL_HOST)]);
        } catch (PublicSourceException $exception) {
            return ['state' => 'unavailable', 'reason' => $exception->reason];
        }
    }

    /** @return array<string, mixed> */
    public static function present(array $data, string $registry): array
    {
        $text = fn (mixed $value): ?string => is_scalar($value) && (string) $value !== '' ? mb_substr((string) $value, 0, 200) : null;
        $events = collect((array) ($data['events'] ?? []))->filter(fn (mixed $event): bool => is_array($event) && is_string($event['eventAction'] ?? null))->pluck('eventDate', 'eventAction');
        $holder = collect((array) ($data['entities'] ?? []))->filter(fn (mixed $entity): bool => is_array($entity) && in_array('registrant', (array) ($entity['roles'] ?? []), true))
            ->map(fn (array $entity): ?string => collect((array) ($entity['vcardArray'][1] ?? []))->first(fn (mixed $field): bool => is_array($field) && ($field[0] ?? null) === 'fn')[3] ?? null)
            ->first(fn (mixed $name): bool => is_string($name) && $name !== '');
        $networks = collect((array) ($data['cidr0_cidrs'] ?? []))->filter(fn (mixed $network): bool => is_array($network))->map(fn (array $network): string => ($network['v4prefix'] ?? $network['v6prefix'] ?? '').'/'.($network['length'] ?? ''))
            ->filter(fn (string $network): bool => preg_match('#^[0-9a-fA-F.:]+/\d{1,3}$#', $network) === 1)->take(10)->values()->all();

        return array_filter([
            'state' => 'found', 'registry' => $registry, 'handle' => $text($data['handle'] ?? null), 'name' => $text($data['name'] ?? null), 'holder' => $text($holder), 'type' => $text($data['type'] ?? null),
            // The registries do not all publish a country, and a missing one is not guessed.
            'country' => preg_match('/^[A-Z]{2}$/', (string) $text($data['country'] ?? null)) === 1 ? $data['country'] : null,
            'range' => isset($data['startAddress'], $data['endAddress']) ? $text($data['startAddress']).' - '.$text($data['endAddress']) : null, 'networks' => $networks === [] ? null : $networks,
            'registered' => $text($events->get('registration')), 'changed' => $text($events->get('last changed')),
        ], fn (mixed $value): bool => $value !== null);
    }

    /** The HTTPS address of the registry that IANA names, only when it is one of the five known ones. */
    private function registry(string $kind, string $value): ?string
    {
        $list = $kind === 'asn' ? 'asn' : (str_contains($value, ':') ? 'ipv6' : 'ipv4');
        $services = Cache::remember("rdap-registries:{$list}", now()->addDay(), fn (): array => (array) ($this->source->json("https://data.iana.org/rdap/{$list}.json")['services'] ?? throw new PublicSourceException('not_readable')));
        $best = [-1, null];
        foreach ($services as $service) {
            foreach ((array) ($service[0] ?? []) as $range) {
                $width = $kind === 'asn' ? self::asnMatch((int) substr($value, 2), (string) $range) : self::networkMatch($value, (string) $range);
                if ($width > $best[0]) {
                    $url = collect((array) ($service[1] ?? []))->first(fn (mixed $url): bool => is_string($url) && str_starts_with($url, 'https://') && in_array(parse_url($url, PHP_URL_HOST), self::HOSTS, true));
                    $best = [$width, $url];
                }
            }
        }

        return $best[1] === null ? null : rtrim($best[1], '/').'/';
    }

    private static function asnMatch(int $asn, string $range): int
    {
        [$first, $last] = array_pad(explode('-', $range), 2, $range);

        return $asn >= (int) $first && $asn <= (int) $last ? 0 : -1;
    }

    private static function networkMatch(string $value, string $range): int
    {
        return NetworkAddress::inCidr(explode('/', $value)[0], $range) ? (int) (explode('/', $range)[1] ?? 0) : -1;
    }
}
