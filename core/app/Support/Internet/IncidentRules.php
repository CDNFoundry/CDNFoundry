<?php

namespace App\Support\Internet;

use App\Models\NetworkEvent;
use App\Models\NetworkIncident;
use App\Models\NetworkMeasurement;
use App\Models\NetworkRoute;
use App\Models\NetworkTarget;
use App\Support\NetworkAddress;
use App\Support\Notifications\EventPublisher;
use Illuminate\Support\Collection;
use Illuminate\Support\Facades\DB;

/**
 * Turns measurements and routes into incidents by fixed rules. A problem has to be seen several rounds in a row, and an incident
 * closes only on evidence that it is over: with no fresh data it stays as it is.
 *
 * Every rule answers a finding (the problem is there), false (measured, and it is not there) or null (not enough to say).
 */
final class IncidentRules
{
    private const LATENCY_FACTOR = 2.0;

    private const LATENCY_EXTRA_MS = 30.0;

    private const LATENCY_BASELINE_ROWS = 10;

    /** How near a routing change must be to be named beside a reachability problem. */
    private const RELATED_MINUTES = 90;

    public static function evaluate(NetworkTarget $target): void
    {
        $findings = [...($target->isMeasured() ? self::fromMeasurements($target) : []), ...self::fromRoutes($target)];
        foreach ($findings as $kind => $finding) {
            if ($finding === null) {
                continue;
            }
            $finding === false ? self::recover($target, $kind) : self::open($target, $kind, $finding);
        }
    }

    /** @return array<string, array<string, mixed>|false|null> */
    private static function fromMeasurements(NetworkTarget $target): array
    {
        $rounds = InternetIntelligence::setting('confirm_rounds');
        $since = now()->subMinutes($target->interval_minutes * ($rounds + 1) + 10);
        $rows = $target->measurements()->where('status', 'completed')->where('created_at', '>=', $since)->orderByDesc('id')->limit(500)->get();
        if ($rows->isEmpty()) {
            return [];
        }
        /** @var Collection<int, Collection<string, Collection<int, NetworkMeasurement>>> $series the last rounds of each edge, for each family */
        $series = $rows->groupBy('family')->map(fn (Collection $family): Collection => $family->groupBy('edge_id')->map(fn (Collection $edge): Collection => $edge->take($rounds)));
        $reach = $series->map(fn (Collection $edges): array => [
            'down' => $edges->filter(fn (Collection $last): bool => $last->count() >= $rounds && $last->every(fn (NetworkMeasurement $row): bool => $row->reachable === false)),
            'up' => $edges->filter(fn (Collection $last): bool => $last->first()->reachable === true),
        ]);
        $failed = $reach->filter(fn (array $side): bool => $side['down']->isNotEmpty() && $side['up']->isEmpty());
        $working = $reach->filter(fn (array $side): bool => $side['up']->isNotEmpty() && $side['down']->isEmpty());
        $partly = $reach->filter(fn (array $side): bool => $side['down']->isNotEmpty() && $side['up']->isNotEmpty());
        $answers = $reach->contains(fn (array $side): bool => $side['up']->isNotEmpty());
        // Recovered means that every family that was measured answers everywhere. Otherwise nothing is said.
        $clear = $working->count() === $reach->count() ? false : null;

        return [
            'unreachable' => $failed->isNotEmpty() && $working->isEmpty() && $partly->isEmpty() ? self::unreachable($target, $failed) : ($answers ? false : $clear),
            'family' => $failed->isNotEmpty() && ($working->isNotEmpty() || $partly->isNotEmpty()) ? self::family($target, $failed) : ($failed->isEmpty() && $answers && $reach->every(fn (array $side): bool => $side['up']->isNotEmpty()) ? false : null),
            'partly_unreachable' => $partly->isNotEmpty() ? self::partly($target, $partly) : $clear,
            'dns' => self::dns($series, $rounds),
            'tls' => self::tls($series, $rounds),
            'latency' => self::latency($target, $series, $rounds),
        ];
    }

