@props(['season'])
{{-- A few flakes or petals over the dashboards and the sign-in page. They take no clicks and stop under reduced motion. --}}
<div class="cdn-season cdn-season-fall" data-season="{{ $season->value }}" data-testid="season-fall" aria-hidden="true">
    @for ($i = 0; $i < 26; $i++)
        <i style="--x: {{ ($i * 37 + 11) % 100 }}; --size: {{ 3 + ($i * 5) % 5 }}; --time: {{ 14 + ($i * 7) % 13 }}s; --wait: -{{ ($i * 11) % 27 }}s; --drift: {{ (($i * 13) % 9) - 4 }}"></i>
    @endfor
</div>
