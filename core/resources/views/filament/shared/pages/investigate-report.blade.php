@php
    $subject = $report['subject'];
    $traffic = $report['traffic'];
    $unavailable = 'This part could not be loaded. Serving is not affected. A very wide search can run out of time: choose a shorter time range, or look at one domain.';
    // A heading stands over its values: numbers and their heading are aligned at the end.
    $head = fn (array $columns, array $numbers = []): \Illuminate\Support\HtmlString => new \Illuminate\Support\HtmlString('<tr>'.implode('', array_map(fn (string $column): string => '<th scope="col"'.(in_array($column, $numbers, true) ? ' class="cdn-investigate-number"' : '').'>'.e($column).'</th>', $columns)).'</tr>');
@endphp

<div class="cdn-investigate-subject" data-testid="investigate-subject">
    <h2 class="cdn-investigate-value">{{ $subject['value'] }}</h2>
    <x-ui.status-pill tone="neutral">{{ $subject['label'] }}</x-ui.status-pill>
    @if ($report['address'])
        <span class="cdn-row-meta" data-testid="investigate-location">{{ $this->countryName($report['address']['country']) }}@if ($report['address']['asn']), <a class="cdn-widget-link" href="{{ $this->link('AS'.$report['address']['asn']) }}">AS{{ $report['address']['asn'] }}</a>@endif</span>
    @endif
    @if ($report['domain'])
        <span class="cdn-row-meta">{{ $report['domain']['name'] }}</span>
    @endif
</div>

@if ($subject['widened_from'])
    <p class="cdn-row-meta" data-testid="investigate-widened">Client addresses are masked, so this report covers {{ $subject['value'] }}, the network of {{ $subject['widened_from'] }}.</p>
@endif
@if ($report['window_note'])
    <p class="cdn-row-meta" data-testid="investigate-shortened">Showing the last 24 hours. {{ $report['window_note'] }}</p>
@endif
@if ($report['sampled'])
    <p class="cdn-row-meta">{{ \App\Support\RawRequestRows::NOTICE }}</p>
@endif

@if ($report['threat_lists'] !== [])
    <section class="cdn-panel" aria-label="Public threat lists" data-testid="investigate-threat-lists">
        <h3 class="cdn-panel-title">Public threat lists</h3>
        <x-ui.data-table caption="Public threat lists" class="cdn-investigate-table" role="region" tabindex="0" aria-label="Public threat lists">
            <x-slot name="header">{!! $head(['List', 'Result', 'Matching entry', 'Read']) !!}</x-slot>
            @foreach ($report['threat_lists'] as $list)
                <tr>
                    <td title="{{ $list['meaning'] }} Source: {{ $list['credit'] }}.">{{ $list['label'] }}</td>
                    <td>
                        @if (! $list['available'])
                            <x-ui.status-pill tone="neutral" appearance="dot">Not downloaded</x-ui.status-pill>
                        @else
                            <x-ui.status-pill :tone="$list['listed'] ? 'warning' : 'success'" appearance="dot">{{ $list['listed'] ? 'Listed' : 'Not listed' }}</x-ui.status-pill>
                        @endif
                    </td>
                    <td class="cdn-investigate-cell" title="{{ implode(', ', $list['entries']) }}">{{ implode(', ', $list['entries']) }}</td>
                    <td>
                        {{ $list['updated_at'] === null ? 'Never' : $this->formatTime($list['updated_at']) }}
                        @if ($list['stale'])<x-ui.status-pill tone="warning">Old</x-ui.status-pill>@endif
                    </td>
                </tr>
            @endforeach
        </x-ui.data-table>
        <p class="cdn-row-meta cdn-investigate-note">{{ collect($report['threat_lists'])->pluck('credit')->unique()->implode('. ') }}. A listing is a report by its source, not proof. Nothing is blocked.</p>
    </section>
@endif

@if ($traffic['state'] === 'unavailable')
    <x-ui.widget-state state="unavailable" title="Traffic unavailable" :description="$unavailable" data-testid="investigate-traffic-unavailable" />
@elseif ($traffic['state'] === 'none')
    <x-ui.widget-state state="no_data" title="No stored traffic to read" :description="$report['domain'] === null && in_array($subject['type'], ['domain', 'url'], true) ? 'No domain you can see serves this name.' : 'No domain is assigned to you.'" data-testid="investigate-traffic-none" />
@elseif ($traffic['totals']['requests'] === 0)
    <x-ui.widget-state state="no_data" title="No requests" description="No stored request in this range matches." data-testid="investigate-traffic-empty" />
