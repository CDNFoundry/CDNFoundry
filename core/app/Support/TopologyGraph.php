<?php

namespace App\Support;

use App\Filament\Admin\Resources\Edges\EdgeResource;
use App\Models\ControlNode;
use App\Models\DnsCluster;
use App\Models\Edge;
use App\Models\EdgeCell;
use Carbon\Carbon;
use Carbon\CarbonInterface;
use Illuminate\Support\Number;

/**
 * The fleet as nodes and links, for the topology view and its API. Bounded: at most MAX_EDGES edges and
 * MAX_CELLS_PER_EDGE cells per edge are drawn, and the rest are counted in the edge's detail.
 *
 * Status is one of healthy, degraded, failed, pending, disabled, unknown. A link takes the worse status of its ends.
 *
 * A link exists only for a relation the control plane already records: a heartbeat to control, a PoP reading the
 * change log from a hub (the source its agent reported), a DNS cluster's zone transfer from the primary, control
 * replication to the standby, and the telemetry pipeline inside the platform, as Prometheus measured it. Each link carries an `activity` that
 * says whether that record is current: `live` (reported inside its freshness window), `stale` (reported, but not
 * recently), `failed` (an end is failed), `recorded` (the last result is good and no freshness window says it is
 * current, so it is drawn still), or `unknown` (never reported). Only the telemetry pipeline
 * carries a volume, in `label`: the events per minute that reached ClickHouse.
 */
class TopologyGraph
{
    public const MAX_EDGES = 200;

    public const MAX_CELLS_PER_EDGE = 8;

    public const MAX_HUBS = 50;

    private const SEVERITY = ['healthy' => 0, 'unknown' => 1, 'disabled' => 1, 'pending' => 2, 'degraded' => 3, 'failed' => 4];

