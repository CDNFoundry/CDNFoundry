<?php

namespace App\Filament\Admin\Pages;

use App\Filament\Admin\Pages\Concerns\BuildsSettingFields;
use App\Filament\Shared\EarlierValuesAction;
use App\Support\PlatformSettings as SettingsRegistry;
use App\Support\Protection\Freeze;
use Filament\Actions\Action;
use Filament\Forms\Components\Textarea;
use Filament\Notifications\Notification;
use Filament\Pages\Page;
use Filament\Schemas\Components\Section;
use Filament\Schemas\Schema;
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

            return Section::make($definition['label'])->description($definition['description'])->schema($fields)->columns(1)->compact()
                ->extraAttributes(['data-settings-section' => 'settings-'.str_replace('_', '-', $group)]);
        })->values()->all();

        return $schema->statePath('data')->components($sections);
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
