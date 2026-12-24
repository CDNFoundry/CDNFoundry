<?php

namespace App\Filament\Shared;

use App\Exceptions\SafeguardException;
use App\Models\EarlierValue;
use App\Support\EarlierValues;
use App\Support\PlatformSettings;
use Closure;
use Filament\Actions\Action;
use Filament\Forms\Components\Select;
use Filament\Forms\Components\TextInput;
use Filament\Infolists\Components\TextEntry;
use Filament\Notifications\Notification;
use Filament\Schemas\Components\Utilities\Get;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Validation\ValidationException;
use Symfony\Component\HttpKernel\Exception\HttpException;

/** The "Earlier values" header action: choose a kept version, see what would change, and return to it. */
final class EarlierValuesAction
{
    /** @param  Closure(): ?string  $id  the object's id, or null for every object of the subject */
    public static function make(string $subject, Closure $id): Action
    {
        $query = fn (): Builder => EarlierValue::query()->where('subject', $subject)
            ->when($id() !== null, fn (Builder $query) => $query->where('subject_id', (string) $id()));

        return Action::make('earlierValues')->label('Earlier values')->icon('phosphor-clock-counter-clockwise')->color('gray')
            ->visible(fn (): bool => $query()->exists())
            ->modalHeading('Return to earlier values')
            ->modalDescription('Returning is a normal change: it is checked again, recorded and delivered like any other.')
            ->modalSubmitActionLabel('Return to these values')
            ->schema([
                Select::make('earlier')->label('Values as they were before the change of')->required()->live()->native(false)
                    ->helperText('Each entry is what a change replaced, with the time and who made the change.')
                    ->options(fn (): array => $query()->with('actor')->latest('id')->limit(config('platform.earlier_values.per_object') * 5)->get()
                        ->mapWithKeys(fn (EarlierValue $earlier): array => [$earlier->getKey() => self::label($earlier)])->all()),
                TextEntry::make('differences')->label('Returning would change')->listWithLineBreaks()
                    ->state(fn (Get $get): array => self::differences($query(), $get('earlier'))),
                TextInput::make('confirm_name')->label('Name')->placeholder('shared-default')->helperText('Leave empty. If the return is refused, the message says which name to type here.')->maxLength(253),
            ])
            ->action(function (array $data, Action $action) use ($query): void {
                try {
                    EarlierValues::restore($query()->findOrFail($data['earlier']), auth()->user(), request()->ip(), $data['confirm_name'] ?? null);
                } catch (SafeguardException|ValidationException|HttpException $refusal) {
                    Notification::make()->danger()->title('Change refused')->body($refusal->getMessage())->persistent()->send();
                    $action->halt();

                    return;
                }
                Notification::make()->success()->title('Earlier values restored')->send();
                $action->getLivewire()->js('window.location.reload()');
            });
    }

    /** @return list<string> */
    private static function differences(Builder $query, mixed $chosen): array
    {
        $earlier = blank($chosen) ? null : $query->find($chosen);
        if (! $earlier instanceof EarlierValue) {
            return ['Choose a version.'];
        }

        return EarlierValues::differences($earlier) ?: ['Nothing: the values are the same as now.'];
    }

    private static function label(EarlierValue $earlier): string
    {
        $settings = app(PlatformSettings::class);
        $group = $earlier->subject === 'platform_settings' ? ($settings->definitions()[$earlier->subject_id]['label'] ?? $earlier->subject_id).', ' : '';

        return $group.$settings->formatTimestamp($earlier->created_at).' by '.($earlier->actor->name ?? 'the system');
    }
}