@else
    <x-ui.kpi-strip :items="array_values(array_filter([
        ['label' => 'Requests', 'value' => number_format($traffic['totals']['requests'])],
        ['label' => 'Blocked', 'value' => number_format($traffic['totals']['blocked']), 'tone' => $traffic['totals']['blocked'] > 0 ? 'warning' : 'neutral'],
        ['label' => '5xx errors', 'value' => number_format($traffic['totals']['errors'])],
        $report['address'] && $subject['type'] === 'address' ? null : ['label' => 'Client addresses', 'value' => number_format($traffic['totals']['addresses'])],
        ['label' => 'Last seen', 'value' => $this->formatTime($traffic['totals']['last_seen']), 'note' => 'First '.$this->formatTime($traffic['totals']['first_seen'])],
    ]))" />

    <div class="cdn-investigate-grid">
        @foreach (['domains' => 'Domains', 'countries' => 'Countries', 'asns' => 'Networks', 'addresses' => 'Client networks', 'paths' => 'Paths'] as $key => $title)
            @continue($traffic[$key] === [])
            <section class="cdn-panel" aria-label="{{ $title }}" data-testid="investigate-{{ $key }}">
                <x-ui.data-table :caption="$title" auto class="cdn-investigate-table" role="region" tabindex="0" :aria-label="$title">
                    <x-slot name="header">{!! $head([$title, 'Requests', 'Blocked'], ['Requests', 'Blocked']) !!}</x-slot>
                    @foreach ($traffic[$key] as $row)
                        <tr>
                            <td class="cdn-investigate-cell">
                                @switch($key)
                                    @case('domains') <a class="cdn-widget-link" href="{{ $this->link($row['name']) }}">{{ $row['name'] }}</a> @break
                                    @case('countries') {{ $this->countryName($row['value']) }} @break
                                    @case('asns') @if ((int) $row['value'] > 0)<a class="cdn-widget-link" href="{{ $this->link('AS'.$row['value']) }}">AS{{ $row['value'] }}</a>@else Unknown @endif @break
                                    @case('addresses') @if ($row['value'] === 'unknown') Unknown @else <a class="cdn-widget-link" href="{{ $this->link($row['value']) }}">{{ $row['value'] }}</a> @endif @break
                                    @default <span class="cdn-code" title="{{ $row['value'] }}">{{ $row['value'] }}</span>
                                @endswitch
                            </td>
                            <td class="cdn-investigate-number">{{ number_format($row['requests']) }}</td>
                            <td class="cdn-investigate-number">{{ number_format($row['blocked']) }}</td>
                        </tr>
                    @endforeach
                </x-ui.data-table>
            </section>
        @endforeach
    </div>
@endif

@if ($report['dns']['state'] === 'ok' && $report['dns']['queries'] > 0)
    <p class="cdn-row-meta" data-testid="investigate-dns">{{ number_format($report['dns']['queries']) }} DNS queries from it in this range.</p>
@elseif ($report['dns']['state'] === 'unavailable')
    <p class="cdn-row-meta" data-testid="investigate-dns">DNS queries could not be loaded.</p>
@endif

@if ($report['decisions']['state'] === 'unavailable')
    <x-ui.widget-state state="unavailable" title="Security decisions unavailable" :description="$unavailable" data-testid="investigate-decisions-unavailable" />
@elseif ($report['decisions']['state'] === 'ok' && $report['decisions']['items'] !== [])
    <section class="cdn-panel" aria-label="Security decisions" data-testid="investigate-decisions">
        <h3 class="cdn-panel-title">Security decisions</h3>
        <x-ui.data-table caption="Security decisions" class="cdn-investigate-table" role="region" tabindex="0" aria-label="Security decisions">
            <x-slot name="header">{!! $head(['Reason', 'Rule', 'Domain', 'Requests'], ['Requests']) !!}</x-slot>
            @foreach ($report['decisions']['items'] as $row)
                <tr>
                    <td>{{ str($row['reason'] !== '' ? $row['reason'] : 'logged')->replace('_', ' ')->ucfirst() }}</td>
                    <td class="cdn-investigate-cell">{{ $row['description'] ?? ($row['rule'] !== '' ? $row['rule'] : 'None') }}</td>
                    <td class="cdn-investigate-cell">{{ $row['domain'] }}</td>
                    <td class="cdn-investigate-number">{{ number_format($row['requests']) }}</td>
                </tr>
            @endforeach
        </x-ui.data-table>
    </section>
@endif

