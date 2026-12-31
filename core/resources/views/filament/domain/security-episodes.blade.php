@php
    $names = ['waf' => 'Managed WAF'];
    $rule = fn (string $ref): string => $names[$ref] ?? $ref;
    $columns = [
        ['key' => 'rules', 'unattributed' => 'No rule recorded', 'other' => 'Other rules', 'cell' => '', 'format' => fn (string $v): string => $rule($v)],
        ['key' => 'paths', 'unattributed' => 'No path recorded', 'other' => 'Other paths', 'cell' => 'break-all', 'format' => fn (string $v): string => \Illuminate\Support\Str::limit($v, 40)],
        ['key' => 'client_keys', 'unattributed' => 'No client key recorded', 'other' => 'Other client keys', 'cell' => 'font-mono text-xs', 'format' => fn (string $v): string => $v],
    ];
    $count = fn (int $n): string => number_format($n);
    $time = fn (string $iso): string => \Carbon\CarbonImmutable::parse($iso)->utc()->format('M j, H:i');
@endphp
@if ($state === 'unavailable')
    <p class="cdn-dl-row">The telemetry store did not answer. Serving is not affected. Try again in a minute.</p>
@elseif ($episodes === [])
    <p data-testid="attack-episodes-empty" class="cdn-dl-row" role="status">No data</p>
@else
    <div class="cdn-table-wrap" role="region" aria-label="Attack episodes">
        <table class="cdn-data-table" data-testid="attack-episodes">
            <thead>
                <tr>
                    <th scope="col">Time (UTC)</th>
                    <th scope="col" class="text-end">Blocked</th>
                    <th scope="col" class="text-end">Peak per minute</th>
                    <th scope="col">Top rules</th>
                    <th scope="col">Top paths</th>
                    <th scope="col">Top client keys</th>
                </tr>
            </thead>
            <tbody>
                @foreach ($episodes as $episode)
                    <tr class="align-top">
                        <td>{{ $time($episode['start']) }} to {{ $time($episode['end']) }}<br><span class="text-xs">{{ $episode['duration_minutes'] }} min</span></td>
                        <td class="text-end tabular-nums">{{ number_format($episode['blocked']) }}</td>
                        <td class="text-end tabular-nums">{{ number_format($episode['peak_per_minute']) }}</td>
                        @foreach ($columns as $column)
                            <td class="{{ $column['cell'] }}" data-testid="attack-episode-{{ $column['key'] }}">
                                @php
                                    $rows = $episode['top_'.$column['key']];
                                    $missing = $episode['unattributed'][$column['key']] ?? 0;
                                    $beyond = $episode['beyond_top'][$column['key']] ?? 0;
                                @endphp
                                @foreach ($rows as $row)
                                    <div>{{ $column['format']($row['value']) }} ({{ $count($row['blocked']) }})</div>
                                @endforeach
                                @if ($beyond > 0)
                                    <div class="cdn-episode-remainder" data-testid="attack-episode-{{ $column['key'] }}-other">{{ $column['other'] }} ({{ $count($beyond) }})</div>
                                @endif
                                @if ($missing > 0)
                                    <div class="cdn-episode-remainder" data-testid="attack-episode-{{ $column['key'] }}-unattributed">{{ $column['unattributed'] }} ({{ $count($missing) }})</div>
                                @endif
                                @if ($rows === [] && $beyond === 0 && $missing === 0)
                                    <span class="cdn-episode-remainder">None</span>
                                @endif
                            </td>
                        @endforeach
                    </tr>
                @endforeach
            </tbody>
        </table>
    </div>
@endif
