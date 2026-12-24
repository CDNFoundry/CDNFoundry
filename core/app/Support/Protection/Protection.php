<?php

namespace App\Support\Protection;

use App\Exceptions\ProtectionException;
use App\Models\ApiToken;
use App\Models\AuditLog;
use App\Models\User;
use App\Support\PlatformSettings;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Support\Facades\Auth;
use Illuminate\Support\Facades\Hash;
use Illuminate\Support\Facades\RateLimiter;

/**
 * The one rule the panel, the API and the models ask before a dangerous action. It applies to the signed-in person or
 * token only: a command on the control host and a queued job have no signed-in user and are not asked. Settings and the
 * confirmation are read from PostgreSQL and the session, and any failure to read them refuses the action.
 */
final class Protection
{
    /** Wrong passwords or codes one account may enter per minute when confirming. */
    private const ATTEMPTS_PER_MINUTE = 5;

    public static function setting(string $key): mixed
    {
        return app(PlatformSettings::class)->valueOrDefault('protection', $key);
    }

    public static function requiresTwoFactor(): bool
    {
        return self::setting('require_two_factor') === true;
    }

    /** Whether this administrator has to set up two-factor sign-in before doing anything else. */
    public static function mustSetUpTwoFactor(?User $user): bool
    {
        return $user !== null && $user->isAdmin() && ! $user->hasTwoStepSignIn() && self::requiresTwoFactor();
    }

    /** Refuse the dangerous action unless the signed-in person or token may run it now. */
    public static function authorize(ProtectedAction $action): void
    {
        $user = Auth::user();
        if (! $user instanceof User) {
            return;
        }
        $token = $user->currentAccessToken();
        if ($token instanceof ApiToken && self::setting('tokens_run_dangerous_actions') !== true) {
            throw new ProtectionException('token_action_closed', 'API tokens may not run dangerous actions on this platform, so '.$action->label().' is done in the panel.');
        }
        if (! $token instanceof ApiToken && self::mustSetUpTwoFactor($user)) {
            throw new ProtectionException('two_factor_setup_required', 'Set up two-factor sign-in in your profile first.');
        }
        if (($action->alwaysAsks() || self::setting('confirm_dangerous_actions') === true) && ! self::confirmed($user)) {
            throw new ProtectionException('confirmation_required', 'Confirm it is you before '.$action->label().'.', 403, ['action' => $action->value]);
        }
    }

    /**
     * A typed override of a safeguard: authorize it and write the audit entry that names it.
     *
     * @param  array<string, mixed>  $metadata
     */
    public static function override(?User $actor, Model $subject, array $metadata, ?string $ipAddress): void
    {
        self::authorize(ProtectedAction::Override);
        AuditLog::record($actor, 'platform.safeguard_overridden', $subject, $metadata, $ipAddress);
    }

    public static function confirmationMinutes(): int
    {
        return (int) self::setting('confirmation_minutes');
    }

    /** Whether this account entered its password or code recently enough, in this session or with this token. */
    public static function confirmed(User $user): bool
    {
        $token = $user->currentAccessToken();
        $at = $token instanceof ApiToken
            ? $token->confirmed_at?->getTimestamp()
            : session()->get(self::sessionKey($user));

        return is_int($at) && $at >= now()->getTimestamp() - self::confirmationMinutes() * 60;
    }

    public static function markConfirmed(User $user): void
    {
        $token = $user->currentAccessToken();
        if ($token instanceof ApiToken) {
            $token->forceFill(['confirmed_at' => now()])->save();

            return;
        }
        session()->put(self::sessionKey($user), now()->getTimestamp());
    }

    /** Check the password or a two-factor code and remember that it was entered. Returns false when it is wrong. */
    public static function confirm(User $user, string $secret, ?string $ipAddress): bool
    {
        $key = 'confirm-identity:'.$user->getKey();
        // Counted before it is checked, so requests sent at the same moment cannot pass the limit together.
        if (RateLimiter::hit($key) > self::ATTEMPTS_PER_MINUTE) {
            throw new ProtectionException('too_many_requests', 'Too many attempts. Wait a minute and try again.', 429);
        }
        $passes = $secret !== '' && (Hash::check($secret, $user->password)
            || ($user->hasTwoStepSignIn() && $user->passesTwoStepChallenge($secret)));
        if (! $passes) {
            AuditLog::record($user, 'auth.confirmation_failed', $user, [], $ipAddress);

            return false;
        }
        RateLimiter::clear($key);
        self::markConfirmed($user);
        AuditLog::record($user, 'auth.confirmed', $user, [], $ipAddress);

        return true;
    }

    private static function sessionKey(User $user): string
    {
        return 'protection.confirmed.'.$user->getKey();
    }
}