    /**
     * @param  array<string, array<string, mixed>>  $components  output of SystemHealth::components()
     * @param  array{sent: float, lost: float, pops: int, up: array<string, bool>}|null  $telemetry  output of TelemetryMetrics::read()
     * @param  bool  $withCells  a node for each cell; the map counts cells in their PoP instead, and 1,600 of them take most of its time
     */
    public function build(array $components, ?array $telemetry = null, bool $withCells = true): array
    {
        $nodes = [];
        $links = [];
        $heartbeatSeconds = app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds');
        $heartbeatLimit = now()->subSeconds($heartbeatSeconds);
        $fresh = fn (?CarbonInterface $at, CarbonInterface $limit): string => $at === null ? 'unknown' : ($at->gte($limit) ? 'live' : 'stale');

        $controls = ControlNode::query()->orderBy('role')->orderBy('name')->limit(4)->get();
        $controlIds = [];
        $controlReports = [];
        if ($controls->isEmpty()) {
            $nodes[] = $this->node('control:self', 'control', 'Control plane', 'healthy', 'Single node');
            $controlIds[] = 'control:self';
        }
        foreach ($controls as $control) {
            $stale = $control->reported_at === null || $control->reported_at->lt(now()->subMinutes(5));
            $id = 'control:'.$control->id;
            $nodes[] = $this->node($id, 'control', $control->name, $stale ? 'failed' : 'healthy', ucfirst($control->role).($control->replication_lag_seconds === null ? '' : ", lag {$control->replication_lag_seconds}s"), reportedAt: $control->reported_at);
            $controlIds[] = $id;
            $controlReports[$id] = $control->reported_at;
        }
        if (count($controlIds) === 2) {
            $links[] = ['from' => $controlIds[0], 'to' => $controlIds[1], 'kind' => 'replication', 'activity' => $fresh($controlReports[$controlIds[1]], now()->subSeconds(300))];
        }
        $primary = $controlIds[0];

        foreach (DnsCluster::query()->orderBy('name')->limit(50)->get() as $cluster) {
            $id = 'dns:'.$cluster->id;
            $status = ! $cluster->enabled ? 'disabled' : ($cluster->last_health_status === 'healthy' ? 'healthy' : ($cluster->last_health_status === null ? 'unknown' : 'failed'));
            $nodes[] = $this->node($id, 'dns', $cluster->name, $status, $cluster->location, reportedAt: $cluster->last_health_at);
            $links[] = ['from' => $primary, 'to' => $id, 'kind' => 'zone', 'activity' => $this->recordedActivity($cluster)];
        }

        // One link with the id left open: building a panel link for each of 200 edges takes longer than reading them.
        $edgeUrl = EdgeResource::getUrl('view', ['record' => 'EDGE_ID'], isAbsolute: false, panel: 'admin');
        $url = fn (Edge $edge): string => str_replace('EDGE_ID', (string) $edge->getRouteKey(), $edgeUrl);

        $hubs = Edge::withHubs()->where('kind', Edge::KIND_HUB)->orderBy('name')->limit(self::MAX_HUBS)->get();
        foreach ($hubs as $hub) {
            $status = match (true) {
                ! $hub->enabled => 'disabled',
                $hub->last_heartbeat_at === null || $hub->last_heartbeat_at->lt($heartbeatLimit) => 'failed',
                default => 'healthy',
            };
            $nodes[] = $this->node('edge:'.$hub->id, 'hub', $hub->name, $status, $hub->country_code, version: $hub->agent_version, region: $hub->region, reportedAt: $hub->last_heartbeat_at, url: $url($hub));
            $links[] = ['from' => $primary, 'to' => 'edge:'.$hub->id, 'kind' => 'heartbeat', 'activity' => $fresh($hub->last_heartbeat_at, $heartbeatLimit)];
        }
        $hubIds = $hubs->pluck('id')->map(fn ($id): string => (string) $id)->all();

        $edges = Edge::query()->withCount('cells')->orderBy('name')->limit(self::MAX_EDGES)->get();
        // Plain rows, because a model for each of 1,600 cells is slow as well.
        $cells = $withCells ? EdgeCell::query()->whereIn('edge_id', $edges->pluck('id'))->orderBy('edge_id')->orderBy('slot')->toBase()->get(['id', 'edge_id', 'name', 'status', 'drained'])->groupBy('edge_id') : collect();
        foreach ($edges as $edge) {
            $id = 'edge:'.$edge->id;
            $heartbeat = $edge->last_heartbeat_at;
            $stale = $heartbeat === null || $heartbeat->lt($heartbeatLimit);
            $status = match (true) {
                ! $edge->enabled => 'disabled',
                $stale => 'failed',
                $edge->drained => 'pending',
                default => 'healthy',
            };
            $nodes[] = $this->node($id, 'edge', $edge->name, $status, $edge->country_code.($edge->drained ? ', drained' : '').($edge->cells_count > self::MAX_CELLS_PER_EDGE ? ", {$edge->cells_count} cells" : ''), version: $edge->agent_version, region: $edge->region, cells: $edge->cells_count, reportedAt: $heartbeat, url: $url($edge));
            $links[] = ['from' => $primary, 'to' => $id, 'kind' => 'heartbeat', 'activity' => $edge->enabled ? $fresh($heartbeat, $heartbeatLimit) : 'unknown'];
            if ($edge->change_log_source !== null && in_array($edge->change_log_source, $hubIds, true)) {
                $links[] = ['from' => $id, 'to' => 'edge:'.$edge->change_log_source, 'kind' => 'changelog', 'activity' => $edge->enabled ? $fresh(Carbon::make($edge->change_log_source_reported_at), $heartbeatLimit) : 'unknown'];
            }
            foreach (($cells[$edge->id] ?? collect())->take(self::MAX_CELLS_PER_EDGE) as $cell) {
                $cellStatus = match (true) {
                    $cell->drained => 'disabled',
                    $cell->status === 'ready' => 'healthy',
                    in_array($cell->status, ['unassigned', 'assigned'], true) => 'pending',
                    default => 'degraded',
                };
                $nodes[] = $this->node('cell:'.$cell->id, 'cell', $cell->name, $edge->enabled ? $cellStatus : 'disabled', $cell->status);
                $links[] = ['from' => $id, 'to' => 'cell:'.$cell->id, 'kind' => 'cells', 'activity' => 'recorded'];
            }
        }

        [$telemetryNodes, $telemetryLinks] = $this->telemetry($components, $telemetry);
        array_push($nodes, ...$telemetryNodes);
        array_push($links, ...$telemetryLinks);

        $byId = collect($nodes)->keyBy('id');
        $links = array_map(function (array $link) use ($byId): array {
            $a = $byId[$link['from']]['status'] ?? 'unknown';
            $b = $byId[$link['to']]['status'] ?? 'unknown';
            $status = self::SEVERITY[$a] >= self::SEVERITY[$b] ? $a : $b;

            // A failed end stops the line: the relation is not current whatever its last report said.
            return ['from' => $link['from'], 'to' => $link['to'], 'kind' => $link['kind'], 'status' => $status, 'activity' => $status === 'failed' ? 'failed' : $link['activity'], 'label' => $status === 'failed' ? null : ($link['label'] ?? null)];
        }, $links);

        return ['nodes' => $nodes, 'links' => $links, 'truncated' => Edge::query()->count() > self::MAX_EDGES];
    }

