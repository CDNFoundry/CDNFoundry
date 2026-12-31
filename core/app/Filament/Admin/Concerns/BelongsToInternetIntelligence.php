<?php

namespace App\Filament\Admin\Concerns;

use App\Support\Internet\InternetIntelligence;
use Illuminate\Http\Exceptions\ThrottleRequestsException;
use Illuminate\Validation\ValidationException;

/** A screen of Internet Intelligence: for administrators, and only while the feature is on. */
trait BelongsToInternetIntelligence
{
    public static function canAccess(): bool
    {
        return auth()->user()?->isAdmin() === true && InternetIntelligence::enabled();
    }

    /**
     * Runs a question an administrator asked by hand, within the same limit as the API.
     *
     * @param  callable(): mixed  $ask
     * @return string|null why it was refused
     */
    protected static function refusal(callable $ask): ?string
    {
        abort_unless(self::canAccess(), 403);
        try {
            InternetIntelligence::throttle(auth()->user());
            $ask();
        } catch (ValidationException $exception) {
            return (string) collect($exception->errors())->flatten()->first();
        } catch (ThrottleRequestsException $exception) {
            return $exception->getMessage();
        }

        return null;
    }
}
