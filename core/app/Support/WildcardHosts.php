<?php

namespace App\Support;

use App\Enums\DomainLifecycleState;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\DnsRecord;
use App\Models\Domain;
use App\Models\Edge;

/**
 * What a proxied wildcard record serves. An edge answers exactly one label under `*.`, the reach of its certificate, and
 * a name that belongs to a subdomain added as its own domain is never answered by the parent's wildcard.
 */
final class WildcardHosts
{
    /** The verified domains below this one. @return list<string> */
    public static function childZones(Domain $domain): array
    {
        return Domain::query()->verified()->where('lifecycle_state', '!=', DomainLifecycleState::Deprovisioning->value)
            ->where('name', 'like', '%.'.addcslashes($domain->name, '%_\\'))->orderBy('name')->pluck('name')->all();
    }

    /**
     * The names that exist in the zone one label below each of the given points: a name with a record of its own, or
     * with names below it. RFC 4592 keeps such a name from the wildcard. A proxied record is left out, because its exact
     * name is served before any wildcard.
     *
     * @param  iterable<mixed>  $records  every record of the domain, as DnsRecord models
     * @param  list<string>  $points
     * @return array<string, list<string>>
     */
    public static function takenNames(iterable $records, array $points): array
    {
        $wanted = array_fill_keys($points, true);
        $taken = [];
        foreach ($records as $record) {
            /** @var DnsRecord $record */
            $labels = explode('.', $record->name);
            for ($position = 0; $position < count($labels) - 1; $position++) {
                $point = implode('.', array_slice($labels, $position + 1));
                if (! isset($wanted[$point]) || $labels[$position] === '*' || ($position === 0 && $record->mode === 'proxied')) {
                    continue;
                }
                $taken[$point][$labels[$position].'.'.$point] = true;
            }
        }

        return array_map(array_keys(...), $taken);
    }

    /**
     * What one wildcard does not serve: `shadowed` when the whole of it lies inside a subdomain, otherwise the names
     * under it that already exist or are the apex of a subdomain.
     *
     * @param  list<string>  $childZones
     * @param  list<string>  $takenNames
     * @return array{shadowed?: true, excluded?: list<string>}
     */
    public static function limits(string $wildcard, array $childZones, array $takenNames = []): array
    {
        $point = substr($wildcard, 2);
        $excluded = $takenNames;
        foreach ($childZones as $child) {
            if ($point === $child || str_ends_with($point, '.'.$child)) {
                return ['shadowed' => true];
            }
            if (explode('.', $child, 2)[1] === $point) {
                $excluded[] = $child;
            }
        }

        $excluded = array_values(array_unique($excluded));
        sort($excluded);

        return $excluded === [] ? [] : ['excluded' => $excluded];
    }

    /**
     * The hostnames for an edge whose agent reports that it cannot route a wildcard: an older gateway rejects its whole
     * routing map over one name with a `*`.
     *
     * @param  list<array<string, mixed>>  $hostnames
     * @return list<array<string, mixed>>
     */
    public static function withoutWildcards(array $hostnames): array
    {
        return array_values(array_filter($hostnames, fn (array $host): bool => ! DnsRecordData::isWildcard($host['hostname'])));
    }

    /** Recompiles every domain with a proxied wildcard, after an edge changed whether it can serve one. */
    public static function refreshAll(): void
    {
        Domain::query()->whereHas('dnsRecords', fn ($records) => $records->where('mode', 'proxied')->where('name', 'like', '*.%'))
            ->select('id')->lazyById(500)->each(fn (Domain $domain) => ReconcileEdgeDomain::dispatch($domain->id, true)->afterCommit());
    }

    /** Recompiles the parents whose wildcards a change to this subdomain can limit or free. */
    public static function refreshParents(Domain $domain): void
    {
        $labels = explode('.', $domain->name);
        $parents = [];
        while (count($labels) > 2) {
            array_shift($labels);
            $parents[] = implode('.', $labels);
        }
        if ($parents === []) {
            return;
        }
        Domain::query()->whereIn('name', $parents)
            ->whereHas('dnsRecords', fn ($records) => $records->where('mode', 'proxied')->where('name', 'like', '*.%'))
            ->pluck('id')->each(fn (int $id) => ReconcileEdgeDomain::dispatch($id)->afterCommit());
    }

    /**
     * Whether every enabled edge runs an agent that can route a wildcard. An older gateway rejects its whole routing map
     * when one name in it has a `*`, so the first such record waits for the upgrade.
     */
    public static function edgesSupportProxied(): bool
    {
        return Edge::query()->where('enabled', true)->whereNull('identity_revoked_at')->whereNotNull('registered_at')
            ->get(['id', 'capacity'])->every(fn (Edge $edge): bool => ($edge->capacity['wildcard_hosts'] ?? false) === true);
    }
}
