<?php

namespace App\Support\Internet;

use App\Models\NetworkEvent;
use App\Models\NetworkIncident;
use App\Models\NetworkMeasurement;
use App\Models\NetworkRoute;
use App\Support\GeoVocabulary;
use App\Support\RecordDetail;

/** The stored results of Internet Intelligence as labelled rows, for the detail sheets and the lookup page. */
final class InternetDetail
{
    public const RPKI = ['valid' => 'Valid', 'invalid' => 'Invalid', 'unknown' => 'No ROA'];

    public const RPKI_TONES = ['valid' => 'success', 'invalid' => 'danger', 'unknown' => 'warning'];

    public const CONFIDENCE_TONES = ['high' => 'danger', 'medium' => 'warning', 'low' => 'neutral'];

    /** @return list<array{title: string, rows: list<array<string, mixed>>, text?: string}> */
    public static function measurement(NetworkMeasurement $row): array
    {
        $result = $row->result ?? [];
        $sections = [['title' => 'Measurement', 'rows' => self::rows([
            ['Result', self::outcome($row)],
            ['Why', $row->failure_reason === null ? null : (MeasurementData::FAILURES[$row->failure_reason] ?? 'The edge did not answer')],
            ['Edge', $row->edge_name.($row->region === '' ? '' : ", {$row->region}")],
            ['Host name', $row->host],
            ['Address', $row->address, 'code', true],
            ['Asked', $row->created_at->toIso8601String(), 'time'],
            ['Finished', $row->finished_at?->toIso8601String(), 'time'],
        ])]];
        foreach (['ping' => 'Ping', 'tcp' => 'TCP'] as $check => $title) {
            if (isset($result[$check])) {
                $given = $result[$check];
                $sections[] = ['title' => $title, 'rows' => self::rows([
                    ['Result', self::state($given)], ['Port', $given['port'] ?? null], ['Answers', isset($given['sent']) ? ($given['received'] ?? 0).' of '.$given['sent'] : null],
                    ['Average', self::ms($given['avg_ms'] ?? null)], ['Fastest', self::ms($given['min_ms'] ?? null)], ['Slowest', self::ms($given['max_ms'] ?? null)], ['Jitter', self::ms($given['jitter_ms'] ?? null)],
                ])];
            }
        }
        if (isset($result['http'])) {
            $http = $result['http'];
            $tls = $http['tls'] ?? null;
            $sections[] = ['title' => 'HTTP and TLS', 'rows' => self::rows([
                ['Result', self::state($http)], ['Status code', $http['status_code'] ?? null], ['First byte', self::ms($http['first_byte_ms'] ?? null)], ['Connect', self::ms($http['connect_ms'] ?? null)],
                ['Certificate', $tls === null ? null : MeasurementData::TLS[$tls['state']]], ['Issuer', $tls['issuer'] ?? null], ['Expires', $tls['expires_at'] ?? null, 'time'],
                ['TLS version', $tls['version'] ?? null], ['Handshake', self::ms($tls['handshake_ms'] ?? null)],
            ])];
        }
        if (isset($result['dns'])) {
            $dns = $result['dns'];
            $sections[] = ['title' => 'DNS', 'rows' => self::rows([
                ['Result', self::state($dns)], ['Answer code', $dns['code'] ?? null], ['Time', self::ms($dns['ms'] ?? null)],
                ['DNSSEC', ['validated' => 'Validated', 'not_validated' => 'Not validated', 'invalid' => 'Invalid'][$dns['dnssec'] ?? ''] ?? null], ['Addresses', $dns['addresses'] ?? null, 'list'],
            ])];
        }
        if (isset($result['mtu'])) {
            $sections[] = ['title' => 'Path MTU', 'rows' => self::rows([['Result', self::state($result['mtu'])], ['Largest packet', isset($result['mtu']['bytes']) ? "{$result['mtu']['bytes']} bytes" : null]])];
        }
        if (isset($result['trace'])) {
            $sections[] = ['title' => 'Path', 'rows' => self::rows([['Result', self::state($result['trace'])], ['Routers', self::hops($result['trace']['hops'] ?? []), 'list']])];
        }

        return $sections;
    }

