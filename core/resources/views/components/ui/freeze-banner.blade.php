@props(['since', 'reason' => null])

<div class="cdn-freeze-banner" role="status" data-testid="freeze-banner">
    <x-filament::icon icon="phosphor-lock" class="cdn-freeze-banner-icon" />
    <p>
        <strong>Changes are frozen</strong> since {{ $since }}. Traffic, DNS and certificate renewal continue.
        @if ($reason)<span class="cdn-freeze-banner-reason">Reason: {{ $reason }}</span>@endif
    </p>
</div>
