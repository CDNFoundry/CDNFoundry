@props(['season', 'name' => null, 'greet' => true])
@php($native = $season->nativeGreeting())
{{-- The scene of the season, with its greeting on the dashboards and the sign-in page. It is part of the page, so it never covers data. --}}
<div {{ $attributes->class(['cdn-season cdn-season-banner']) }} data-season="{{ $season->value }}" data-testid="{{ $greet ? 'season-banner' : 'season-scene' }}">
    @if ($greet)
        <p class="cdn-season-greeting">
            <span>{{ $season->greeting(\App\Support\Season::today()) }}{{ filled($name) ? ', '.$name : '' }}</span>
            @if ($native !== null)
                <span class="cdn-season-native" lang="{{ $native['lang'] }}" dir="{{ $native['dir'] }}">{{ $native['text'] }}</span>
            @endif
        </p>
    @endif
    <div class="cdn-season-scene" aria-hidden="true">{!! $season->scene() !!}</div>
</div>