    private static function unreachable(NetworkTarget $target, Collection $failed): array
    {
        $edges = $failed->flatMap(fn (array $side): Collection => $side['down']->keys())->unique()->count();
        [$facts, $stop] = self::pathFacts($failed);

        return self::withRouting($target, [
            'title' => "{$target->name()} does not answer from any edge", 'confidence' => $edges >= 3 ? 'high' : ($edges === 2 ? 'medium' : 'low'),
            'facts' => [...$facts, 'No edge that measured it had an answer.'],
            'inference' => $edges === 1 ? 'Only one edge measured it, so a problem near that edge cannot be told apart from one at the address.'
                : ($stop === null ? 'The problem is at the address or close to it.' : "The problem is at the address or behind {$stop}, the last router that several paths have in common."),
            'measurements' => self::ids($failed->flatMap(fn (array $side): Collection => $side['down']->values())),
        ]);
    }

    private static function family(NetworkTarget $target, Collection $failed): array
    {
        $version = $failed->keys()->first();
        $edges = $failed->first()['down']->count();
        [$facts] = self::pathFacts($failed);

        return self::withRouting($target, [
            'title' => "{$target->name()} does not answer over IPv{$version}", 'confidence' => $edges >= 2 ? 'high' : 'low',
            'facts' => [...$facts, 'The same name or address answers over IPv'.($version === 4 ? 6 : 4).'.'],
            'inference' => "The service itself runs. Its IPv{$version} address, route or firewall is the likely cause.",
            'measurements' => self::ids($failed->first()['down']),
        ]);
    }

    private static function partly(NetworkTarget $target, Collection $partly): array
    {
        [$facts, $stop] = self::pathFacts($partly);
        $up = $partly->flatMap(fn (array $side): Collection => $side['up']->values())->map(fn (Collection $last): string => $last->first()->edge_name)->unique()->values();
        $down = $partly->flatMap(fn (array $side): Collection => $side['down']->keys())->unique()->count();

        return self::withRouting($target, [
            'title' => "{$target->name()} does not answer from some edges", 'confidence' => $down >= 2 && $up->count() >= 2 ? 'high' : ($down + $up->count() >= 3 ? 'medium' : 'low'),
            'facts' => [...$facts, 'It answers from '.$up->implode(', ').'.'],
            'inference' => $stop === null ? 'The address works. The problem is on the way from the edges that have no answer, or it refuses their addresses.' : "The address works. The paths without an answer end behind {$stop}.",
            'measurements' => self::ids($partly->flatMap(fn (array $side): Collection => $side['down']->values())),
        ]);
    }

    /**
     * What each edge without an answer saw, and the public router where at least two of their paths stop.
     *
     * @return array{0: list<string>, 1: ?string}
     */
    private static function pathFacts(Collection $sides): array
    {
        $facts = $stops = [];
        foreach ($sides as $version => $side) {
            foreach ($side['down'] as $edge => $last) {
                $row = $last->first();
                $hop = collect($row->result['trace']['hops'] ?? [])->last(fn (array $hop): bool => isset($hop['address']))['address'] ?? null;
                $facts[] = "{$row->edge_name}: no answer over IPv{$version} in {$last->count()} rounds".($hop === null ? '.' : ", the path ends at {$hop}.");
                if ($hop !== null && ! NetworkAddress::isUnsafe($hop)) {
                    $stops[$hop][$edge] = true;
                }
            }
        }
        $common = collect($stops)->filter(fn (array $edges): bool => count($edges) >= 2)->sortByDesc(fn (array $edges): int => count($edges))->keys()->first();

        return [array_slice($facts, 0, 12), $common];
    }

