<?php

namespace App\Support\Protection;

use App\Enums\UserType;
use App\Models\AuditLog;
use App\Models\SystemSetting;
use App\Models\User;
use Illuminate\Support\Facades\Auth;
use Illuminate\Validation\ValidationException;

/** The rules that apply when a platform setting that decides who gets in is changed, from any place. */
final class SignInSettings
{
    /**
     * Called inside the transaction that saves a settings group, before it writes: authorizes the change, refuses one
     * that would leave no administrator able to sign in, and records a weakening.
     *
     * @param  array<string, mixed>  $current
     * @param  array<string, mixed>  $values
     */
    public static function guard(string $group, array $current, array $values, SystemSetting $setting, ?User $actor, ?string $ipAddress): void
    {
        $changed = array_keys(array_filter($values, fn (mixed $value, string $key): bool => ($current[$key] ?? null) !== $value, ARRAY_FILTER_USE_BOTH));
        if ($group === 'rate_limits') {
            $changed = array_intersect($changed, ['login_per_minute']);
        } elseif ($group !== 'protection') {
            return;
        }
        if ($changed === []) {
            return;
        }
        Protection::authorize(ProtectedAction::ChangeSignInSettings);
        if (in_array('require_two_factor', $changed, true) && $values['require_two_factor'] === true) {
            self::refuseLockout(Auth::user());
        }
        $weakened = array_values(array_filter($changed, fn (string $key): bool => match ($key) {
            'require_two_factor', 'confirm_dangerous_actions' => $values[$key] === false,
            'tokens_run_dangerous_actions' => $values[$key] === true,
            'confirmation_minutes', 'login_per_minute' => $values[$key] > $current[$key],
            'backup_protection_days' => $values[$key] < $current[$key],
            'export_audit_entries' => $values[$key] === false,
            default => false,
        }));
        if ($weakened !== []) {
            AuditLog::record($actor, 'protection.weakened', $setting, ['group' => $group, 'fields' => $weakened], $ipAddress);
        }
    }

    /** Two-factor sign-in cannot be required by someone who does not have it, or while no administrator has it. */
    private static function refuseLockout(mixed $actor): void
    {
        $message = match (true) {
            $actor instanceof User => $actor->hasTwoStepSignIn() ? null : 'Set up two-factor sign-in on your own account before requiring it.',
            default => User::query()->where('type', UserType::Admin)->whereNull('disabled_at')->whereNotNull('app_authentication_secret')->exists()
                ? null : 'No enabled administrator has two-factor sign-in, so requiring it would lock everyone out. Set it up on one account first.',
        };
        if ($message !== null) {
            throw ValidationException::withMessages(['require_two_factor' => $message]);
        }
    }
}
