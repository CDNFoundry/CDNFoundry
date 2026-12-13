{{-- The details sheet of an audit record or operation: one titled section per group of stored values. --}}
<div class="cdn-record-sheet" data-testid="{{ $testid }}">
    @foreach ($sections as $section)
        @if (($section['text'] ?? null) !== null)
            <section class="cdn-panel" aria-label="{{ $section['title'] }}">
                <div class="cdn-panel-head"><h3 class="cdn-panel-title">{{ $section['title'] }}</h3></div>
                <p class="cdn-record-text">{{ $section['text'] }}</p>
            </section>
        @else
            <x-ui.detail-section :title="$section['title']" :rows="$section['rows']" />
        @endif
    @endforeach
</div>
