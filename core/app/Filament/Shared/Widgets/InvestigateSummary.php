<?php

namespace App\Filament\Shared\Widgets;

use App\Models\Domain;
use App\Support\Investigate\Investigation;
use App\Support\Investigate\RefusalSummary;
use App\Support\Investigate\Viewer;
use Filament\Facades\Filament;
use Filament\Widgets\Widget;
use Livewire\Attributes\Locked;

/**
 * The last 24 hours under the Investigate search box, until a search runs. It loads after the page and apart from it, so a
 * search never waits for it.
 */
class InvestigateSummary extends Widget
{
    protected static bool $isDiscovered = false;

    protected string $view = 'filament.shared.widgets.investigate-summary';

    protected ?string $placeholderHeight = '34rem';

    /** The address of the Investigate page the widget is on. */
    #[Locked]
    public string $page = '';

    public static function canView(): bool
    {
        return Investigation::enabled();
    }

    public function link(string $value): string
    {
        return $this->page.'?'.http_build_query(['q' => $value]);
    }

    /** Where a domain's firewall rules are changed. */
    public function rulesLink(int $domain): string
    {
        return Filament::getCurrentPanel()->getModelResource(Domain::class)::getUrl('view', ['record' => $domain, 'relation' => 'firewall']);
    }

    /**
     * The change against the day before, in words.
     *
     * @param  array{now: int, before: int}  $count
     */
    public static function change(array $count): ?string
    {
        ['now' => $now, 'before' => $before] = $count;
        if ($before === 0) {
            return $now === 0 ? null : 'None the day before';
        }
        $ratio = $now / $before;
        $percent = (int) round(abs($ratio - 1) * 100);

        return match (true) {
            $ratio >= 2 => number_format($ratio, $ratio < 10 ? 1 : 0).' times the day before',
            $percent === 0 => 'About the same as the day before',
            default => "{$percent}% ".($ratio > 1 ? 'more' : 'fewer').' than the day before',
        };
    }

    protected function getViewData(): array
    {
        $summary = app(RefusalSummary::class)->for(auth()->user());

        return [
            'summary' => $summary,
            'examples' => $summary['state'] === 'none' ? [] : ['203.0.113.0/24', 'AS64500', (new Viewer(auth()->user()))->domains()->orderBy('domains.name')->value('domains.name') ?? 'example.com'],
        ];
    }
}
