<?php

namespace App\Filament\Admin\Pages;

use App\Support\FeatureInventory;
use App\Support\PlatformSettings as SettingsRegistry;
use Filament\Pages\Page;

/** The inventory of optional features. It reads; a feature is turned on where its setting lives. */
class OptionalFeatures extends Page
{
    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-toggle-right';

    protected static ?string $navigationLabel = 'Optional features';

    protected static ?string $title = 'Optional features';

    protected string $view = 'filament.admin.pages.optional-features';

    public static function canAccess(): bool
    {
        return auth()->user()?->isAdmin() === true;
    }

    public function getSubheading(): ?string
    {
        return 'What each feature does, what it needs, and why it starts on or off.';
    }

    protected function getViewData(): array
    {
        $platform = array_map(fn (array $feature): array => [
            ...$feature, 'url' => PlatformSettings::getUrl().'#settings-'.str_replace('_', '-', explode('.', $feature['key'])[0]),
        ], FeatureInventory::platform(app(SettingsRegistry::class)));

        return ['sections' => [
            ['id' => 'platform', 'title' => 'For the whole platform', 'description' => 'Turn these on or off in Platform settings.', 'features' => $platform],
            ['id' => 'domain', 'title' => 'For each domain', 'description' => 'Set on the page of a domain, by its users or by you.', 'features' => FeatureInventory::domain()],
        ], 'effects' => FeatureInventory::EFFECTS];
    }
}