    private static function dns(Collection $series, int $rounds): array|false|null
    {
        $last = $series->flatten(1)->map(fn (Collection $rows): Collection => $rows->filter(fn (NetworkMeasurement $row): bool => isset($row->result['dns'])));
        $last = $last->filter(fn (Collection $rows): bool => $rows->isNotEmpty());
        $bad = fn (NetworkMeasurement $row): bool => $row->result['dns']['state'] === 'failed' || ($row->result['dns']['dnssec'] ?? null) === 'invalid';
        $failing = $last->filter(fn (Collection $rows): bool => $rows->count() >= $rounds && $rows->every($bad));
        if ($failing->isEmpty()) {
            return $last->isNotEmpty() && $last->every(fn (Collection $rows): bool => ! $bad($rows->first())) ? false : null;
        }
        $invalid = $failing->every(fn (Collection $rows): bool => ($rows->first()->result['dns']['dnssec'] ?? null) === 'invalid');
        $answers = $failing->contains(fn (Collection $rows): bool => $rows->first()->reachable === true);

        return ['title' => ($failing->first()->first()->host ?? 'The name').($invalid ? ' fails DNSSEC validation' : ' does not resolve'), 'confidence' => $failing->count() >= 2 ? 'high' : 'low',
            'facts' => [...$failing->map(fn (Collection $rows): string => "{$rows->first()->edge_name}: ".(($rows->first()->result['dns']['dnssec'] ?? null) === 'invalid' ? 'the answer fails DNSSEC validation' : 'no usable answer').(isset($rows->first()->result['dns']['code']) ? " ({$rows->first()->result['dns']['code']})" : '').' in '.$rows->count().' rounds.')->take(12)->values()->all(),
                ...($answers ? ['Its last known address still answers.'] : [])],
            'inference' => ($invalid ? 'The signatures or the DS record of the zone are wrong.' : 'The nameservers of the zone or its delegation are the likely cause.').($answers ? ' The server behind the name works.' : ''),
            'measurements' => self::ids($failing)];
    }

    private static function tls(Collection $series, int $rounds): array|false|null
    {
        $last = $series->flatten(1)->map(fn (Collection $rows): Collection => $rows->filter(fn (NetworkMeasurement $row): bool => in_array($row->result['http']['state'] ?? null, ['answered', 'tls_failed', 'no_response'], true) && isset($row->result['http']['tls'])));
        $last = $last->filter(fn (Collection $rows): bool => $rows->isNotEmpty());
        $bad = fn (NetworkMeasurement $row): bool => $row->result['http']['tls']['state'] !== 'verified';
        $failing = $last->filter(fn (Collection $rows): bool => $rows->count() >= $rounds && $rows->every($bad));
        if ($failing->isEmpty()) {
            return $last->isNotEmpty() && $last->every(fn (Collection $rows): bool => ! $bad($rows->first())) ? false : null;
        }
        $states = $failing->map(fn (Collection $rows): string => $rows->first()->result['http']['tls']['state'])->unique();
        $everywhere = $failing->count() === $last->count();

        return ['title' => 'TLS fails: '.strtolower(MeasurementData::TLS[$states->first()] ?? $states->first()), 'confidence' => $failing->count() >= 2 ? 'high' : 'low',
            'facts' => [...$failing->map(fn (Collection $rows): string => "{$rows->first()->edge_name}: connected over IPv{$rows->first()->family}, then ".strtolower(MeasurementData::TLS[$rows->first()->result['http']['tls']['state']]).' in '.$rows->count().' rounds.')->take(12)->values()->all()],
            'inference' => $everywhere ? 'The network path works. The certificate or the TLS settings of the server are the cause.' : 'Other edges get a valid certificate. One of several servers, or something on the path of these edges, answers with another one.',
            'measurements' => self::ids($failing)];
    }

