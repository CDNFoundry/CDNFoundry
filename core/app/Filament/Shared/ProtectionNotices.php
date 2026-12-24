<?php

namespace App\Filament\Shared;

use App\Exceptions\ProtectionException;
use App\Filament\Admin\Pages\ConfirmIdentity;
use App\Support\Protection\Freeze;
use Closure;
use Filament\Actions\Action;
use Filament\Facades\Filament;
use Filament\Notifications\Notification;
use Illuminate\Support\Facades\Blade;
use Livewire\Livewire;

use function Livewire\on;

/**
 * What both panels show about account protection: any refused panel action becomes a notification with the way forward,
 * wherever it was raised, and a banner says while changes are frozen.
 */
final class ProtectionNotices
{
    public static function register(): void
    {
        on('exception', function (mixed $component, mixed $exception, Closure $stopPropagation): void {
            if ($exception instanceof ProtectionException) {
                self::send($exception);
                $stopPropagation();
            }
        });
    }

    public static function banner(): string
    {
        $freeze = Freeze::current();

        return $freeze === null ? '' : Blade::render('<x-ui.freeze-banner :since="$since" :reason="$reason" />', [
            'since' => $freeze->frozen_at->diffForHumans(),
            'reason' => auth()->user()?->isAdmin() === true ? $freeze->reason : null,
        ]);
    }

    private static function send(ProtectionException $refusal): void
    {
        $notification = Notification::make()->danger()->title('Change refused')->body($refusal->getMessage())->persistent();
        if ($refusal->errorCode === 'confirmation_required' && Filament::getCurrentOrDefaultPanel()?->getId() === 'admin') {
            $back = parse_url((string) Livewire::originalUrl(), PHP_URL_PATH) ?: '/admin';
            $notification->title('Confirm it is you')->warning()->actions([
                Action::make('confirmIdentity')->label('Confirm')->button()->url(ConfirmIdentity::getUrl(['back' => $back])),
            ]);
        }
        $notification->send();
    }
}
