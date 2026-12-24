<?php

namespace App\Support;

/**
 * Where each node of the TopologyGraph is drawn: region lanes top to bottom, role columns left to right. A cell of the
 * map over MAX_PER_CELL nodes shows a counted node for the rest, and the whole map never draws more than MAX_NODES nodes,
 * so 200 PoPs stay one readable screen. The telemetry pipeline has its own lane on top, drawn as the path events take. A cell's cells are counted in its PoP's details, never drawn one by one.
 * Pure: the graph in, coordinates out.
 */
class TopologyLayout
{
    public const MAX_PER_CELL = 6;

    public const MAX_NODES = 60;

    public const BOX_W = 164;

    public const BOX_H = 44;

    private const COLUMN_GAP = 60;

    private const ROW_GAP = 10;

    private const LEFT = 16;

    private const TOP = 8;

    private const LANE_HEAD = 30;

    /** @var array<string, array{title: string, kinds: list<string>}> */
    public const COLUMNS = [
        'control' => ['title' => 'Control', 'kinds' => ['control']],
        'dns' => ['title' => 'DNS', 'kinds' => ['dns']],
        'hub' => ['title' => 'Hubs', 'kinds' => ['hub']],
        'edge' => ['title' => 'PoPs', 'kinds' => ['edge']],
    ];

    private const TELEMETRY_ROW_GAP = 36;

    /** Column and row of each telemetry node: events run along the first row, and Prometheus reads the services around it. */
    private const TELEMETRY = [
        'telemetry:sources' => [0, 0], 'telemetry:vector' => [1, 0], 'telemetry:clickhouse' => [2, 0],
        'telemetry:prometheus' => [1, 1], 'telemetry:loki' => [2, 1],
    ];

    private const SEVERITY = ['healthy' => 0, 'unknown' => 1, 'disabled' => 1, 'pending' => 2, 'degraded' => 3, 'failed' => 4];

    /** Worst first: a group of lines is as good as its worst line. */
    private const ACTIVITY_ORDER = ['failed', 'stale', 'unknown', 'recorded', 'live'];

