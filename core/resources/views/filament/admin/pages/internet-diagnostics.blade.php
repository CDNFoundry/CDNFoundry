@php
    use App\Support\Internet\InternetDetail;
    use App\Support\Internet\RoutingSources;
    use App\Support\Internet\TargetData;

    $running = fn (?\App\Models\Operation $operation): bool => $operation !== null && in_array($operation->status, ['pending', 'running'], true);
    $measurement = $this->measurementOperation();
    $lookup = $this->lookupOperation();
    $results = $measurement === null ? collect() : $this->results();
@endphp

<x-filament-panels::page>
    <div class="cdn-logs">
        <form class="cdn-panel cdn-internet-form" wire:submit="measure" role="search">
            <div class="cdn-investigate-search">
                <x-filament::input.wrapper class="cdn-investigate-query" prefix-icon="phosphor-magnifying-glass">
                    <x-filament::input type="search" wire:model="q" maxlength="2048" autocomplete="off" spellcheck="false" aria-label="Address, host name, network or AS number" placeholder="www.example.com, 198.51.100.7, 2001:db8::/32 or AS64500" data-testid="internet-query" />
                </x-filament::input.wrapper>
                <x-filament::button type="submit" wire:loading.attr="disabled" wire:target="measure" data-testid="internet-measure">Measure</x-filament::button>
                @if ($this->publicSources())
                    <x-filament::button color="gray" wire:click="lookUp" wire:loading.attr="disabled" wire:target="lookUp" data-testid="internet-lookup">Look up</x-filament::button>
                @endif
            </div>
            <div class="cdn-internet-options">
                <fieldset class="cdn-internet-checks">
                    <legend class="sr-only">Checks</legend>
                    @foreach (TargetData::CHECKS as $check => $label)
                        <label><x-filament::input.checkbox wire:model="checks" value="{{ $check }}" /> {{ $label }}</label>
                    @endforeach
                </fieldset>
                <label class="cdn-internet-option"><span>Protocol</span>
                    <x-filament::input.wrapper><x-filament::input.select wire:model="scheme" data-testid="internet-scheme"><option value="https">HTTPS</option><option value="http">HTTP</option></x-filament::input.select></x-filament::input.wrapper>
                </label>
                <label class="cdn-internet-option"><span>Port</span>
                    <x-filament::input.wrapper><x-filament::input type="number" min="1" max="65535" placeholder="443" wire:model="port" class="cdn-internet-port" data-testid="internet-port" /></x-filament::input.wrapper>
                </label>
            </div>
            @foreach (['checks', 'port', 'scheme'] as $field)
                @error($field) <p class="cdn-field-error" role="alert">{{ $message }}</p> @enderror
            @endforeach
        </form>

        @if ($problem)
            <x-ui.widget-state state="invalid" title="This was not asked" :description="$problem" data-testid="internet-refused" />
        @endif

        @if ($measurement === null && ($obstacle = \App\Support\Internet\Measurements::obstacle()))
            <x-ui.widget-state state="unavailable" title="No edge can measure" :description="$obstacle" data-testid="internet-no-edges" />
        @endif

        @if ($measurement === null && $lookup === null && ! $problem)
            <section class="cdn-panel">
                <x-ui.empty-state icon="phosphor-compass" title="Nothing asked yet" :description="$this->publicSources() ? 'Measure sends test packets from the edges. Look up asks the registries, RIPE RIS and RouteViews.' : 'Measure sends test packets from the edges. Lookups are off: turn on Read public routing and registry data under Platform settings.'" />
            </section>
        @endif

        @if ($measurement)
            <section class="cdn-panel" aria-label="Measured from the edges" data-testid="internet-results" @if ($running($measurement)) wire:poll.2s @endif>
                <h3 class="cdn-panel-title">{{ $measurement->input['value'] }}, measured from the edges</h3>
                @if ($results->isEmpty() && $running($measurement))
                    <x-ui.widget-state state="delayed" title="Asking the edges" description="This can take up to two minutes." />
                @elseif ($results->isEmpty())
                    <x-ui.widget-state state="unavailable" title="Not measured" :description="$measurement->error ?? 'The measurement could not be started.'" data-testid="internet-not-measured" />
                @else
                    <x-ui.data-table caption="Results of each edge" class="cdn-investigate-table cdn-internet-table">
                        <x-slot name="header"><tr>
                            @foreach (['Edge', 'Address', 'Result', 'Ping', 'TCP', 'HTTP and TLS', 'Path'] as $column)<th scope="col">{{ $column }}</th>@endforeach
                            <th scope="col" aria-label="Details"></th>
                        </tr></x-slot>
                        @foreach ($results as $row)
                            @php($hops = $row->result['trace']['hops'] ?? [])
                            <tr wire:key="result-{{ $row->id }}">
                                <td>{{ $row->edge_name }}</td>
                                <td><span class="cdn-code">{{ $row->address }}</span></td>
                                <td><x-ui.status-pill :tone="InternetDetail::tone($row)" appearance="dot">{{ InternetDetail::outcome($row) }}</x-ui.status-pill></td>
                                @foreach (['ping', 'tcp'] as $check)
                                    <td>{{ InternetDetail::ms($row->result[$check]['avg_ms'] ?? null) ?? InternetDetail::state($row->result[$check] ?? null) ?? 'Not asked' }}</td>
                                @endforeach
                                <td>{{ isset($row->result['http']['status_code']) ? 'Status '.$row->result['http']['status_code'] : (InternetDetail::state($row->result['http'] ?? null) ?? 'Not asked') }}</td>
                                <td>{{ $hops === [] ? (InternetDetail::state($row->result['trace'] ?? null) ?? 'Not asked') : trans_choice(':count router|:count routers', count($hops)) }}</td>
                                <td>@if ($row->status === 'completed')<x-filament::button size="xs" color="gray" wire:click="mountAction('details', { id: {{ $row->id }} })" data-testid="internet-result-details">Details</x-filament::button>@endif</td>
                            </tr>
                        @endforeach
                    </x-ui.data-table>
                @endif
            </section>
        @endif

        @if ($lookup)
            @if ($running($lookup))
                <section class="cdn-panel" wire:poll.2s aria-label="Lookup" data-testid="internet-lookup-running">
                    <h3 class="cdn-panel-title">{{ $lookup->input['value'] }}, looked up</h3>
                    <x-ui.widget-state state="delayed" title="Asking the public sources" description="This can take up to a minute." />
                </section>
            @elseif ($lookup->status !== 'succeeded')
                <x-ui.widget-state state="unavailable" title="The lookup did not finish" description="Ask again in a minute." data-testid="internet-lookup-failed" />
            @else
                <div class="cdn-investigate-grid" data-testid="internet-lookup-result">
                    <x-ui.detail-section :title="'Registry entry of '.$lookup->input['value']" :rows="InternetDetail::registry($lookup->result['registry'])" />
                    @foreach ($lookup->result['routing'] ?? [] as $source => $route)
                        <x-ui.detail-section :title="'Seen by '.RoutingSources::NAMES[$source]" :rows="InternetDetail::route($route)" />
                    @endforeach
                </div>
                <p class="cdn-row-meta">Read {{ app(\App\Support\PlatformSettings::class)->formatTimestamp($lookup->result['read_at'], 'Y-m-d H:i:s') }}. The two route collections listen at different places, so small differences between them are normal.</p>
            @endif
        @endif
    </div>
</x-filament-panels::page>
