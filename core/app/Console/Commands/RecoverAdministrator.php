<?php

namespace App\Console\Commands;

use App\Enums\UserType;
use App\Models\AuditLog;
use App\Models\User;
use App\Support\PlatformSettings;
use Illuminate\Console\Command;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Str;
use Illuminate\Validation\Rules\Password;

/**
 * The way back into an account from the control host: a lost second factor, a locked-out administrator, or an account an
 * intruder holds. It always ends every API token of the account. A signed-in browser ends when the password changes or the
 * account is disabled.
 */
class RecoverAdministrator extends Command
{
    protected $signature = 'cdnf:admin:recover {email : The administrator account}
        {--password : Set a new password, asked without echo}
        {--reset-two-factor : Remove the second factor and its recovery codes}
        {--enable : Enable a disabled account}
        {--disable : Disable the account}
        {--allow-password-only : Stop requiring two-factor sign-in for every administrator}';

    protected $description = 'Recover or shut an administrator account from the control host and end its tokens';

    public function handle(PlatformSettings $settings): int
    {
        $user = User::query()->where('email', mb_strtolower(trim((string) $this->argument('email'))))->first();
        if ($user === null || $user->type !== UserType::Admin) {
            $this->error('No administrator has that email address.');

            return self::FAILURE;
        }
        if ($this->option('enable') && $this->option('disable')) {
            $this->error('Choose --enable or --disable, not both.');

            return self::INVALID;
        }
        $password = null;
        if ($this->option('password')) {
            $password = (string) $this->secret('New password');
            $validator = validator(['password' => $password, 'password_confirmation' => (string) $this->secret('Confirm password')], ['password' => ['required', 'confirmed', Password::defaults()]]);
            if ($validator->fails()) {
                foreach ($validator->errors()->all() as $message) {
                    $this->error($message);
                }

                return self::FAILURE;
            }
        }
        $done = [];
        DB::transaction(function () use ($user, $password, &$done): void {
            $locked = User::query()->lockForUpdate()->findOrFail($user->getKey());
            // A new remember token and password hash end browser sessions; tokens are deleted.
            $locked->forceFill(['remember_token' => Str::random(60)]);
            if ($password !== null) {
                $locked->forceFill(['password' => $password]);
                $done[] = 'password set';
            }
            if ($this->option('reset-two-factor')) {
                $locked->forceFill(['app_authentication_secret' => null, 'app_authentication_recovery_codes' => null]);
                $done[] = 'two-factor sign-in removed';
            }
            if ($this->option('enable') || $this->option('disable')) {
                $locked->forceFill(['disabled_at' => $this->option('disable') ? now() : null]);
                $done[] = $this->option('disable') ? 'account disabled' : 'account enabled';
            }
            $locked->save();
            $locked->tokens()->delete();
            DB::table('sessions')->where('user_id', $locked->getKey())->delete();
            AuditLog::record(null, 'user.recovered_on_host', $locked, ['changes' => $done]);
        });
        if ($this->option('allow-password-only')) {
            $settings->update('protection', ['require_two_factor' => false]);
            $done[] = 'two-factor sign-in no longer required';
        }
        $this->info('API tokens of '.$user->email.' were ended'.($done === [] ? '.' : '; '.implode(', ', $done).'.'));
        if ($password === null && ! $this->option('disable')) {
            $this->warn('A browser that is signed in stays signed in. Run again with --password, or --disable, to end it.');
        }

        return self::SUCCESS;
    }
}
