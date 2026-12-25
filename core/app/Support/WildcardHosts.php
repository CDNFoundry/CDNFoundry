<?php

namespace App\Support;

use App\Enums\DomainLifecycleState;
use App\Jobs\ReconcileEdgeDomain;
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
     * How subdomains limit one wildcard: `shadowed` when the whole of it lies inside one of them, otherwise the names
     * under it that are the apex of one.
     *
     * @param  list<string>  $childZones
     * @return array{shadowed?: true, excluded?: list<string>}
     */
    public static function limits(string $wildcard, array $childZones): array
    {
        $point = substr($wildcard, 2);
        $excluded = [];
        foreach ($childZones as $child) {
            if ($point === $child || str_ends_with($point, '.'.$child)) {
                return ['shadowed' => true];
            }
            if (explode('.', $child, 2)[1] === $point) {
                $excluded[] = $child;
            }
        }

        return $excluded === [] ? [] : ['excluded' => $excluded];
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