    public static function outcome(NetworkMeasurement $row): string
    {
        return match (true) {
            $row->status === 'pending' => 'Waiting for the edge',
            $row->status === 'failed' => 'Not measured',
            $row->reachable === true => 'Answers',
            $row->reachable === false => 'No answer',
            default => 'Not known',
        };
    }

    public static function tone(NetworkMeasurement $row): string
    {
        return $row->status !== 'completed' || $row->reachable === null ? 'neutral' : ($row->reachable ? 'success' : 'danger');
    }

    /** What was measured, what is concluded from it, and the rows behind it, always as separate parts. */
    public static function incident(NetworkIncident $incident): array
    {
        $measurements = NetworkMeasurement::query()->whereIn('id', $incident->evidence['measurements'] ?? [])->orderBy('id')->limit(20)->get()
            ->map(fn (NetworkMeasurement $row): string => "{$row->edge_name} over IPv{$row->family}, {$row->created_at->format('Y-m-d H:i')} UTC")->all();
        $routes = NetworkRoute::query()->whereIn('id', $incident->evidence['routes'] ?? [])->orderBy('id')->limit(20)->get()
            ->map(fn (NetworkRoute $route): string => RoutingSources::NAMES[$route->source].": {$route->resource}, {$route->last_seen_at->format('Y-m-d H:i')} UTC")->all();
        $events = NetworkEvent::query()->whereIn('id', $incident->evidence['events'] ?? [])->orderBy('id')->limit(20)->get()
            ->map(fn (NetworkEvent $event): string => RoutingSources::NAMES[$event->source].': '.NetworkEvent::LABELS[$event->kind]." ({$event->resource}), {$event->occurred_at->format('Y-m-d H:i')} UTC")->all();

        return array_values(array_filter([
            ['title' => 'What was measured', 'rows' => self::rows([['Facts', $incident->facts, 'list']])],
            ['title' => 'Likely cause', 'rows' => [], 'text' => $incident->inference],
            ['title' => 'Incident', 'rows' => self::rows([
                ['Problem', NetworkIncident::LABELS[$incident->kind] ?? $incident->kind], ['Confidence', ucfirst($incident->confidence)],
                ['Started', $incident->started_at->toIso8601String(), 'time'], ['Last seen', $incident->last_seen_at->toIso8601String(), 'time'], ['Recovered', $incident->recovered_at?->toIso8601String(), 'time'],
            ])],
            ['title' => 'Evidence', 'rows' => self::rows([['Measurements', $measurements, 'list'], ['Routing', $routes, 'list'], ['Routing changes', $events, 'list']])],
        ], fn (array $section): bool => $section['rows'] !== [] || isset($section['text'])));
    }

    /** @return list<array{title: string, rows: list<array<string, mixed>>}> */
    public static function event(NetworkEvent $event): array
    {
        $detail = $event->detail;
        // RPKI states are words, AS numbers are numbers.
        $shown = fn (mixed $value): mixed => is_array($value) ? array_map(fn (int $asn): string => "AS{$asn}", $value) : (self::RPKI[$value ?? ''] ?? null);
        $kind = is_array($detail['before'] ?? null) || is_array($detail['after'] ?? null) ? 'chips' : 'text';

        return [['title' => 'Change', 'rows' => self::rows([
            ['Network', $event->resource, 'code', true], ['Seen by', RoutingSources::NAMES[$event->source] ?? $event->source], ['Seen', $event->occurred_at->toIso8601String(), 'time'],
            ['Before', $shown($detail['before'] ?? null), $kind], ['After', $shown($detail['after'] ?? null), $kind], ['Origin AS', $shown($detail['origins'] ?? null), 'chips'],
            ['New upstreams', $shown($detail['gained'] ?? null), 'chips'], ['Lost upstreams', $shown($detail['lost'] ?? null), 'chips'], ['Networks', $detail['networks'] ?? null, 'list'],
            ['Changes', isset($detail['changes'], $detail['hours']) ? "{$detail['changes']} in {$detail['hours']} hours" : null],
        ])]];
    }

