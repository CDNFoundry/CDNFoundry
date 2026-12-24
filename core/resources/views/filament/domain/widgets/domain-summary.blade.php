<x-filament-widgets::widget>
    <section @if ($pending) wire:poll.5s="pollDomain" @endif class="cdn-domain-summary" data-testid="domain-summary" data-pending="{{ $pending ? 'true' : 'false' }}" aria-label="Domain summary">
        <dl class="cdn-domain-summary-cells">
            @foreach ($cells as $cell)
                <div class="cdn-domain-summary-cell" data-testid="domain-summary-{{ $cell['key'] }}" data-tone="{{ $cell['tone'] ?? 'neutral' }}">
                    <dt class="cdn-domain-summary-label">{{ $cell['label'] }}</dt>
                    <dd class="cdn-domain-summary-value">
                        @if ($cell['dot'])<span class="cdn-domain-summary-dot" aria-hidden="true"></span>@endif
                        <span>{{ $cell['value'] }}</span>
                    </dd>
                    @if (filled($cell['note']))
                        <dd class="cdn-domain-summary-note" title="{{ $cell['note'] }}">{{ $cell['note'] }}</dd>
                    @endif
                </div>
            @endforeach
        </dl>
        <div class="cdn-domain-summary-traffic" data-testid="domain-summary-traffic" data-state="{{ $traffic['state'] }}">
            <h3 class="cdn-domain-summary-label">Requests per hour, last 24 hours</h3>
            @if ($traffic['state'] === 'ready')
                <div class="cdn-domain-summary-bars" aria-hidden="true">
                    @foreach ($traffic['bars'] as $bar)
                        <span style="height: {{ $bar['height'] }}%" title="{{ $bar['label'] }}: {{ number_format($bar['requests']) }} requests"></span>
                    @endforeach
                </div>
                <div class="cdn-domain-summary-axis" aria-hidden="true"><span>24 hours ago</span><span>Now</span></div>
                <dl class="cdn-domain-summary-totals">
                    <div><dt class="cdn-domain-summary-label">Requests</dt><dd class="cdn-domain-summary-total">{{ $traffic['requests'] }}</dd></div>
                    <div><dt class="cdn-domain-summary-label">Bandwidth</dt><dd class="cdn-domain-summary-total">{{ $traffic['bandwidth'] }}</dd></div>
                    <div><dt class="cdn-domain-summary-label">From cache</dt><dd class="cdn-domain-summary-total">{{ $traffic['cached'] }}</dd></div>
                </dl>
            @elseif ($traffic['state'] === 'empty')
                <p class="cdn-domain-summary-message"><strong>No requests in the last 24 hours.</strong> Traffic shows here once a proxied hostname serves requests.</p>
            @else
                <p class="cdn-domain-summary-message" role="status"><strong>Traffic data is unavailable right now.</strong> Serving is not affected.</p>
            @endif
        </div>
    </section>
</x-filament-widgets::widget>
