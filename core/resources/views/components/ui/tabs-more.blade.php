{{-- The end of a tab row: the button and surface of the menu for tabs that do not fit. resources/js/tabs.js shows it when needed. --}}
<button type="button" class="fi-tabs-item cdn-tabs-more" data-testid="tabs-more" aria-expanded="false" hidden>
    <span class="fi-tabs-item-label">More</span>
    <x-filament::icon icon="phosphor-caret-down" />
</button>
<div class="cdn-tabs-menu" aria-hidden="true"></div>
