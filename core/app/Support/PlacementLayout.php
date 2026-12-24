<?php

namespace App\Support;

use App\Models\Edge;
use App\Models\EdgeCell;
use App\Models\EdgePool;

/**
 * The cells of every pool on every serving host, loaded once for a batch of domains, so working out the placement of a
 * thousand domains does not read the cell table a thousand times.
 */
final class PlacementLayout
{
    /**
     * @param  array<string, int>  $pools  pool name to cells serving each domain on a host
     * @param  array<string, array<string, list<string>>>  $cells  pool name, host identifier, cell names
     * @param  list<string>  $servingEdgeIds
     */
    public function __construct(public readonly array $pools, public readonly array $cells, public readonly array $servingEdgeIds) {}

    /**
     * The cells of one host, by the pool they are assigned to.
     *
     * @return array<string, list<string>>
     */
    public static function cellsOf(string $edgeId): array
    {
        $cells = [];
        EdgeCell::query()->where('edge_id', $edgeId)->whereNotNull('edge_pool_id')->with('pool:id,name')->orderBy('id')->get(['id', 'edge_id', 'edge_pool_id', 'name'])
            ->each(function (EdgeCell $cell) use (&$cells): void {
                if ($cell->pool instanceof EdgePool) {
                    $cells[$cell->pool->name][] = $cell->name;
                }
            });
        ksort($cells);

        return $cells;
    }

    public static function load(): self
    {
        $edgeIds = Edge::query()->where('enabled', true)->where('drained', false)->whereNull('identity_revoked_at')->orderBy('id')->pluck('id')->all();
        $pools = EdgePool::query()->pluck('replicas_per_edge', 'name')->map(fn (mixed $replicas): int => (int) $replicas)->all();
        $poolNames = EdgePool::query()->pluck('name', 'id')->all();
        $cells = [];
        EdgeCell::query()->whereIn('edge_id', $edgeIds)->whereNotNull('edge_pool_id')->orderBy('id')->get(['edge_id', 'edge_pool_id', 'name'])
            ->each(function (EdgeCell $cell) use (&$cells, $poolNames): void {
                if (isset($poolNames[$cell->edge_pool_id])) {
                    $cells[$poolNames[$cell->edge_pool_id]][$cell->edge_id][] = $cell->name;
                }
            });

        return new self($pools, $cells, $edgeIds);
    }
}
