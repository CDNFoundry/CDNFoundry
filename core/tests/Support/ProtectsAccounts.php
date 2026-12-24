<?php

namespace Tests\Support;

use App\Models\SystemSetting;
use App\Models\User;
use App\Support\PlatformSettings;
use PragmaRX\Google2FA\Google2FA;

/** Turns account protection settings on the way the migration stores them, and signs requests in one credential at a time. */
trait ProtectsAccounts
{
    /** @param  array<string, mixed>  $values */
    private function protect(array $values): void
    {
        $row = SystemSetting::query()->findOrFail('protection');
        $row->update(['values' => [...$row->values, ...$values]]);
        app()->forgetInstance(PlatformSettings::class);
    }

    private function withSecondFactor(User $user): User
    {
        $user->forceFill(['app_authentication_secret' => (new Google2FA)->generateSecretKey()])->save();

        return $user;
    }

    private function code(User $user): string
    {
        return (new Google2FA)->getCurrentOtp((string) $user->app_authentication_secret);
    }

    private function token(User $user, array $networks = []): string
    {
        $this->app['auth']->forgetGuards();

        return $user->createTokenWithinLimit('t'.random_int(1, 1_000_000), networks: $networks)->plainTextToken;
    }

    /** Each call authenticates afresh: the test kernel would otherwise keep the first request's guard user. */
    private function as(string $token): static
    {
        $this->app['auth']->forgetGuards();

        return $this->withToken($token);
    }
}
