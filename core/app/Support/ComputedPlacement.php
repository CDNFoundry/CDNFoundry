<?php

namespace App\Support;

use App\Models\DomainEdgeCell;
use App\Models\Edge;
use App\Models\EdgeCell;

/**
 * Where a domain is served on a host, worked out from the domain name and the cells of its pool on that host, so a host
 * that follows the change log needs no row for the domain. Every cell of the pool is ranked by a hash of the domain
 * name and the cell name, and the first `replicas_per_edge` cells serve the domain. The agent runs the same ranking
 * (`edge-agent/change_log_placement.go`), so the two must stay identical. Where the placement the database holds
 * differs from the computed one (a cell that was full, degraded or draining), the log carries an explicit override for
 * that host.
 */
final class ComputedPlacement
{
    /** Cell names, best first. */
    public static function rank(string $domainName, array $cellNames): array
    {
        $names = array_values(array_unique(array_map('strval', $cellNames)));
        usort($names, fn (string $left, string $right): int => strcmp(
            hash('sha256', "{$domainName}:{$right}"),
            hash('sha256', "{$domainName}:{$left}"),
        ) ?: strcmp($left, $right));

        return $names;
    }

    /** @return list<string> */
    public static function cells(string $domainName, array $cellNames, int $replicas): array
    {
        return array_slice(self::rank($domainName, $cellNames), 0, max(1, $replicas));
    }

    public static function publishing(): bool
    {
        return (bool) app(PlatformSettings::class)->valueOrDefault('edge_runtime', 'publish_placement');
    }

    public static function acknowledgingBySequence(): bool
    {
        return (bool) app(PlatformSettings::class)->valueOrDefault('edge_runtime', 'acknowledge_by_sequence');
    }

    /**
     * The explicit placement of a domain on the hosts where it differs from the computed one: host identifier to cell
     * names, an empty list meaning the host serves nothing of it. A host that is not serving is left out, because its
     * location object says so.
     *
     * @param  list<string>  $poolNames
     * @return array<string, list<string>>
     */
    public static function overrides(int $domainId, string $domainName, array $poolNames, ?PlacementLayout $layout = null): array
    {
        $layout ??= PlacementLayout::load();
        /** @var array<string, array<string, string>> $actual */
        $actual = [];
        DomainEdgeCell::query()->where('domain_id', $domainId)->with(['activeCell:id,name', 'targetCell:id,name'])->get()
            ->each(function (DomainEdgeCell $row) use (&$actual): void {
                foreach ([$row->activeCell, $row->targetCell] as $cell) {
                    if ($cell instanceof EdgeCell) {
                        $actual[$row->edge_id][$cell->name] = $cell->name;
                    }
                }
            });
        $overrides = [];
        foreach ($layout->servingEdgeIds as $edgeId) {
            $expected = [];
            foreach ($poolNames as $poolName) {
                $pool = $layout->pools[$poolName] ?? null;
                $cells = $layout->cells[$poolName][$edgeId] ?? [];
                if ($pool !== null && $cells !== []) {
                    array_push($expected, ...self::cells($domainName, $cells, $pool));
                }
            }
            $expected = array_values(array_unique($expected));
            sort($expected);
            $held = array_values($actual[$edgeId] ?? []);
            sort($held);
            if ($expected !== $held) {
                $overrides[$edgeId] = $held;
            }
        }
        ksort($overrides);

        return $overrides;
    }
}
