<?php

namespace App\Providers\Filament;

use App\Filament\Admin\Pages\AdminDashboard;
use App\Filament\Domain\Pages\DomainDashboard;
use App\Filament\InitialsAvatarProvider;
use App\Filament\Shared\ProtectionNotices;
use App\Support\Season;
use Closure;
use Filament\Panel;
use Filament\Schemas\Components\Tabs;
use Filament\Support\Colors\Color;
use Filament\View\PanelsRenderHook;
use Illuminate\Support\Facades\Blade;

/** The shell behavior both panels share: theme, accent, search key binding, SPA navigation, and the version footer. */
class PanelDesign
{
    /** Kumo's brand blue as Filament's primary 600, the shade Filament fills buttons with. */
    public const BRAND = 'oklch(0.5772 0.2324 260)';

    /** The end of every tab row, where the "More" menu sits. */
    private const TABS_END = 'cdn::tabs.end';

    /** Neutral greys whose darkest shades are a soft charcoal, so dark mode is never pure black. */
    public const GRAY = [
        50 => 'oklch(0.966 0.003 286)',
        100 => 'oklch(0.948 0.003 286)',
        200 => 'oklch(0.922 0 0)',
        300 => 'oklch(0.87 0 0)',
        400 => 'oklch(0.708 0 0)',
        500 => 'oklch(0.556 0 0)',
        600 => 'oklch(0.439 0 0)',
        700 => 'oklch(0.371 0.005 286)',
        800 => 'oklch(0.32 0.005 286)',
        900 => 'oklch(0.235 0.004 286)',
        950 => 'oklch(0.18 0.004 286)',
    ];

    public static function apply(Panel $panel): Panel
    {
        PhosphorIcons::register();
        Tabs::configureUsing(fn (Tabs $tabs): Tabs => $tabs->endRenderHooks([self::TABS_END]));

        self::decorate($panel);

        return $panel
            ->defaultAvatarProvider(InitialsAvatarProvider::class)
            ->viteTheme('resources/css/filament/shared/theme.css')
            ->colors([
                'primary' => array_replace(Color::Blue, [600 => self::BRAND]),
                'gray' => self::GRAY,
                'danger' => Color::Red,
                'warning' => Color::Orange,
                'success' => Color::Emerald,
                'info' => Color::Blue,
            ])
            ->sidebarCollapsibleOnDesktop()
            ->globalSearchKeyBindings(['command+k', 'ctrl+k'])
            ->globalSearchDebounce('300ms')
            ->spa()
            ->renderHook(PanelsRenderHook::HEAD_END, fn (): string => Blade::render("@vite(['resources/js/lists.js', 'resources/js/notices.js', 'resources/js/tabs.js'])"))
            ->renderHook(self::TABS_END, fn (): string => Blade::render('<x-ui.tabs-more />'))
            ->renderHook(PanelsRenderHook::SIDEBAR_FOOTER, fn (): string => Blade::render('<x-ui.sidebar-footer />'))
            ->renderHook(PanelsRenderHook::BODY_START, fn (): string => ProtectionNotices::banner());
    }

    /** The decoration of a new year, when the control plane's date falls in one. See App\Support\Season. */
    private static function decorate(Panel $panel): void
    {
        $dashboards = [AdminDashboard::class, DomainDashboard::class];
        $hook = fn (string $view, array $data = []): Closure => function () use ($view, $data): string {
            $season = Season::current();

            return $season === null ? '' : view("components.season.{$view}", ['season' => $season, ...array_map(value(...), $data)])->render();
        };

        $panel
            ->renderHook(PanelsRenderHook::HEAD_START, $hook('script'))
            ->renderHook(PanelsRenderHook::USER_MENU_BEFORE, $hook('toggle'))
            ->renderHook(PanelsRenderHook::SIDEBAR_FOOTER, $hook('banner', ['greet' => false]))
            ->renderHook(PanelsRenderHook::SIMPLE_PAGE_START, $hook('banner'))
            ->renderHook(PanelsRenderHook::SIMPLE_PAGE_START, $hook('fall'))
            ->renderHook(PanelsRenderHook::PAGE_START, $hook('banner', ['name' => fn (): ?string => auth()->user()?->name]), $dashboards)
            ->renderHook(PanelsRenderHook::PAGE_START, $hook('fall'), $dashboards);
    }
}
