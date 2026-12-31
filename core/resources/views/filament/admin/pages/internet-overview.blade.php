@php
    use App\Filament\Admin\Resources\NetworkIncidents\NetworkIncidentResource;
    use App\Filament\Admin\Resources\NetworkTargets\NetworkTargetResource;
    use App\Support\Internet\InternetDetail;
    use App\Support\Internet\RoutingSources;

    $head = fn (array $columns, array $numbers = []): \Illuminate\Support\HtmlString => new \Illuminate\Support\HtmlString('<tr>'.implode('', array_map(fn (string $column): string => '<th scope="col"'.(in_array($column, $numbers, true) ? ' class="cdn-investigate-number"' : '').'>'.e($column).'</th>', $columns)).'</tr>');
@endphp

<x-filament-panels::page>
    <div class="cdn-logs" wire:poll.30s>
        <x-ui.kpi-strip :items="[
            ['label' => 'Open incidents', 'value' => number_format($openIncidents), 'tone' => $openIncidents > 0 ? 'danger' : 'neutral', 'url' => NetworkIncidentResource::getUrl()],
            ['label' => 'Answer everywhere', 'value' => $known === 0 ? 'No data' : $answering.' of '.$known, 'note' => 'Measured targets'],
            ['label' => 'Watched targets', 'value' => number_format($targets->count()), 'url' => NetworkTargetResource::getUrl()],
            ['label' => 'Edges that measure', 'value' => $edges->count().' of '.$serving],
            ['label' => 'Public questions today', 'value' => $publicSources ? number_format($asked) : 'Off', 'note' => $publicSources ? 'Of '.number_format($allowed).' a day' : null],
        ]" />

        @if ($edges->isEmpty())
            <x-ui.widget-state state="unavailable" title="No edge can measure" description="An edge measures when its origin health-check worker runs. Turn the worker on in Fleet with configure-origin-probe, then deploy." data-testid="internet-no-edges" />
        @endif

        @if ($incidents->isNotEmpty())
            <section class="cdn-panel" aria-label="Open incidents" data-testid="internet-open-incidents">
                <h3 class="cdn-panel-title">Open incidents</h3>
                <x-ui.data-table caption="Open incidents" class="cdn-investigate-table">
                    <x-slot name="header">{!! $head(['Incident', 'Likely cause', 'Confidence', 'Started']) !!}</x-slot>
                    @foreach ($incidents as $incident)
                        <tr>
                            <td><a class="cdn-widget-link" href="{{ NetworkTargetResource::getUrl('view', ['record' => $incident->target]) }}">{{ $incident->title }}</a></td>
                            <td>{{ $incident->inference }}</td>
                            <td><x-ui.status-pill :tone="InternetDetail::CONFIDENCE_TONES[$incident->confidence] ?? 'neutral'" appearance="dot">{{ ucfirst($incident->confidence) }}</x-ui.status-pill></td>
                            <td><time datetime="{{ $incident->started_at->toIso8601String() }}" title="{{ $incident->started_at->format('Y-m-d H:i:s') }} UTC">{{ $incident->started_at->diffForHumans() }}</time></td>
                        </tr>
                    @endforeach
                </x-ui.data-table>
                @if ($openIncidents > $incidents->count())
                    <p class="cdn-investigate-note"><a class="cdn-widget-link" href="{{ NetworkIncidentResource::getUrl() }}">Show all {{ $openIncidents }} open incidents</a></p>
                @endif
            </section>
        @endif

        @if ($targets->isEmpty())
            <section class="cdn-panel">
                <x-ui.empty-state icon="phosphor-crosshair" title="Nothing is watched" description="Add an address, a host name, a network or an AS number to follow how it is reached and routed.">
                    <x-slot name="actions"><x-filament::button tag="a" :href="NetworkTargetResource::getUrl()" data-testid="internet-open-targets">Open watched targets</x-filament::button></x-slot>
                </x-ui.empty-state>
            </section>
        @endif

        @if ($connectivity->isNotEmpty())
            <section class="cdn-panel" aria-label="Reached from the edges" data-testid="internet-connectivity">
                <h3 class="cdn-panel-title">Reached from the edges</h3>
                <x-ui.data-table caption="Reached from the edges" class="cdn-investigate-table">
                    <x-slot name="header">{!! $head(['Target', 'State', 'IPv4', 'IPv6', 'Slowest edge', 'Measured'], ['Slowest edge']) !!}</x-slot>
                    @foreach ($connectivity as $row)
                        <tr>
                            <td><a class="cdn-widget-link" href="{{ NetworkTargetResource::getUrl('view', ['record' => $row['target']]) }}">{{ $row['target']->name() }}</a></td>
                            <td>
                                @if ($row['answers'] === null)
                                    <x-ui.status-pill tone="neutral" appearance="dot">Not known</x-ui.status-pill>
                                @elseif ($row['answers'])
                                    <x-ui.status-pill tone="success" appearance="dot">Answers</x-ui.status-pill>
                                @else
                                    <x-ui.status-pill :tone="$row['some'] ? 'warning' : 'danger'" appearance="dot">{{ $row['some'] ? 'Partly' : 'No answer' }}</x-ui.status-pill>
                                @endif
                            </td>
                            <td>{{ $row['ipv4'] ?? 'Not measured' }}</td>
                            <td>{{ $row['ipv6'] ?? 'Not measured' }}</td>
                            <td class="cdn-investigate-number">{{ InternetDetail::ms($row['slowest']) ?? 'None' }}</td>
                            <td>{{ $row['at']?->diffForHumans() ?? 'Not yet' }}</td>
                        </tr>
                    @endforeach
                </x-ui.data-table>
            </section>
        @endif

        @if ($routing->isNotEmpty())
            <section class="cdn-panel" aria-label="Routed on the Internet" data-testid="internet-routing">
                <h3 class="cdn-panel-title">Routed on the Internet</h3>
                <x-ui.data-table caption="Routed on the Internet" class="cdn-investigate-table">
                    <x-slot name="header">{!! $head(['Target', 'Network', 'RIPE RIS', 'RouteViews', 'Origin AS', 'RPKI', 'Read']) !!}</x-slot>
                    @foreach ($routing as $row)
                        @php($route = $row['routes']->get('ris') ?? $row['routes']->first())
                        <tr>
                            <td><a class="cdn-widget-link" href="{{ NetworkTargetResource::getUrl('view', ['record' => $row['target']]) }}">{{ $row['target']->name() }}</a></td>
                            <td><span class="cdn-code">{{ $route->resource }}</span></td>
                            @foreach (array_keys(RoutingSources::NAMES) as $source)
                                @php($seen = $row['routes']->get($source))
                                <td>
                                    @if ($seen === null)
                                        <x-ui.status-pill tone="neutral" appearance="dot">Not read</x-ui.status-pill>
                                    @else
                                        <x-ui.status-pill :tone="$seen->state === 'announced' ? 'success' : 'danger'" appearance="dot">{{ $seen->state === 'announced' ? 'Announced' : 'Not announced' }}</x-ui.status-pill>
                                    @endif
                                </td>
                            @endforeach
                            <td>{{ $row['routes']->pluck('origins')->flatten()->unique()->map(fn (int $asn): string => "AS{$asn}")->implode(', ') ?: 'None' }}</td>
                            <td>
                                @if ($route->rpki_state === null)
                                    Not checked
                                @else
                                    <x-ui.status-pill :tone="InternetDetail::RPKI_TONES[$route->rpki_state] ?? 'neutral'" appearance="dot">{{ InternetDetail::RPKI[$route->rpki_state] ?? $route->rpki_state }}</x-ui.status-pill>
                                @endif
                            </td>
                            <td>{{ $row['routes']->max('last_seen_at')->diffForHumans() }}</td>
                        </tr>
                    @endforeach
                </x-ui.data-table>
            </section>
        @elseif ($targets->isNotEmpty() && ! $publicSources)
            <x-ui.widget-state state="no_data" title="Routing is not read" description="Turn on Read public routing and registry data under Platform settings to follow the watched networks in RIPE RIS and RouteViews." data-testid="internet-sources-off" />
        @endif

        @if ($edges->isNotEmpty())
            <section class="cdn-panel" aria-label="Edges that measure" data-testid="internet-edges">
                <h3 class="cdn-panel-title">Edges that measure</h3>
                <x-ui.data-table caption="Edges that measure" class="cdn-investigate-table">
                    <x-slot name="header">{!! $head(['Edge', 'Place', 'Can use', 'Last heard']) !!}</x-slot>
                    @foreach ($edges->take(20) as $edge)
                        <tr>
                            <td>{{ $edge->name }}</td>
                            <td>{{ \App\Support\Internet\Measurements::place($edge) }}</td>
                            <td>{{ implode(' and ', array_filter([$edge->origin_probe_ipv4 ? 'IPv4' : null, $edge->origin_probe_ipv6 ? 'IPv6' : null])) }}</td>
                            <td>{{ $edge->last_heartbeat_at?->diffForHumans() }}</td>
                        </tr>
                    @endforeach
                </x-ui.data-table>
                @if ($edges->count() > 20)<p class="cdn-row-meta cdn-investigate-note">And {{ $edges->count() - 20 }} more.</p>@endif
            </section>
        @endif
    </div>
</x-filament-panels::page>