    private static function latency(NetworkTarget $target, Collection $series, int $rounds): array|false|null
    {
        $slow = collect();
        $facts = [];
        $compared = 0;
        foreach ($series as $version => $edges) {
            foreach ($edges as $edge => $last) {
                if ($last->count() < $rounds || $last->contains(fn (NetworkMeasurement $row): bool => $row->latency_ms === null)) {
                    continue;
                }
                $normal = $target->measurements()->where('edge_id', $edge)->where('family', $version)->whereNotNull('latency_ms')->where('id', '<', $last->min('id'))
                    ->where('created_at', '>=', now()->subDays(7))->orderByDesc('id')->limit(200)->pluck('latency_ms')->sort()->values();
                if ($normal->count() < self::LATENCY_BASELINE_ROWS) {
                    continue;
                }
                $compared++;
                $median = (float) $normal[intdiv($normal->count(), 2)];
                if ($last->every(fn (NetworkMeasurement $row): bool => $row->latency_ms > $median * self::LATENCY_FACTOR && $row->latency_ms > $median + self::LATENCY_EXTRA_MS)) {
                    $slow[] = $last;
                    $facts[] = sprintf('%s: %s ms over IPv%d, usually %s ms.', $last->first()->edge_name, round($last->first()->latency_ms), $version, round($median));
                }
            }
        }
        if ($slow->isEmpty()) {
            return $compared > 0 ? false : null;
        }

        return self::withRouting($target, ['title' => "{$target->name()} answers slower than usual", 'confidence' => $slow->count() >= 2 && $slow->count() === $compared ? 'high' : ($slow->count() >= 2 ? 'medium' : 'low'), 'facts' => array_slice($facts, 0, 12),
            'inference' => $slow->count() >= 2 && $slow->count() === $compared ? 'Every edge sees it, so the address or its own connection is slower.' : 'Not every edge sees it, so the path from these edges is the likely cause.', 'measurements' => self::ids($slow)]);
    }

    /** @return array<string, array<string, mixed>|false|null> */
    private static function fromRoutes(NetworkTarget $target): array
    {
        // A collection that has not answered lately says nothing about now.
        $fresh = now()->subMinutes(InternetIntelligence::routingInterval() * 2 + 30);
        $routes = collect(array_keys(RoutingSources::NAMES))->map(fn (string $source): ?NetworkRoute => $target->routes()->where('source', $source)->orderByDesc('id')->first())
            ->filter(fn (?NetworkRoute $route): bool => $route !== null && $route->last_seen_at->gte($fresh))->values();
        if ($routes->isEmpty()) {
            return [];
        }
        $names = fn (Collection $rows): string => $rows->map(fn (NetworkRoute $route): string => RoutingSources::NAMES[$route->source])->implode(' and ');
        $asns = fn (array $list): string => implode(', ', array_map(fn (int $asn): string => "AS{$asn}", $list));
        $gone = $routes->filter(fn (NetworkRoute $route): bool => $route->state === 'not_announced');
        $announcedBefore = $target->routes()->where('state', 'announced')->exists();
        $result = ['not_routed' => $gone->isEmpty() ? false : ($gone->count() < $routes->count() || ! $announcedBefore ? null : [
            'title' => "{$gone->first()->resource} is not announced", 'confidence' => $gone->count() >= 2 ? 'high' : 'low',
            'facts' => $gone->map(fn (NetworkRoute $route): string => RoutingSources::NAMES[$route->source]." sees no route for {$route->resource}".($route->covering_prefix === null ? '.' : ", only for the wider network {$route->covering_prefix}."))->values()->all(),
            'inference' => $gone->contains(fn (NetworkRoute $route): bool => $route->covering_prefix !== null) ? 'The network itself was withdrawn. Traffic can still follow the wider network.' : 'The network was withdrawn, so most of the Internet cannot reach it.', 'routes' => $gone->pluck('id')->all(),
        ])];
        $announced = $routes->where('state', 'announced');
        $expected = $target->expected_origins;
        if ($target->kind === 'asn' || $expected === [] || $announced->isEmpty()) {
            $result['origin'] = $expected === [] ? false : null;
        } else {
            $wrong = $announced->filter(fn (NetworkRoute $route): bool => array_diff($route->origins, $expected) !== []);
            $result['origin'] = $wrong->isEmpty() ? false : ['title' => "{$wrong->first()->resource} is announced by an unexpected AS", 'confidence' => $wrong->count() >= 2 ? 'high' : ($announced->count() >= 2 ? 'low' : 'medium'),
                'facts' => $wrong->map(fn (NetworkRoute $route): string => RoutingSources::NAMES[$route->source].' sees '.$asns($route->origins).'. Expected: '.$asns($expected).'.')->values()->all(),
                'inference' => 'Either the holder changed its announcement, or another network announces it by mistake or on purpose. Measurements cannot tell which.', 'routes' => $wrong->pluck('id')->all()];
        }
        $checked = $announced->filter(fn (NetworkRoute $route): bool => $route->rpki_state !== null);
        $invalid = $checked->where('rpki_state', 'invalid');
        $result['rpki'] = $checked->isEmpty() ? null : ($invalid->isEmpty() ? false : ['title' => "{$invalid->first()->resource} is RPKI invalid", 'confidence' => $invalid->count() >= 2 ? 'high' : ($checked->count() >= 2 ? 'low' : 'medium'),
            'facts' => $invalid->map(fn (NetworkRoute $route): string => RoutingSources::NAMES[$route->source]." sees {$asns($route->origins)}. The ROAs allow ".(collect($route->roas)->map(fn (array $roa): string => "AS{$roa['origin']} up to /{$roa['max_length']}")->unique()->implode(', ') ?: 'nothing').'.')->values()->all(),
            'inference' => 'Networks that check RPKI drop this route, so it is unreachable from them. Either the ROA is out of date or the announcement is wrong.', 'routes' => $invalid->pluck('id')->all()]);

        return $result;
    }

