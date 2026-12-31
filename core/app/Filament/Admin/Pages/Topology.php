<?php

namespace App\Filament\Admin\Pages;

use App\Support\SystemHealth;
use App\Support\TelemetryMetrics;
use App\Support\TopologyGraph;
use App\Support\TopologyLayout;
use Filament\Pages\Page;
use Illuminate\Support\Facades\Cache;
use Livewire\Attributes\Renderless;

/**
 * The platform as the control plane records it: control, DNS clusters, hubs, PoPs, and the telemetry pipeline, drawn
 * from the same bounded graph as GET /api/admin/system/topology. Lines are drawn only for recorded relations, and
 * heartbeat lines only for the selected node: a PoP's dot already says whether it reports. Nothing here reads ClickHouse: the telemetry row shows health checks and what Prometheus
 * measured.
 */
class Topology extends Page
{
    /** Seconds a read of component health and telemetry metrics is reused, so a poll never multiplies the probes. */
    private const PLATFORM_TTL = 15;

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-graph';

    protected static ?string $navigationLabel = 'Topology';

    protected static ?string $title = 'Topology';

    protected string $view = 'filament.admin.pages.topology';

    /** @return array{nodes: list<array<string, mixed>>, links: list<array<string, mixed>>, truncated: bool} */
    private function graph(): array
    {
        $platform = Cache::remember('topology:platform', self::PLATFORM_TTL, fn (): array => ['components' => app(SystemHealth::class)->components(), 'telemetry' => app(TelemetryMetrics::class)->read()]);

        return app(TopologyGraph::class)->build($platform['components'], $platform['telemetry'], withCells: false);
    }

    /** @return array<string, mixed> */
    public function getMapProperty(): array
    {
        $graph = $this->graph();

        return ['layout' => app(TopologyLayout::class)->build($graph), 'truncated' => $graph['truncated'], 'total' => count($graph['nodes'])];
    }

    /**
     * What the open page polls: the state of each drawn node and line, by id, and the ids it was drawn from.
     *
     * @return array{nodes: array<string, string>, notes: array<string, ?string>, lanes: array<string, ?string>, links: array<string, array{status: string, activity: string, label: ?string}>, ids: string}
     */
    #[Renderless]
    public function liveState(): array
    {
        $layout = app(TopologyLayout::class)->build($this->graph());

        return [
            'nodes' => collect($layout['nodes'])->mapWithKeys(fn (array $node): array => [$node['id'] => $node['status']])->all(),
            'notes' => collect($layout['nodes'])->pluck('detail', 'id')->all(),
            'lanes' => collect($layout['lanes'])->pluck('summary', 'name')->all(),
            'links' => collect($layout['links'])->mapWithKeys(fn (array $link): array => [$link['id'] => ['status' => $link['status'], 'activity' => $link['activity'], 'label' => $link['label']]])->all(),
            'ids' => md5(collect($layout['nodes'])->pluck('id')->implode(',')),
        ];
    }
}
