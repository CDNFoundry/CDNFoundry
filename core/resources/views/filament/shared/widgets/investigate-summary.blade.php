@php
    $unavailable = 'The telemetry store did not answer. Serving is not affected. Try again in a minute.';
    $totals = $summary['totals'] ?? ['state' => 'none'];
    $tables = [
        'networks' => 'Client network', 'hostnames' => 'Hostname', 'as_numbers' => 'AS number', 'rules' => 'Rule or protection',
    ];
    $states = collect(['totals', ...array_keys($tables)])->map(fn (string $part): ?string => $summary[$part]['state'] ?? null);
    $quiet = $totals['state'] === 'ok' && $totals['blocked']['now'] + $totals['challenged']['now'] === 0;
@endphp

<section class="cdn-investigate-summary" aria-labelledby="investigate-summary-title" data-testid="investigate-summary">
    @if ($summary['state'] === 'none')
        <x-ui.empty-state icon="phosphor-magnifying-glass" title="No domain is assigned to you" description="A summary of the last 24 hours appears here for the domains you can see." data-testid="investigate-summary-none" />
    @else
        <div class="cdn-investigate-summary-head">
            <h2 id="investigate-summary-title" class="cdn-investigate-value">Last 24 hours</h2>
            @unless ($quiet || $states->every(fn (?string $state): bool => $state === 'unavailable'))
                <span class="cdn-row-meta">Select a value to search for it</span>
            @endunless
        </div>

        @if ($states->every(fn (?string $state): bool => $state === 'unavailable'))
            <x-ui.widget-state state="unavailable" title="Summary unavailable" :description="$unavailable" data-testid="investigate-summary-unavailable" />
        @else
            @if ($totals['state'] === 'ok')
                <x-ui.kpi-strip :items="[
                    ['label' => 'Requests', 'value' => number_format($totals['requests']['now']), 'note' => $this::change($totals['requests'])],
                    ['label' => 'Blocked', 'value' => number_format($totals['blocked']['now']), 'note' => $this::change($totals['blocked']), 'tone' => $totals['blocked']['now'] > 0 ? 'warning' : 'neutral'],
                    ['label' => 'Challenged', 'value' => number_format($totals['challenged']['now']), 'note' => $this::change($totals['challenged'])],
                ]" />
            @else
                <x-ui.widget-state state="unavailable" title="Totals unavailable" :description="$unavailable" />
            @endif

            @if ($quiet)
                <x-ui.empty-state icon="phosphor-shield-check" title="Nothing was blocked or challenged" description="Search for a value to see its requests. For example:" data-testid="investigate-summary-quiet">
                    <x-slot name="actions">
                        @foreach ($examples as $example)
                            <x-filament::button tag="a" color="gray" :href="$this->link($example)" data-testid="investigate-example">{{ $example }}</x-filament::button>
                        @endforeach
                    </x-slot>
                </x-ui.empty-state>
            @else
                <div class="cdn-investigate-grid">
                    @foreach ($tables as $part => $title)
                        @if ($summary[$part]['state'] === 'unavailable')
                            <x-ui.widget-state state="unavailable" :title="$title.': unavailable'" description="This table could not be loaded in time." data-testid="investigate-top-{{ $part }}" />
                            @continue
                        @endif
                        @continue($summary[$part]['items'] === [])
                        <section class="cdn-panel" aria-label="{{ $title }}" data-testid="investigate-top-{{ $part }}">
                            <x-ui.data-table :caption="$title" auto class="cdn-investigate-table" role="region" tabindex="0" :aria-label="$title">
                                <x-slot name="header"><tr>
                                    <th scope="col">{{ $title }}</th>
                                    <th scope="col" class="cdn-investigate-number">Blocked</th>
                                    <th scope="col" class="cdn-investigate-number">Challenged</th>
                                </tr></x-slot>
                                @foreach ($summary[$part]['items'] as $row)
                                    <tr>
                                        <td class="cdn-investigate-cell" @if (mb_strlen($row['label'] ?? $row['value']) > 32) title="{{ $row['label'] ?? $row['value'] }}" @endif>
                                            @if ($part === 'rules')
                                                @if ($row['domain_id'])<a class="cdn-widget-link" href="{{ $this->rulesLink($row['domain_id']) }}">{{ $row['label'] }}</a>@else{{ $row['label'] }}@endif
                                                @if ($row['domain'])<span class="cdn-row-meta cdn-investigate-owner">{{ $row['domain'] }}</span>@endif
                                            @else
                                                <a class="cdn-widget-link" href="{{ $this->link($row['value']) }}">{{ $row['value'] }}</a>
                                                @if (($row['lists'] ?? []) !== [])<x-ui.status-pill tone="warning" title="{{ implode(', ', $row['lists']) }}">Listed</x-ui.status-pill>@endif
                                            @endif
                                        </td>
                                        <td class="cdn-investigate-number">{{ number_format($row['blocked']) }}</td>
                                        <td class="cdn-investigate-number">{{ number_format($row['challenged']) }}</td>
                                    </tr>
                                @endforeach
                            </x-ui.data-table>
                        </section>
                    @endforeach
                </div>
            @endif
        @endif
    @endif
</section>
