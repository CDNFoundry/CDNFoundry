<?php

namespace App\Filament\Admin\Pages;

use App\Support\SystemHealth;
use App\Support\TopologyGraph;
use App\Support\TopologyLayout;
use Filament\Pages\Page;
use Illuminate\Support\Facades\Cache;
use Livewire\Attributes\Renderless;

/**
 * The platform as the control plane records it: control, DNS clusters, hubs, PoPs, and the telemetry pipeline, drawn
 * from the same bounded graph as GET /api/admin/system/topology. Lines are drawn only for recorded relations and move
 * only while the record is current. Nothing here reads ClickHouse: Vector and ClickHouse appear as health states.
 */
class Topology extends Page
{
    /** Seconds a component health read is reused, so a poll never multiplies the probes. */
    private const COMPONENTS_TTL = 15;

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-graph';

    protected static ?string $navigationLabel = 'Topology';

    protected static ?string $title = 'Topology';

    protected string $view = 'filament.admin.pages.topology';

    /** @return array{nodes: list<array<string, mixed>>, links: list<array<string, mixed>>, truncated: bool} */
    private function graph(): array
    {
        $components = Cache::remember('topology:components', self::COMPONENTS_TTL, fn (): array => app(SystemHealth::class)->components());

        return app(TopologyGraph::class)->build($components);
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
     * @return array{nodes: array<string, string>, links: array<string, array{status: string, activity: string}>, ids: string}
     */
    #[Renderless]
    public function liveState(): array
    {
        $layout = app(TopologyLayout::class)->build($this->graph());

        return [
            'nodes' => collect($layout['nodes'])->mapWithKeys(fn (array $node): array => [$node['id'] => $node['status']])->all(),
            'links' => collect($layout['links'])->mapWithKeys(fn (array $link): array => [$link['id'] => ['status' => $link['status'], 'activity' => $link['activity']]])->all(),
            'ids' => md5(collect($layout['nodes'])->pluck('id')->implode(',')),
        ];
    }
}
