@props(['season'])
{{-- Hides the decoration and brings it back. The script below the page head keeps aria-pressed in step with the stored choice. --}}
<button type="button" class="fi-icon-btn cdn-season-toggle" data-season-toggle data-testid="season-toggle" aria-pressed="true" aria-label="Seasonal decoration" title="Seasonal decoration">
    <x-filament::icon :icon="$season->icon()" class="size-5" aria-hidden="true" />
</button>
