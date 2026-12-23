<?php

namespace App\Filament\Shared;

use App\Exceptions\SafeguardException;
use App\Support\ChangeImpact;
use App\Support\ServingGuard;
use Closure;
use Filament\Actions\Action;
use Filament\Forms\Components\TextInput;
use Filament\Notifications\Notification;
use Illuminate\Database\Eloquent\Model;

/** The panel side of ServingGuard: the impact in the confirmation, the typed name when it is needed, and the refusal. */
final class Safeguard
{
    /**
     * Show what the change reaches before it happens, and ask for the object's name when nothing else would serve.
     *
     * @param  Closure  $impact  receives the typed $record and returns a ChangeImpact
     * @param  array<int, mixed>  $fields  the action's own form fields
     */
    public static function confirm(Action $action, Closure $impact, array $fields = []): Action
    {
        return $action->requiresConfirmation()
            ->modalDescription(fn (Model $record): string => $impact($record)->describe())
            ->schema(fn (Model $record): array => [...$fields, ...($impact($record)->refused() ? [self::nameField((string) $record->getAttribute('name'))] : [])]);
    }

    public static function nameField(string $name): TextInput
    {
        return TextInput::make('confirm_name')->label("Type {$name} to do it anyway")->required()
            ->in([$name])->validationMessages(['in' => 'Type the name exactly as shown.'])
            ->autocomplete(false)->extraInputAttributes(['data-testid' => 'safeguard-confirm-name']);
    }

    /**
     * Run a guarded change for the signed-in administrator. A change that became the last one while the dialog was open
     * is refused with a notification, and nothing is written.
     *
     * @param  Closure(): ChangeImpact  $impact
     * @param  array<string, mixed>  $data
     */
    public static function apply(Action $action, Closure $impact, Model $subject, string $name, array $data, Closure $change): mixed
    {
        try {
            return ServingGuard::apply($impact, $subject, $name, $data['confirm_name'] ?? null, auth()->user(), request()->ip(), $change);
        } catch (SafeguardException $refusal) {
            Notification::make()->danger()->title('Change refused')->body($refusal->getMessage())->persistent()->send();
            $action->halt();

            return null;
        }
    }
}
