{{-- The reason behind an interval's state, closed until asked for. Used by both usage tables; `columns` is how many the table has. --}}
@if ($reason !== null)
    <tr class="cdn-usage-reason">
        <td colspan="{{ $columns }}">
            <details data-testid="usage-state-reason">
                <summary>{{ $reason['title'] }}</summary>
                <p>{{ $reason['reason'] }}</p>
                @if ($reason['differences'] !== [])
                    <dl>
                        @foreach ($reason['differences'] as $row)
                            <div>
                                <dt>{{ $row['measure'] }}</dt>
                                <dd>Analytics {{ number_format($row['analytics']) }}, cell counters {{ number_format($row['counted']) }}</dd>
                                <dd>{{ $row['delta'] > 0 ? '+' : '' }}{{ number_format($row['delta']) }} ({{ $row['percent'] }}%)</dd>
                            </div>
                        @endforeach
                    </dl>
                @endif
                <p class="cdn-row-meta">Data for this hour: analytics {{ $reason['complete']['analytics'] ? 'complete' : 'missing' }}, cell counters {{ $reason['complete']['counters'] ? 'complete' : 'incomplete' }}.</p>
            </details>
        </td>
    </tr>
@endif
