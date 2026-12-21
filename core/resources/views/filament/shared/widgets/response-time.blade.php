<x-filament-widgets::widget>
    <x-filament::section heading="Response time" description="Total time includes sending the response to the client. Every time is measured in the cell, not in the visitor's browser." data-testid="response-time">
        @if ($filtered)
            <p class="cdn-row-meta mb-2" data-testid="response-time-filtered">{{ $filtered }}</p>
        @endif
        @if (method_exists($this, 'ignoredFilterNames'))
            <x-ui.filter-notice :names="$this->ignoredFilterNames()" />
        @endif
        @if ($state === 'unavailable')
            <x-ui.widget-state state="unavailable" description="Response times could not be loaded. Serving is not affected." />
        @elseif ($state === 'no_data')
            <x-ui.widget-state state="no_data" description="No request with a recorded timing is in this range." />
        @else
            <div class="flex justify-end">
                <label class="w-40">
                    <span class="cdn-field-label">Cache</span>
                    <select wire:model.live="cache" class="cdn-filter-select" data-testid="response-time-cache">
                        <option value="">All</option>
                        @foreach ($cacheResults as $result)
                            <option value="{{ $result }}">{{ $result }}</option>
                        @endforeach
                    </select>
                </label>
            </div>
            @if ($split)
                <div class="mt-3" data-testid="response-time-split">
                    <p class="cdn-row-meta mb-1.5">The median request, by where the time went. Medians do not add up exactly.</p>
                    <div class="cdn-split" role="img" aria-label="Median request: {{ collect($split)->map(fn ($part) => $part['label'].' '.$part['text'])->join(', ') }}">
                        @foreach ($split as $part)
                            <span class="cdn-split-part cdn-split-{{ $part['key'] }}" style="width: {{ $part['share'] }}%"></span>
                        @endforeach
                    </div>
                    <ul class="cdn-split-legend">
                        @foreach ($split as $part)
                            <li><span class="cdn-split-swatch cdn-split-{{ $part['key'] }}" aria-hidden="true"></span>{{ $part['label'] }} <strong>{{ $part['text'] }}</strong></li>
                        @endforeach
                    </ul>
                </div>
            @endif
            {{-- One row per measure in four groups, so a reader can tell CDN time, origin time, and delivery time apart. --}}
            <x-ui.data-table caption="Response time percentiles" auto class="mt-3 [&_.cdn-data-table]:min-w-[34rem]" role="region" tabindex="0" aria-label="Response time percentiles, scrolls sideways on a narrow screen" data-testid="response-time-overall">
                <x-slot:header><tr>
                    <th class="text-left">Measure</th>
                    @foreach (['p50' => 'P50 (ms)', 'p95' => 'P95 (ms)', 'p99' => 'P99 (ms)', 'requests' => 'Requests measured'] as $key => $label)
                        <th class="text-right">{{ \App\Support\FilamentHelp::label($label, \App\Filament\Shared\Widgets\ResponseTimeWidget::PERCENTILE_HELP[$key]) }}</th>
                    @endforeach
                </tr></x-slot:header>
                @foreach ($overall as $group)
                    <tr><td colspan="5" class="cdn-row-meta px-3 pt-3 pb-1 font-medium">{{ $group['group'] }}</td></tr>
                    @foreach ($group['rows'] as $row)
                        <tr data-testid="response-time-row-{{ $row['key'] }}">
                            <td class="px-3 py-2 font-medium">{{ \App\Support\FilamentHelp::label($row['label'], $row['help']) }}</td>
                            @if ($row['measured'])
                                <td class="px-3 py-2 text-right tabular-nums">{{ $row['p50'] }}</td><td class="px-3 py-2 text-right tabular-nums">{{ $row['p95'] }}</td><td class="px-3 py-2 text-right tabular-nums">{{ $row['p99'] }}</td>
                            @else
                                <td colspan="3" class="cdn-row-meta px-3 py-2 text-right">No requests measured</td>
                            @endif
                            <td class="px-3 py-2 text-right tabular-nums">{{ $row['requests'] }}</td>
                        </tr>
                    @endforeach
                @endforeach
            </x-ui.data-table>

            <div class="mt-5 flex flex-wrap items-center justify-between gap-3">
                <x-filament::tabs label="Response time breakdown" class="cdn-widget-tabs">
                    @foreach ($tabs as $key => $label)
                        <x-filament::tabs.item :active="$active === $key" wire:click="selectTab('{{ $key }}')" data-testid="response-time-tab-{{ $key }}">{{ $label }}</x-filament::tabs.item>
                    @endforeach
                </x-filament::tabs>
                <label class="w-40">
                    <span class="sr-only">Measure in the breakdown</span>
                    <select wire:model.live="measure" class="cdn-filter-select" data-testid="response-time-measure">
                        @foreach ($groups as $group => $keys)
                            <optgroup label="{{ $group }}">
                                @foreach ($keys as $key)
                                    <option value="{{ $key }}">{{ $measures[$key] }}</option>
                                @endforeach
                            </optgroup>
                        @endforeach
                    </select>
                </label>
            </div>
            <div class="mt-3" wire:loading.class="opacity-60" wire:target="selectTab,measure,cache,showMore,showFewer">
                @if ($note)
                    <p class="cdn-row-meta mb-2">{{ $note }}</p>
                @endif
                @if ($breakdownState === 'unavailable')
                    <x-ui.widget-state state="unavailable" description="This breakdown could not be loaded. Serving is not affected." />
                @elseif ($breakdownState === 'no_data')
                    <x-ui.widget-state state="no_data" :description="'No requests measured for ' . strtolower($measures[$shown]) . ' in this breakdown.'" />
                @else
                    <x-ui.data-table :caption="$measures[$shown] . ' by ' . strtolower($tabs[$active])" auto class="[&_.cdn-data-table]:min-w-[36rem]" role="region" tabindex="0" :aria-label="$measures[$shown] . ' by ' . strtolower($tabs[$active]) . ', scrolls sideways on a narrow screen'" data-testid="response-time-breakdown">
                        <x-slot:header><tr>
                            <th class="text-left">{{ str($tabs[$active])->singular() }}</th>
                            @if ($active === 'path')<th class="hidden text-left md:table-cell">Hostname</th>@endif
                            @foreach (['p50' => 'P50 (ms)', 'p95' => 'P95 (ms)', 'p99' => 'P99 (ms)', 'requests' => 'Requests measured'] as $key => $label)
                                <th class="text-right">{{ \App\Support\FilamentHelp::label($label, \App\Filament\Shared\Widgets\ResponseTimeWidget::PERCENTILE_HELP[$key]) }}</th>
                            @endforeach
                        </tr></x-slot:header>
                        @foreach ($rows as $row)
                            <tr>
                                <td class="px-3 py-2 font-medium" @if (mb_strlen($row['label']) > 32) title="{{ $row['label'] }}" @endif><span @class(['cdn-code' => $active === 'path'])>{{ $row['label'] }}</span></td>
                                @if ($active === 'path')<td class="hidden px-3 py-2 md:table-cell">{{ $row['hostname'] }}</td>@endif
                                @if ($row['measured'])
                                    <td class="px-3 py-2 text-right tabular-nums">{{ $row['p50'] }}</td><td class="px-3 py-2 text-right tabular-nums">{{ $row['p95'] }}</td><td class="px-3 py-2 text-right tabular-nums">{{ $row['p99'] }}</td>
                                @else
                                    <td colspan="3" class="cdn-row-meta px-3 py-2 text-right">No requests measured</td>
                                @endif
                                <td class="px-3 py-2 text-right tabular-nums">{{ $row['requests'] }}</td>
                            </tr>
                        @endforeach
                    </x-ui.data-table>
                    @include('filament.domain.widgets.analytics.more', ['hasMore' => $hasMore, 'expanded' => $this->limit > 10, 'more' => 'showMore', 'fewer' => 'showFewer', 'testid' => 'response-time-more'])
                @endif
            </div>
        @endif
    </x-filament::section>
</x-filament-widgets::widget>