    /** Names a routing change of the last while beside a problem, as a lead and not as a cause. */
    private static function withRouting(NetworkTarget $target, array $finding): array
    {
        $events = $target->events()->where('occurred_at', '>=', now()->subMinutes(self::RELATED_MINUTES))->orderByDesc('id')->limit(5)->get();
        if ($events->isEmpty()) {
            return $finding;
        }

        return [...$finding, 'events' => $events->pluck('id')->all(),
            'facts' => [...$finding['facts'], ...$events->map(fn (NetworkEvent $event): string => RoutingSources::NAMES[$event->source].": {$event->resource}, ".lcfirst(NetworkEvent::LABELS[$event->kind]).', '.$event->occurred_at->utc()->format('H:i').' UTC.')->all()],
            'inference' => $finding['inference'].' The route changed at about the same time, which may be related.'];
    }

    /** @return list<int> */
    private static function ids(Collection $series): array
    {
        return $series->flatten(1)->pluck('id')->unique()->sort()->take(50)->values()->all();
    }

    private static function open(NetworkTarget $target, string $kind, array $finding): void
    {
        $values = ['confidence' => $finding['confidence'], 'title' => mb_substr($finding['title'], 0, 200), 'facts' => $finding['facts'], 'inference' => mb_substr($finding['inference'], 0, 500),
            'evidence' => ['measurements' => $finding['measurements'] ?? [], 'routes' => $finding['routes'] ?? [], 'events' => $finding['events'] ?? []], 'last_seen_at' => now()];
        DB::transaction(function () use ($target, $kind, $values, $finding): void {
            $key = "{$target->id}:{$kind}";
            $open = NetworkIncident::query()->where('open_key', $key)->lockForUpdate()->first();
            if ($open !== null) {
                $open->update($values);

                return;
            }
            $first = ($finding['measurements'] ?? []) === [] ? null : NetworkMeasurement::query()->whereIn('id', $finding['measurements'])->min('created_at');
            $created = NetworkIncident::query()->insertOrIgnore([...$values, 'facts' => json_encode($values['facts'], JSON_THROW_ON_ERROR), 'evidence' => json_encode($values['evidence'], JSON_THROW_ON_ERROR),
                'network_target_id' => $target->id, 'kind' => $kind, 'status' => 'open', 'open_key' => $key, 'started_at' => $first ?? now()]);
            if ($created === 1 && $target->notify) {
                EventPublisher::publish('network.incident', null, $values['title'], implode("\n", [...$values['facts'], $values['inference']]));
            }
        });
    }

    private static function recover(NetworkTarget $target, string $kind): void
    {
        $incident = NetworkIncident::query()->where('open_key', "{$target->id}:{$kind}")->first();
        if ($incident === null) {
            return;
        }
        $incident->update(['status' => 'recovered', 'open_key' => null, 'recovered_at' => now()]);
        if ($target->notify) {
            EventPublisher::publish('network.incident', null, "Recovered: {$incident->title}", 'Started '.$incident->started_at->utc()->format('Y-m-d H:i').' UTC.');
        }
    }
}
