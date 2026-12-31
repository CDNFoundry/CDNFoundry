<?php

namespace App\Filament\Admin\Pages;

use App\Filament\Admin\Concerns\BelongsToInternetIntelligence;
use App\Models\Edge;
use App\Models\NetworkIncident;
use App\Models\NetworkMeasurement;
use App\Models\NetworkRoute;
use App\Models\NetworkTarget;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\Measurements;
use App\Support\Internet\PublicSource;
use Filament\Pages\Page;
use Illuminate\Support\Collection;

/** How the watched targets are reached and routed now, and which edges and sources say so. It reads stored results only. */
class InternetOverview extends Page
{
    use BelongsToInternetIntelligence;

    protected static ?string $slug = 'internet';

    protected static ?string $title = 'Internet overview';

    protected static ?string $navigationLabel = 'Internet overview';

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-planet';

    protected string $view = 'filament.admin.pages.internet-overview';

    public function getSubheading(): string
    {
        return 'How the watched targets are reached from the edges and routed on the Internet.';
    }

    /** @return array<string, mixed> */
    protected function getViewData(): array
    {
        $targets = NetworkTarget::query()->orderByRaw('coalesce(label, value)')->get();
        $rows = self::latest($targets);
        $connectivity = $targets->filter(fn (NetworkTarget $target): bool => $target->isMeasured() && $target->enabled)
            ->map(fn (NetworkTarget $target): array => ['target' => $target, ...self::reach($rows->get($target->id, collect()))])->values();
        $routes = NetworkRoute::query()->whereIn('id', NetworkRoute::query()->selectRaw('max(id)')->groupBy('network_target_id', 'source'))->get()->groupBy('network_target_id');
        $edges = Measurements::capableEdges();

        return [
            'targets' => $targets, 'connectivity' => $connectivity, 'edges' => $edges, 'obstacle' => Measurements::obstacle(), 'serving' => Edge::query()->where('enabled', true)->count(),
            'incidents' => NetworkIncident::query()->with('target')->where('status', 'open')->orderByDesc('started_at')->limit(5)->get(),
            'openIncidents' => NetworkIncident::query()->where('status', 'open')->count(),
            'answering' => $connectivity->where('answers', true)->count(), 'known' => $connectivity->whereNotNull('answers')->count(),
            'publicSources' => InternetIntelligence::publicSources(), 'asked' => PublicSource::asked(), 'allowed' => InternetIntelligence::setting('public_questions_per_day'),
            'routing' => $targets->filter(fn (NetworkTarget $target): bool => $target->enabled && $routes->has($target->id))->map(fn (NetworkTarget $target): array => ['target' => $target, 'routes' => $routes->get($target->id)->keyBy('source')])->values(),
        ];
    }

    /**
     * The newest finished measurement of each edge and address family, no older than two rounds of its target.
     *
     * @param  Collection<int, NetworkTarget>  $targets
     * @return Collection<int, Collection<int, NetworkMeasurement>>
     */
    private static function latest(Collection $targets): Collection
    {
        $newest = NetworkMeasurement::query()->selectRaw('max(id)')->whereIn('network_target_id', $targets->pluck('id'))->where('status', 'completed')
            ->where('created_at', '>=', now()->subMinutes(2 * (int) $targets->max('interval_minutes') + 10))->groupBy('network_target_id', 'edge_id', 'family');
        $interval = $targets->pluck('interval_minutes', 'id');

        return NetworkMeasurement::query()->whereIn('id', $newest)->get(['id', 'network_target_id', 'edge_name', 'family', 'reachable', 'latency_ms', 'created_at'])->toBase()
            ->filter(fn (NetworkMeasurement $row): bool => $row->created_at->gte(now()->subMinutes(2 * $interval[$row->network_target_id] + 10)))->groupBy('network_target_id');
    }

    /**
     * @param  Collection<int, NetworkMeasurement>  $rows
     * @return array<string, mixed> `answers` is null while nothing is known
     */
    private static function reach(Collection $rows): array
    {
        $known = $rows->filter(fn (NetworkMeasurement $row): bool => $row->reachable !== null);
        $count = function (int $family) use ($known): ?string {
            $side = $known->where('family', $family);

            return $side->isEmpty() ? null : $side->where('reachable', true)->count()." of {$side->count()} edges";
        };

        return ['ipv4' => $count(4), 'ipv6' => $count(6), 'answers' => $known->isEmpty() ? null : $known->contains('reachable', false) === false, 'some' => $known->contains('reachable', true),
            'slowest' => $rows->max('latency_ms'), 'at' => $rows->max('created_at')];
    }
}
