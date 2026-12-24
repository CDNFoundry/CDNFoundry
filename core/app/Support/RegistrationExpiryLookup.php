<?php

namespace App\Support;

use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use Throwable;

/**
 * Looks up when a domain registration expires over RDAP, the registry's JSON lookup service, using the
 * IANA bootstrap list to find the registry for the TLD. Only the expiry date is read and kept. This runs
 * in a queue worker, never in a web request, and a TLD without an RDAP service is reported as unsupported.
 */
class RegistrationExpiryLookup
{
    private const BOOTSTRAP_URL = 'https://data.iana.org/rdap/dns.json';

    /** @return array{status: 'found'|'unsupported'|'unknown', expires: ?CarbonImmutable} */
    public function lookup(string $name): array
    {
        $name = DomainName::normalize($name);
        $labels = explode('.', $name);
        try {
            $base = $this->registryBase(end($labels));
            if ($base === null) {
                return ['status' => 'unsupported', 'expires' => null];
            }
            // The registered name can be a parent of a subdomain zone, so a bounded number of parents is tried.
            for ($attempt = 0; $attempt < 3 && count($labels) >= 2; $attempt++, array_shift($labels)) {
                $response = Http::timeout(8)->withoutRedirecting()->accept('application/rdap+json')
                    ->get($base.'domain/'.implode('.', $labels));
                if ($response->status() === 404) {
                    continue;
                }
                if (! $response->successful() || strlen($response->body()) > 262144) {
                    return ['status' => 'unknown', 'expires' => null];
                }
                foreach ((array) $response->json('events', []) as $event) {
                    if (($event['eventAction'] ?? null) === 'expiration' && is_string($event['eventDate'] ?? null)) {
                        return ['status' => 'found', 'expires' => CarbonImmutable::parse($event['eventDate'])->utc()];
                    }
                }

                return ['status' => 'unknown', 'expires' => null];
            }

            return ['status' => 'unknown', 'expires' => null];
        } catch (Throwable) {
            return ['status' => 'unknown', 'expires' => null];
        }
    }

    /**
     * What the registry publishes about a registration: registrar, dates, status and nameservers. Contacts are not read.
     * Throws nothing; a registry that does not answer is reported as unknown. `$deadline`, on the monotonic clock in
     * nanoseconds, ends the reading.
     *
     * @return array<string, mixed>
     */
    public function details(string $name, ?int $deadline = null): array
    {
        $left = fn (): float => $deadline === null ? 8.0 : min(8.0, ($deadline - hrtime(true)) / 1_000_000_000);
        $labels = explode('.', DomainName::normalize($name));
        try {
            $base = $this->registryBase(end($labels), max(1.0, $left()));
            if ($base === null) {
                return ['state' => 'unsupported'];
            }
            for ($attempt = 0; $attempt < 3 && count($labels) >= 2; $attempt++, array_shift($labels)) {
                if ($left() < 0.5) {
                    break;
                }
                $registered = implode('.', $labels);
                $response = Http::timeout($left())->withoutRedirecting()->accept('application/rdap+json')->get($base.'domain/'.$registered);
                if ($response->status() === 404) {
                    continue;
                }
                if (! $response->successful() || strlen($response->body()) > 262144 || ! is_array($response->json())) {
                    break;
                }
                $events = collect((array) $response->json('events', []))->filter(fn (mixed $event): bool => is_array($event) && is_string($event['eventAction'] ?? null) && is_string($event['eventDate'] ?? null))
                    ->pluck('eventDate', 'eventAction');
                $registrar = collect((array) $response->json('entities', []))->first(fn (mixed $entity): bool => in_array('registrar', (array) ($entity['roles'] ?? []), true));
                $fullName = collect((array) ($registrar['vcardArray'][1] ?? []))->first(fn (mixed $field): bool => ($field[0] ?? null) === 'fn')[3] ?? null;
                $text = fn (mixed $value): ?string => is_string($value) && $value !== '' ? mb_substr($value, 0, 200) : null;

                return [
                    'state' => 'found', 'name' => $registered, 'registrar' => $text($fullName),
                    'created' => $text($events->get('registration')), 'changed' => $text($events->get('last changed')), 'expires' => $text($events->get('expiration')),
                    'statuses' => collect((array) $response->json('status', []))->map($text)->filter()->take(10)->values()->all(),
                    'nameservers' => collect((array) $response->json('nameservers', []))->map(fn (mixed $server): ?string => $text(is_array($server) ? strtolower((string) ($server['ldhName'] ?? '')) : null))->filter()->take(12)->values()->all(),
                ];
            }
        } catch (Throwable) {
            // Reported below.
        }

        return ['state' => 'unknown'];
    }

    /** The registry's HTTPS base URL for the TLD, or null when it publishes no RDAP service. */
    private function registryBase(string $tld, float $timeout = 10): ?string
    {
        $services = Cache::remember('rdap-bootstrap', now()->addDay(), function () use ($timeout): array {
            $json = Http::timeout(min(10, $timeout))->get(self::BOOTSTRAP_URL)->throw()->json('services');

            return is_array($json) ? $json : [];
        });
        foreach ($services as $service) {
            if (! in_array($tld, $service[0] ?? [], true)) {
                continue;
            }
            foreach ($service[1] ?? [] as $url) {
                $parts = parse_url((string) $url);
                $host = $parts['host'] ?? '';
                if (($parts['scheme'] ?? '') === 'https' && str_contains($host, '.') && filter_var($host, FILTER_VALIDATE_IP) === false) {
                    return rtrim((string) $url, '/').'/';
                }
            }
        }

        return null;
    }
}
