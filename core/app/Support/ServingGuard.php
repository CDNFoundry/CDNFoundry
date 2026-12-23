<?php

namespace App\Support;

use App\Exceptions\SafeguardException;
use App\Models\AuditLog;
use App\Models\DnsCluster;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgeCell;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;
use App\Models\EmergencyMode;
use App\Models\PlatformDnsSetting;
use App\Models\User;
use Closure;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Support\Collection;
use Illuminate\Support\Facades\DB;

/**
 * The one rule the panel, the API, and Fleet's lifecycle command share: an operator change may not remove the last thing
 * that serves domains unless the administrator types the name of the object. Reads PostgreSQL only.
 *
 * A change is described as field overrides, so the same calculation shows the impact before the change and decides it
 * inside the transaction that makes it:
 *
 *   ['edges' => [id => ['drained' => true]], 'endpoints' => [id => ['withdrawn' => true]],
 *    'pools' => [id => ['enabled' => false]], 'cells' => [id => ['drained' => true]], 'maintenance' => [poolId => true]]
 *
 * A pool serves an address family while one endpoint of it is published by DNS, not withdrawn, on an enabled and
 * undrained edge with a participating cell that is not drained, and the pool is enabled, not withdrawn, and not in
 * maintenance. Publication (not health alone) is what visitors reach, and operator fields are read directly so a
 * change that committed a moment ago counts before DNS has caught up.
 */
final class ServingGuard
{
    private const FAMILIES = ['ipv4' => 'IPv4', 'ipv6' => 'IPv6'];

    /**
     * Make one change under the locks every guarded change takes, so two administrators cannot remove the last two
     * serving paths at the same moment.
     *
     * @template T
     *
     * @param  Closure(): ChangeImpact  $impact
     * @param  Closure(): T  $change
     * @return T
     */
    public static function apply(Closure $impact, Model $subject, string $name, ?string $confirmation, ?User $actor, ?string $ipAddress, Closure $change): mixed
    {
        return DB::transaction(function () use ($impact, $subject, $name, $confirmation, $actor, $ipAddress, $change): mixed {
            self::lock();
            $found = $impact();
            if ($found->refused() && $confirmation !== $name) {
                throw new SafeguardException($found->errorCode(), $found->describe().' Type the name '.$name.' to do it anyway.', [
                    'domains' => $found->domains, 'pools' => $found->lost, 'confirm_name' => $name,
                ]);
            }
            $result = $change();
            if ($found->refused()) {
                AuditLog::record($actor, 'platform.safeguard_overridden', $subject, ['name' => $name, 'domains' => $found->domains, 'pools' => $found->lost], $ipAddress);
            }

            return $result;
        });
    }

    /** Every guarded change locks the pools, then the DNS primaries, in ID order. */
    public static function lock(): void
    {
        EdgePool::query()->orderBy('id')->lockForUpdate()->get(['id']);
        DnsCluster::query()->orderBy('id')->lockForUpdate()->get(['id']);
    }

    /** The DNS primary receives every zone change, so disabling the only enabled one stops all of them. */
    public static function primaryImpact(DnsCluster $cluster): ChangeImpact
    {
        $current = DnsCluster::query()->findOrFail($cluster->id);
        $domains = Domain::query()->verified()->count();
        $last = $current->enabled && DnsCluster::query()->where('enabled', true)->whereKeyNot($current->id)->doesntExist()
            && ($domains > 0 || PlatformDnsSetting::query()->whereKey(1)->exists());

        return new ChangeImpact($domains, $domains, [], [], $last ? $current->name : null);
    }

    /** @param array<string, array<int|string, mixed>> $overrides */
    public static function impact(array $overrides): ChangeImpact
    {
        $pools = EdgePool::query()->orderBy('id')->get()->keyBy('id');
        $endpoints = EdgePoolEndpoint::query()->orderBy('id')->get();
        $edges = Edge::query()->whereIn('id', $endpoints->pluck('edge_id')->unique()->values())->get(['id', 'enabled', 'drained'])->keyBy('id');
        $cells = EdgeCell::query()->whereNotNull('edge_pool_id')->orderBy('id')->get(['id', 'edge_id', 'edge_pool_id', 'drained']);
        $maintenance = EmergencyMode::query()->where('target_type', 'pool')->where('active', true)->pluck('target_id')
            ->mapWithKeys(fn (string $id): array => [(int) $id => true])->all();

        $before = self::state($pools, $endpoints, $edges, $cells, ['maintenance' => $maintenance]);
        $after = self::state($pools, $endpoints, $edges, $cells, array_replace_recursive(['maintenance' => $maintenance], $overrides));

        $touched = self::touchedPools($overrides, $endpoints, $cells);
        $lostFamilies = [];
        foreach ($before['serving'] as $poolId => $families) {
            foreach ($families as $family => $count) {
                if ($count > 0 && ($after['serving'][$poolId][$family] ?? 0) === 0) {
                    $lostFamilies[$poolId][] = $family;
                }
            }
        }

        $lost = [];
        $lostPools = [];
        $unplacedLose = false;
        foreach ($lostFamilies as $poolId => $families) {
            $isDefault = $before['default'] === $poolId;
            // Domains without a placement follow the default pool, which may move to another pool with this change.
            $defaultGone = $isDefault && array_filter($families, fn (string $family): bool => ($after['serving'][$after['default']][$family] ?? 0) === 0) !== [];
            if (! $defaultGone && self::placed([$poolId])->doesntExist()) {
                continue;
            }
            $unplacedLose = $unplacedLose || $defaultGone;
            $lostPools[] = $poolId;
            $lost[] = ['pool' => (string) $pools[$poolId]->name, 'families' => array_map(fn (string $family): string => self::FAMILIES[$family], $families), 'default' => $defaultGone];
        }

        $domains = $lostPools === [] ? 0 : self::placed($lostPools)->count() + ($unplacedLose ? self::unplaced()->count() : 0);
        $reaches = $touched === [] ? 0 : self::placed($touched)->count() + (in_array($before['default'], $touched, true) ? self::unplaced()->count() : 0);
        $remaining = [];
        foreach ($touched as $poolId) {
            $remaining[(string) $pools[$poolId]->name] = $after['pops'][$poolId] ?? 0;
        }

        return new ChangeImpact($domains, $reaches, $lost, $remaining);
    }

