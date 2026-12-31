<?php

namespace App\Filament\Admin\Pages;

use App\Filament\Admin\Pages\Concerns\BuildsSettingFields;
use App\Filament\Shared\EarlierValuesAction;
use App\Support\Crawlers\CrawlerRanges;
use App\Support\PlatformSettings as SettingsRegistry;
use App\Support\Protection\Freeze;
use Filament\Actions\Action;
use Filament\Forms\Components\Textarea;
use Filament\Infolists\Components\TextEntry;
use Filament\Notifications\Notification;
use Filament\Pages\Page;
use Filament\Schemas\Components\Section;
use Filament\Schemas\Schema;
use Illuminate\Support\Carbon;
use Illuminate\Support\Facades\DB;
use Illuminate\Validation\ValidationException;

class PlatformSettings extends Page
{
    use BuildsSettingFields;

    protected static string|\BackedEnum|null $navigationIcon = 'phosphor-sliders-horizontal';

    protected static ?string $navigationLabel = 'Platform settings';

    protected static ?string $title = 'Platform settings';

    protected string $view = 'filament.admin.pages.platform-settings';

    public ?array $data = [];

    public function getSubheading(): ?string
    {
        return 'Defaults apply to every domain; each setting shows its default.';
    }

    protected function getHeaderActions(): array
    {
        return [
            Action::make('freeze')->label('Freeze changes')->icon('phosphor-lock')->color('danger')->outlined()
                ->visible(fn (): bool => Freeze::current() === null)
                ->requiresConfirmation()->modalHeading('Freeze every change?')
                ->modalDescription('No one can change domains, DNS, edges, users or settings until the freeze is lifted. Traffic, DNS, certificate renewal and running protection continue.')
                ->schema([Textarea::make('reason')->label('Reason')->placeholder('An administrator account may be stolen')->helperText('Shown to administrators while the freeze is on.')->required()->maxLength(500)->rows(3)])
                ->modalSubmitActionLabel('Freeze changes')
                ->action(function (array $data): void {
                    Freeze::set($data['reason'], 'panel', auth()->user(), request()->ip());
                    $this->redirect(self::getUrl(), navigate: false);
                }),
            Action::make('unfreeze')->label('Lift freeze')->icon('phosphor-lock-open')->color('warning')
                ->visible(fn (): bool => Freeze::current() !== null)
                ->requiresConfirmation()->modalHeading('Lift the freeze?')
                ->modalDescription(fn (): string => Freeze::current()?->source === 'host'
                    ? 'This freeze was set on the control host, so lift it there: php artisan cdnf:platform:unfreeze'
                    : 'Changes are accepted again. Check the audit log first, and that the account that was taken is shut.')
                ->modalSubmitActionLabel('Lift freeze')
                ->action(function (): void {
                    Freeze::lift('panel', auth()->user(), request()->ip());
                    $this->redirect(self::getUrl(), navigate: false);
                }),
            EarlierValuesAction::make('platform_settings', fn (): ?string => null),
        ];
    }

    public function mount(SettingsRegistry $settings): void
    {
        $this->form->fill(collect($settings->definitions())->mapWithKeys(fn (array $_, string $group): array => [$group => $settings->values($group)])->all());
    }

    public function form(Schema $schema): Schema
    {
        $settings = app(SettingsRegistry::class);
        $sections = collect($settings->definitions())->map(function (array $definition, string $group): Section {
            $fields = collect($definition['fields'])->map(fn (array $field, string $key) => $this->field("{$group}.{$key}", $field))->all();

            if ($group === 'crawlers') {
                $fields[] = $this->crawlerLists();
            }

            return Section::make($definition['label'])->description($definition['description'])->schema($fields)->columns(1)->compact()
                ->extraAttributes(['data-settings-section' => 'settings-'.str_replace('_', '-', $group)]);
        })->values()->all();

        return $schema->statePath('data')->components($sections);
    }

    /** What the platform last read from each operator, shown once the feature is on. */
    private function crawlerLists(): TextEntry
    {
        $reasons = [
            'unreachable' => 'the operator could not be reached', 'http_status' => 'the operator refused the request', 'too_large' => 'the file is too large',
            'malformed' => 'the file is not a valid list', 'empty' => 'the list is empty', 'too_many' => 'the list has too many networks',
            'too_broad' => 'a network is too wide', 'unsafe_network' => 'the list holds a private or reserved network', 'size_change' => 'the list changed size suddenly',
        ];

        return TextEntry::make('crawler_lists')->label('Address lists')->inlineLabel()->listWithLineBreaks()
            ->visible(fn (): bool => app(CrawlerRanges::class)->enabled())
            ->state(fn (): array => array_map(function (array $crawler) use ($reasons): string {
                $held = $crawler['read_at'] === null ? 'not read yet' : $crawler['networks'].' networks, read '.Carbon::parse($crawler['read_at'])->diffForHumans();
                $refused = $crawler['failure'] === null ? '' : '. Last try refused: '.($reasons[$crawler['failure']] ?? $crawler['failure']);

                return $crawler['label'].': '.$held.($crawler['read_at'] !== null && ! $crawler['current'] ? ' (stale)' : '').$refused;
            }, app(CrawlerRanges::class)->status()))
            ->extraEntryWrapperAttributes(['data-testid' => 'crawler-lists']);
    }

    /** @return list<array{id: string, label: string, count: int}> */
    public function getCategoriesProperty(): array
    {
        return collect(app(SettingsRegistry::class)->definitions())
            ->map(fn (array $definition, string $group): array => ['id' => 'settings-'.str_replace('_', '-', $group), 'label' => $definition['label'], 'count' => count($definition['fields'])])
            ->values()->all();
    }

    public function save(SettingsRegistry $settings): void
    {
        $state = $this->form->getState();
        // All groups or none: a refused sign-in change must not leave the groups before it saved.
        $operations = DB::transaction(function () use ($settings, $state): array {
            $operations = [];
            foreach (array_keys($settings->definitions()) as $group) {
                try {
                    $result = $settings->update($group, $state[$group] ?? [], auth()->user(), request()->ip());
                } catch (ValidationException $exception) {
                    // Shown beside the field it names.
                    throw ValidationException::withMessages(collect($exception->errors())->mapWithKeys(fn (array $messages, string $field): array => ["data.{$group}.{$field}" => $messages])->all());
                }
                if ($result['operation'] !== null) {
                    $operations[] = $result['operation']->getKey();
                }
            }

            return $operations;
        });
        Notification::make()->success()->title('Platform settings saved')->body($operations === []
            ? 'The validated PostgreSQL settings are active.'
            : 'Runtime reconciliation queued: '.implode(', ', $operations))->send();
        $this->mount($settings);
    }
}
