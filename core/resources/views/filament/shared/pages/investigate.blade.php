<x-filament-panels::page>
    <div class="cdn-logs">
        <form class="cdn-investigate-search" wire:submit="search" role="search">
            <x-filament::input.wrapper class="cdn-investigate-query" prefix-icon="phosphor-magnifying-glass">
                <x-filament::input type="search" wire:model="q" maxlength="2048" autocomplete="off" spellcheck="false" aria-label="Search for an address, network, AS number, domain, URL or request ID" placeholder="203.0.113.9, 2001:db8::/48, AS64500, example.com, a URL or a request ID" data-testid="investigate-query" />
            </x-filament::input.wrapper>
            <x-filament::input.wrapper>
                <x-filament::input.select wire:model.live="window" aria-label="Time range" data-testid="investigate-window">
                    <option value="">Default range</option>
                    @foreach (\App\Support\Investigate\Investigation::WINDOWS as $value => $label)
                        <option value="{{ $value }}">{{ $label }}</option>
                    @endforeach
                </x-filament::input.select>
            </x-filament::input.wrapper>
            <x-filament::button type="submit" wire:loading.attr="disabled" wire:target="search" data-testid="investigate-search">Search</x-filament::button>
        </form>

        @if ($problem)
            <x-ui.widget-state state="invalid" title="This search cannot run" :description="$problem" data-testid="investigate-invalid" />
        @elseif ($report === null)
            <x-ui.empty-state icon="phosphor-magnifying-glass" title="Search one value" data-testid="investigate-empty"
                description="The report shows the stored requests, firewall decisions and lists for it. A URL is compared, never opened." />
        @else
            @include('filament.shared.pages.investigate-report')
            @include('filament.shared.pages.investigate-outside')
        @endif
    </div>
</x-filament-panels::page>