    /**
     * @param  array{nodes: list<array<string, mixed>>, links: list<array<string, mixed>>, truncated: bool}  $graph
     * @return array{width: int, height: int, lanes: list<array<string, mixed>>, columns: list<array<string, mixed>>, nodes: list<array<string, mixed>>, links: list<array<string, mixed>>, counted: int}
     */
    public function build(array $graph): array
    {
        $columnOf = [];
        foreach (array_keys(self::COLUMNS) as $index => $key) {
            foreach (self::COLUMNS[$key]['kinds'] as $kind) {
                $columnOf[$kind] = $index;
            }
        }

        $lanes = [];
        foreach ($graph['nodes'] as $node) {
            if (! isset($columnOf[$node['kind']])) {
                continue; // cells are counted in their PoP's details
            }
            $lane = $node['kind'] === 'edge' || $node['kind'] === 'hub' ? ($node['region'] ?: 'No region') : 'Platform';
            $lanes[$lane][$columnOf[$node['kind']]][] = $node;
        }
        uksort($lanes, fn (string $a, string $b): int => [$a !== 'Platform', $a] <=> [$b !== 'Platform', $b]);

        $drawn = [];
        $placement = [];
        $groupOf = [];
        $laneRects = [];
        $width = self::LEFT * 2 + count(self::COLUMNS) * self::BOX_W + (count(self::COLUMNS) - 1) * self::COLUMN_GAP;
        $y = self::TOP;
        $telemetry = array_values(array_filter($graph['nodes'], fn (array $node): bool => isset(self::TELEMETRY[$node['id']])));
        if ($telemetry !== []) {
            $step = intdiv($width - self::LEFT * 2 - self::BOX_W, 2);
            foreach ($telemetry as $node) {
                [$column, $row] = self::TELEMETRY[$node['id']];
                $at = [self::LEFT + $column * $step, $y + self::LANE_HEAD + $row * (self::BOX_H + self::TELEMETRY_ROW_GAP)];
                $placement[$node['id']] = $at;
                $drawn[] = $node + ['x' => $at[0], 'y' => $at[1], 'w' => self::BOX_W, 'h' => self::BOX_H];
            }
            $height = self::LANE_HEAD + 2 * self::BOX_H + self::TELEMETRY_ROW_GAP + 16;
            $laneRects[] = ['name' => 'Telemetry', 'summary' => null, 'y' => $y - 4, 'h' => $height];
            $y += $height + 14;
        }
        $columnsY = $y + 6;
        $y += 22;
        $budget = self::MAX_NODES - count($telemetry);
        foreach ($lanes as $laneName => $columns) {
            ksort($columns);
            $rows = 0;
            foreach ($columns as $column => $members) {
                usort($members, fn (array $a, array $b): int => strcmp($a['label'], $b['label']));
                $x = self::LEFT + $column * (self::BOX_W + self::COLUMN_GAP);
                $show = array_slice($members, 0, min(self::MAX_PER_CELL, max(0, $budget)));
                $budget -= count($show);
                $rest = array_slice($members, count($show));
                foreach ($show as $row => $node) {
                    $at = [$x, $y + self::LANE_HEAD + $row * (self::BOX_H + self::ROW_GAP)];
                    $placement[$node['id']] = $at;
                    $drawn[] = $node + ['x' => $at[0], 'y' => $at[1], 'w' => self::BOX_W, 'h' => self::BOX_H];
                }
                if ($rest !== []) {
                    $id = 'group:'.$laneName.':'.$column;
                    $worst = 'healthy';
                    foreach ($rest as $member) {
                        $groupOf[$member['id']] = $id;
                        $worst = self::SEVERITY[$member['status']] > self::SEVERITY[$worst] ? $member['status'] : $worst;
                    }
                    $at = [$x, $y + self::LANE_HEAD + count($show) * (self::BOX_H + self::ROW_GAP)];
                    $placement[$id] = $at;
                    $title = self::COLUMNS[array_keys(self::COLUMNS)[$column]]['title'];
                    $drawn[] = ['id' => $id, 'kind' => 'group', 'label' => '+'.count($rest).' more '.strtolower($title), 'status' => $worst, 'detail' => $laneName.': '.count($rest).' not drawn one by one',
                        'version' => null, 'region' => $laneName, 'cells' => null, 'reported_at' => null, 'url' => null, 'members' => array_map(fn (array $m): string => $m['label'], array_slice($rest, 0, 20)),
                        'x' => $at[0], 'y' => $at[1], 'w' => self::BOX_W, 'h' => self::BOX_H];
                }
                $rows = max($rows, count($show) + ($rest === [] ? 0 : 1));
            }
            $height = self::LANE_HEAD + max(1, $rows) * (self::BOX_H + self::ROW_GAP) + 6;
            $laneRects[] = ['name' => $laneName, 'summary' => $this->summary(array_merge(...array_values($columns))), 'y' => $y - 4, 'h' => $height];
            $y += $height + 14;
        }

        $links = [];
        foreach ($graph['links'] as $link) {
            $from = $groupOf[$link['from']] ?? $link['from'];
            $to = $groupOf[$link['to']] ?? $link['to'];
            if ($from === $to || ! isset($placement[$from], $placement[$to])) {
                continue;
            }
            $id = $link['kind'].':'.$from.'>'.$to;
            if (isset($links[$id])) {
                $links[$id]['activity'] = $this->worse($links[$id]['activity'], $link['activity']);
                $links[$id]['status'] = self::SEVERITY[$link['status']] > self::SEVERITY[$links[$id]['status']] ? $link['status'] : $links[$id]['status'];

                continue;
            }
            $links[$id] = ['id' => $id, 'kind' => $link['kind'], 'from' => $from, 'to' => $to, 'status' => $link['status'], 'activity' => $link['activity'], 'label' => $link['label'] ?? null,
                'd' => $this->path($placement[$from], $placement[$to]), 'lx' => intdiv($placement[$from][0] + $placement[$to][0] + self::BOX_W, 2), 'ly' => intdiv($placement[$from][1] + $placement[$to][1] + self::BOX_H, 2) - 8];
        }

        $columnTitles = [];
        foreach (array_values(self::COLUMNS) as $index => $column) {
            $columnTitles[] = ['title' => $column['title'], 'x' => self::LEFT + $index * (self::BOX_W + self::COLUMN_GAP), 'y' => $columnsY];
        }

        return [
            'width' => $width,
            'height' => max($y, self::TOP + 60),
            'lanes' => $laneRects, 'columns' => $columnTitles, 'nodes' => $drawn, 'links' => array_values($links),
            'counted' => count(array_filter($drawn, fn (array $n): bool => $n['kind'] === 'group')),
        ];
    }

    /**
     * How many PoPs a region has and how many need a look, so a reader does not count boxes.
     *
     * @param  list<array<string, mixed>>  $members
     */
    private function summary(array $members): ?string
    {
        $pops = array_filter($members, fn (array $node): bool => $node['kind'] === 'edge');
        if ($pops === []) {
            return null;
        }
        $counts = array_count_values(array_column($pops, 'status'));
        $parts = [count($pops) === 1 ? '1 PoP' : count($pops).' PoPs'];
        foreach (['failed', 'disabled'] as $status) {
            if (isset($counts[$status])) {
                $parts[] = $counts[$status].' '.$status;
            }
        }

        return implode(', ', $parts);
    }

    private function worse(string $a, string $b): string
    {
        return array_search($a, self::ACTIVITY_ORDER, true) <= array_search($b, self::ACTIVITY_ORDER, true) ? $a : $b;
    }

    /** @param  array{0: int, 1: int}  $a  @param  array{0: int, 1: int}  $b */
    private function path(array $a, array $b): string
    {
        $ay = $a[1] + intdiv(self::BOX_H, 2);
        $by = $b[1] + intdiv(self::BOX_H, 2);
        if ($a[0] === $b[0]) {
            $x = $a[0] + intdiv(self::BOX_W, 2);
            [$y1, $y2] = $a[1] < $b[1] ? [$a[1] + self::BOX_H, $b[1]] : [$a[1], $b[1] + self::BOX_H];
            $mid = ($y1 + $y2) / 2;

            return "M{$x} {$y1} C".($x - 40)." {$mid} ".($x - 40)." {$mid} {$x} {$y2}";
        }
        [$x1, $x2] = $a[0] < $b[0] ? [$a[0] + self::BOX_W, $b[0]] : [$a[0], $b[0] + self::BOX_W];
        $mid = ($x1 + $x2) / 2;

        return "M{$x1} {$ay} C{$mid} {$ay} {$mid} {$by} {$x2} {$by}";
    }
}