    /**
     * Events go from the PoPs and DNS nodes through Vector to ClickHouse, and Prometheus reads the metrics of each service.
     *
     * @param  array<string, array<string, mixed>>  $components
     * @param  array{sent: float, lost: float, pops: int, up: array<string, bool>}|null  $measured
     * @return array{0: list<array<string, mixed>>, 1: list<array<string, mixed>>}
     */
    private function telemetry(array $components, ?array $measured): array
    {
        $pops = $measured['pops'] ?? 0;
        $nodes = [$this->node('telemetry:sources', 'telemetry', 'PoPs and DNS', $pops > 0 ? 'healthy' : 'unknown', match (true) {
            $measured === null => 'Not measured',
            $pops === 0 => 'No events in 5 minutes',
            default => $pops.' sending events',
        })];
        foreach (['vector' => ['Vector', 'Collects events'], 'clickhouse' => ['ClickHouse', 'Stores analytics'], 'prometheus' => ['Prometheus', 'Metrics and alerts'], 'loki' => ['Loki', 'Stores service logs']] as $key => [$label, $purpose]) {
            $state = $components[$key]['status'] ?? null;
            $nodes[] = $this->node('telemetry:'.$key, 'telemetry', $label, match ($state) {
                'healthy' => 'healthy',
                null => 'unknown',
                default => 'failed',
            }, match ($state) {
                'healthy' => $purpose,
                null => 'Not checked',
                default => 'Did not answer',
            });
        }

        $links = [
            ['from' => 'telemetry:sources', 'to' => 'telemetry:vector', 'kind' => 'telemetry', 'activity' => $measured === null ? 'unknown' : ($pops > 0 ? 'live' : 'recorded')],
            match (true) {
                $measured === null => ['activity' => 'unknown', 'label' => null],
                $measured['lost'] > 0 => ['activity' => 'failed', 'label' => 'Losing '.$this->perMinute($measured['lost'])],
                $measured['sent'] > 0 => ['activity' => 'live', 'label' => $this->perMinute($measured['sent'])],
                default => ['activity' => 'recorded', 'label' => 'No events'],
            } + ['from' => 'telemetry:vector', 'to' => 'telemetry:clickhouse', 'kind' => 'telemetry'],
        ];
        foreach (['vector', 'clickhouse', 'loki'] as $key) {
            $up = $measured['up'][$key] ?? null;
            $links[] = ['from' => 'telemetry:'.$key, 'to' => 'telemetry:prometheus', 'kind' => 'metrics', 'activity' => $up === null ? 'unknown' : ($up ? 'live' : 'failed')];
        }

        return [$nodes, $links];
    }

    private function perMinute(float $events): string
    {
        return $events < 1 ? 'Under 1 event/min' : Number::abbreviate($events, maxPrecision: 1).(round($events) === 1.0 ? ' event/min' : ' events/min');
    }

    private function recordedActivity(DnsCluster $cluster): string
    {
        return match (true) {
            ! $cluster->enabled, $cluster->last_health_at === null => 'unknown',
            $cluster->last_health_status === 'healthy' => 'recorded',
            default => 'failed',
        };
    }

    private function node(string $id, string $kind, string $label, string $status, ?string $detail, ?string $version = null, ?string $region = null, ?int $cells = null, ?CarbonInterface $reportedAt = null, ?string $url = null): array
    {
        return ['id' => $id, 'kind' => $kind, 'label' => $label, 'status' => $status, 'detail' => $detail, 'version' => $version, 'region' => $region, 'cells' => $cells, 'reported_at' => $reportedAt?->toIso8601String(), 'url' => $url];
    }
}