    /**
     * @param  Collection<int, EdgePool>  $pools
     * @param  Collection<int, EdgePoolEndpoint>  $endpoints
     * @param  Collection<string, Edge>  $edges
     * @param  Collection<int, EdgeCell>  $cells
     * @param  array<string, array<int|string, mixed>>  $overrides
     * @return array{serving: array<int, array<string, int>>, pops: array<int, int>, default: ?int}
     */
    private static function state(Collection $pools, Collection $endpoints, Collection $edges, Collection $cells, array $overrides): array
    {
        $field = fn (string $type, Model $row, string $name): mixed => array_key_exists($name, $overrides[$type][$row->getKey()] ?? [])
            ? $overrides[$type][$row->getKey()][$name] : $row->getAttribute($name);
        $participating = [];
        foreach ($cells as $cell) {
            if (! $field('cells', $cell, 'drained')) {
                $participating[$cell->edge_id.':'.$cell->edge_pool_id] = true;
            }
        }
        $serving = [];
        $pops = [];
        $default = null;
        foreach ($pools as $pool) {
            $open = $field('pools', $pool, 'enabled') && ! $field('pools', $pool, 'withdrawn');
            if ($open && $pool->kind === 'shared') {
                $default ??= $pool->id;
            }
            foreach ($endpoints->where('edge_pool_id', $pool->id) as $endpoint) {
                $edge = $edges->get($endpoint->edge_id);
                if (! $open || ($overrides['maintenance'][$pool->id] ?? false) || $edge === null || ! $endpoint->dns_published
                    || $field('endpoints', $endpoint, 'withdrawn') || ! $field('edges', $edge, 'enabled') || $field('edges', $edge, 'drained')
                    || ! isset($participating[$endpoint->edge_id.':'.$pool->id])) {
                    continue;
                }
                $counted = false;
                foreach (array_keys(self::FAMILIES) as $family) {
                    if (filled($pool->isSimpleAnycast() ? $field('pools', $pool, 'anycast_'.$family) : $field('endpoints', $endpoint, $family))) {
                        $serving[$pool->id][$family] = ($serving[$pool->id][$family] ?? 0) + 1;
                        $counted = true;
                    }
                }
                if ($counted) {
                    $pops[$pool->id] = ($pops[$pool->id] ?? 0) + 1;
                }
            }
        }

        return ['serving' => $serving, 'pops' => $pops, 'default' => $default];
    }

    /**
     * @param  array<string, array<int|string, mixed>>  $overrides
     * @param  Collection<int, EdgePoolEndpoint>  $endpoints
     * @param  Collection<int, EdgeCell>  $cells
     * @return list<int>
     */
    private static function touchedPools(array $overrides, Collection $endpoints, Collection $cells): array
    {
        return collect(array_keys($overrides['pools'] ?? []))
            ->merge(array_keys($overrides['maintenance'] ?? []))
            ->merge($endpoints->whereIn('edge_id', array_keys($overrides['edges'] ?? []))->pluck('edge_pool_id'))
            ->merge($endpoints->whereIn('id', array_keys($overrides['endpoints'] ?? []))->pluck('edge_pool_id'))
            ->merge($cells->whereIn('id', array_keys($overrides['cells'] ?? []))->pluck('edge_pool_id'))
            ->map(fn (mixed $id): int => (int) $id)->unique()->sort()->values()->all();
    }

    /**
     * Proxied domains these pools serve now.
     *
     * @param  list<int>  $poolIds
     * @return Builder<Domain>
     */
    private static function placed(array $poolIds): Builder
    {
        return EdgePool::proxiedDomains()->whereHas('edgePlacement', fn (Builder $placement) => $placement
            ->whereIn(DB::raw('COALESCE(active_pool_id, target_pool_id)'), $poolIds));
    }

    /** @return Builder<Domain> */
    private static function unplaced(): Builder
    {
        return EdgePool::proxiedDomains()->whereDoesntHave('edgePlacement', fn (Builder $placement) => $placement
            ->whereNotNull(DB::raw('COALESCE(active_pool_id, target_pool_id)')));
    }
}
