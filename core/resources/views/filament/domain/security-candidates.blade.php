@php
    $names = ['waf' => 'Managed WAF'];
    $time = fn (string $value): string => \Carbon\CarbonImmutable::parse($value, 'UTC')->format('M j, H:i');
@endphp
@if ($state === 'unavailable')
    <p class="cdn-dl-row">The telemetry store did not answer. Serving is not affected. Try again in a minute.</p>
@elseif ($candidates === [])
    <p data-testid="false-positive-candidates-empty" class="cdn-dl-row" role="status">No data</p>
@else
    <div class="cdn-table-wrap" role="region" aria-label="Possible false positives">
        <table class="cdn-data-table" data-testid="false-positive-candidates">
            <thead>
                <tr>
                    <th scope="col">Client key</th>
                    <th scope="col" class="text-end">Blocked</th>
                    <th scope="col" class="text-end">Challenges solved</th>
                    <th scope="col">Blocked most by</th>
                    <th scope="col">First block to last solve (UTC)</th>
                </tr>
            </thead>
            <tbody>
                @foreach ($candidates as $candidate)
                    <tr class="align-top">
                        <td class="font-mono text-xs">{{ $candidate['client_key'] }}</td>
                        <td class="text-end tabular-nums">{{ number_format($candidate['blocked']) }}</td>
                        <td class="text-end tabular-nums">{{ number_format($candidate['solved']) }}</td>
                        <td class="break-all">{{ $names[$candidate['top_rule']] ?? $candidate['top_rule'] }}</td>
                        <td>{{ $time($candidate['first_blocked']) }} to {{ $time($candidate['last_solved']) }}</td>
                    </tr>
                @endforeach
            </tbody>
        </table>
    </div>
@endif