@if ($report['rules'] !== null && $report['rules']['items'] !== [])
    <section class="cdn-panel" aria-label="Firewall rules" data-testid="investigate-rules">
        <h3 class="cdn-panel-title">Firewall rules that name it</h3>
        <x-ui.data-table caption="Firewall rules that name it" class="cdn-investigate-table" role="region" tabindex="0" aria-label="Firewall rules that name it">
            <x-slot name="header">{!! $head(['Domain', 'Rule', 'Action', 'State']) !!}</x-slot>
            @foreach ($report['rules']['items'] as $rule)
                <tr>
                    <td class="cdn-investigate-cell">{{ $rule['domain'] }}</td>
                    <td class="cdn-investigate-cell">{{ $rule['description'] }}</td>
                    <td>{{ \App\Support\SecurityRuleData::ACTION_LABELS[$rule['action']] ?? $rule['action'] }}</td>
                    <td><x-ui.status-pill :tone="$rule['enabled'] ? 'success' : 'neutral'" appearance="dot">{{ $rule['enabled'] ? 'On' : 'Off' }}</x-ui.status-pill></td>
                </tr>
            @endforeach
        </x-ui.data-table>
        @unless ($report['rules']['complete'])<p class="cdn-row-meta cdn-investigate-note">Not every rule was compared. Open a domain to see all of its rules.</p>@endunless
    </section>
@endif

@if ($report['ip_lists'] !== null && ($report['ip_lists']['items'] !== [] || ! $report['ip_lists']['complete']))
    <section class="cdn-panel" aria-label="IP lists" data-testid="investigate-ip-lists">
        <h3 class="cdn-panel-title">IP lists</h3>
        <x-ui.data-table caption="IP lists" class="cdn-investigate-table" role="region" tabindex="0" aria-label="IP lists">
            <x-slot name="header">{!! $head(['Domain', 'List', 'Entry', 'Rules using it'], ['Rules using it']) !!}</x-slot>
            @foreach ($report['ip_lists']['items'] as $list)
                <tr>
                    <td class="cdn-investigate-cell">{{ $list['domain'] }}</td>
                    <td>{{ $list['list'] }}</td>
                    <td>{{ $list['entry'] ?? number_format($list['entries']).' entries' }}</td>
                    <td class="cdn-investigate-number">{{ number_format($list['used_by_rules']) }}</td>
                </tr>
            @endforeach
        </x-ui.data-table>
        @unless ($report['ip_lists']['complete'])<p class="cdn-row-meta cdn-investigate-note">Not every list was compared.</p>@endunless
    </section>
@endif

@if ($report['reputation'])
    <section class="cdn-panel" aria-label="Client reputation" data-testid="investigate-reputation">
        <h3 class="cdn-panel-title">{!! \App\Support\FilamentHelp::label('Client reputation', 'Shadow bands from what several cells reported. They change no request.') !!}</h3>
        <x-ui.data-table caption="Client reputation" class="cdn-investigate-table" role="region" tabindex="0" aria-label="Client reputation">
            <x-slot name="header">{!! $head(['Client', 'Band', 'Score', 'Domains'], ['Score', 'Domains']) !!}</x-slot>
            @foreach ($report['reputation'] as $row)
                <tr>
                    <td>{{ $row['client'] }}</td>
                    <td><x-ui.status-pill :tone="$row['band'] === 'high' ? 'danger' : 'warning'" appearance="dot">{{ ucfirst($row['band']) }}</x-ui.status-pill></td>
                    <td class="cdn-investigate-number">{{ number_format($row['score']) }}</td>
                    <td class="cdn-investigate-number">{{ number_format($row['domains']) }}</td>
                </tr>
            @endforeach
        </x-ui.data-table>
    </section>
@endif

@if ($report['requests']['state'] === 'unavailable')
    <x-ui.widget-state state="unavailable" title="Recent requests unavailable" :description="$unavailable" data-testid="investigate-requests-unavailable" />
@elseif ($report['requests']['state'] === 'ok' && $report['requests']['items'] !== [])
    <section class="cdn-panel" aria-label="Recent requests" data-testid="investigate-requests">
        <h3 class="cdn-panel-title">Recent requests</h3>
        <x-ui.data-table caption="Recent requests" class="cdn-investigate-table" role="region" tabindex="0" aria-label="Recent requests">
            <x-slot name="header">{!! $head(['Time', 'Client', 'Request', 'Status', 'Request ID']) !!}</x-slot>
            @foreach ($report['requests']['items'] as $row)
                <tr>
                    <td>{{ $this->formatTime($row['occurred_at']) }}</td>
                    <td>{{ $row['client_ip'] }}</td>
                    <td class="cdn-investigate-cell" title="{{ $row['method'] }} {{ $row['hostname'] }}{{ $row['path'] }}">{{ $row['method'] }} {{ $row['hostname'] }}{{ $row['path'] }}</td>
                    <td>{{ $row['status'] }}@if ($row['security_action'] === 'block') <x-ui.status-pill tone="warning">Blocked</x-ui.status-pill>@endif</td>
                    <td class="cdn-investigate-cell">@if ($row['request_id'] !== '')<a class="cdn-widget-link cdn-code" href="{{ $this->link($row['request_id']) }}">{{ $row['request_id'] }}</a>@endif</td>
                </tr>
            @endforeach
        </x-ui.data-table>
    </section>
@endif