    /**
     * One observation of one route collection, from a lookup or from the stored history.
     *
     * @param  array<string, mixed>  $route
     * @return list<array<string, mixed>>
     */
    public static function route(array $route): array
    {
        if ($route['state'] === 'unavailable') {
            return self::rows([['State', 'No answer'], ['Why', PublicSourceException::LABELS[$route['reason']] ?? null]]);
        }
        $seen = $route['seen'] === null ? null : number_format($route['seen']);

        return self::rows([
            ['Resource', $route['resource'], 'code', true], ['State', $route['state'] === 'announced' ? 'Announced' : 'Not announced'], ['Covered by', $route['covering_prefix'], 'code'],
            ['Origin AS', array_map(fn (int $asn): string => "AS{$asn}", $route['origins']), 'chips'],
            ['RPKI', self::RPKI[$route['rpki_state'] ?? ''] ?? null],
            ['ROAs', array_map(fn (array $roa): string => "AS{$roa['origin']}: {$roa['prefix']}, up to /{$roa['max_length']}", $route['roas']), 'list'],
            ['Upstreams', array_map(fn (array $upstream): string => "AS{$upstream['asn']}, ".round($upstream['share']).'% of paths', $route['upstreams']), 'list'],
            ['Seen by', $seen === null ? null : ($route['observers'] === null ? "{$seen} networks" : "{$seen} of ".number_format($route['observers']).' networks')],
            ['AS paths', $route['paths'], 'list'],
            [str_starts_with($route['resource'], 'AS') ? 'Announced networks' : 'More specific networks', $route['networks'], 'list'],
        ]);
    }

    /**
     * @param  array<string, mixed>  $registry
     * @return list<array<string, mixed>>
     */
    public static function registry(array $registry): array
    {
        if ($registry['state'] !== 'found') {
            return self::rows([['State', ['not_found' => 'No entry', 'unsupported' => 'This registry publishes no registration service'][$registry['state']] ?? 'No answer'],
                ['Why', PublicSourceException::LABELS[$registry['reason'] ?? ''] ?? null]]);
        }

        return self::rows([
            ['Registry', $registry['registry'] ?? null], ['Name', $registry['name'] ?? null], ['Holder', $registry['holder'] ?? null], ['Registrar', $registry['registrar'] ?? null],
            ['Country', isset($registry['country']) ? GeoVocabulary::countryName($registry['country']) : null], ['Handle', $registry['handle'] ?? null, 'code'], ['Type', isset($registry['type']) ? ucfirst(strtolower($registry['type'])) : null],
            ['Range', $registry['range'] ?? null, 'code'], ['Networks', $registry['networks'] ?? null, 'list'],
            ['Registered', self::day($registry['registered'] ?? $registry['created'] ?? null)], ['Last changed', self::day($registry['changed'] ?? null)], ['Expires', self::day($registry['expires'] ?? null)],
            ['Status', $registry['statuses'] ?? null, 'chips'], ['Nameservers', $registry['nameservers'] ?? null, 'list'],
        ]);
    }

    /** @param array<string, mixed>|null $check */
    public static function state(?array $check): ?string
    {
        return $check === null ? null : (MeasurementData::STATES[$check['state']] ?? 'Not measured');
    }

    public static function ms(int|float|null $value): ?string
    {
        return $value === null ? null : number_format($value, $value < 10 ? 1 : 0).' ms';
    }

    private static function day(?string $value): ?string
    {
        return $value === null ? null : substr($value, 0, 10);
    }

    /** @return list<string> */
    private static function hops(array $hops): array
    {
        return array_map(fn (array $hop): string => "{$hop['ttl']}. ".(isset($hop['address']) ? $hop['address'].', '.self::ms($hop['ms']) : 'No answer'), $hops);
    }

    /**
     * @param  list<array<int, mixed>>  $given  label, value, kind and whether it can be copied
     * @return list<array<string, mixed>>
     */
    private static function rows(array $given): array
    {
        return array_values(array_map(fn (array $row): array => [...RecordDetail::row($row[0], is_int($row[1]) ? (string) $row[1] : $row[1], $row[2] ?? 'text', $row[3] ?? false), 'collapse' => 12],
            array_filter($given, fn (array $row): bool => ! in_array($row[1], [null, '', []], true))));
    }
}
