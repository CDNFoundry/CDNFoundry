<x-filament-panels::page>
    @foreach ($sections as $section)
        <x-filament::section :heading="$section['title']" :description="$section['description']" data-testid="features-{{ $section['id'] }}">
            <ul class="cdn-features">
                @foreach ($section['features'] as $feature)
                    @php($state = $feature['state'] ?? null)
                    <li data-testid="feature-row">
                        <details>
                            <summary class="cdn-feature">
                                <span class="cdn-feature-name">{{ $feature['name'] }}</span>
                                <span class="cdn-feature-effect">{{ $effects[$feature['effect']] }}</span>
                                @if ($state === null)
                                    <span class="cdn-feature-state">Default: {{ $feature['default'] }}</span>
                                @else
                                    <x-ui.status-pill class="cdn-feature-state" appearance="dot" :tone="$state === 'On' ? 'success' : 'neutral'">{{ $state }}</x-ui.status-pill>
                                @endif
                            </summary>
                            <dl class="cdn-feature-facts">
                                <div class="cdn-feature-purpose"><dt>What it does</dt><dd>{{ $feature['purpose'] }}</dd></div>
                                <div><dt>Needs</dt><dd>{{ $feature['needs'] }}</dd></div>
                                <div><dt>Cost</dt><dd>{{ $feature['cost'] }}</dd></div>
                                <div><dt>Default</dt><dd>{{ $feature['default'] }}. {{ $feature['reason'] }}</dd></div>
                                @if (isset($feature['url']))
                                    <div><dt>Where</dt><dd><a class="cdn-feature-link" href="{{ $feature['url'] }}">Platform settings, {{ $feature['group'] }}</a></dd></div>
                                @endif
                            </dl>
                        </details>
                    </li>
                @endforeach
            </ul>
        </x-filament::section>
    @endforeach
</x-filament-panels::page>
