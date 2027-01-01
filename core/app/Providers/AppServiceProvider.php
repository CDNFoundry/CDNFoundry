<?php

namespace App\Providers;

use App\Filament\Shared\ProtectionNotices;
use App\Models\ApiToken;
use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\User;
use App\Support\AccountLimits;
use App\Support\ControlPlaneMetrics;
use App\Support\Impersonation;
use App\Support\PlatformSettings;
use App\Support\Protection\Freeze;
use App\Support\Protection\Protection;
use App\Support\SigningKeySeparation;
use App\Support\TrimmedFailedJobProvider;
use Filament\Forms\Components\TagsInput;
use Filament\Support\Facades\FilamentTimezone;
use Filament\Tables\Columns\IconColumn;
use Filament\Tables\Columns\TextColumn;
use Filament\Tables\Table;
use Illuminate\Auth\Events\Failed;
use Illuminate\Auth\Events\Login;
use Illuminate\Cache\RateLimiting\Limit;
use Illuminate\Console\Events\CommandFinished;
use Illuminate\Console\Events\CommandStarting;
use Illuminate\Database\Connection;
use Illuminate\Database\Events\ConnectionEstablished;
use Illuminate\Http\Request;
use Illuminate\Queue\Events\JobExceptionOccurred;
use Illuminate\Queue\Events\JobProcessed;
use Illuminate\Queue\Events\JobProcessing;
use Illuminate\Queue\Failed\DatabaseUuidFailedJobProvider;
use Illuminate\Support\Facades\Auth;
use Illuminate\Support\Facades\Context;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Event;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Facades\RateLimiter;
use Illuminate\Support\ServiceProvider;
use Illuminate\Validation\Rules\Password;
use Laravel\Octane\OctaneServiceProvider;
use Laravel\Sanctum\Sanctum;
use WeakMap;

class AppServiceProvider extends ServiceProvider
{
    /**
     * Register any application services.
     */
    public function register(): void
    {
        $this->app->scoped(PlatformSettings::class, fn (): PlatformSettings => new PlatformSettings);
        $this->app->scoped(Freeze::class);
        // The optional Octane mode: the package is not auto-discovered, so PHP-FPM, Horizon and the scheduler never load it.
        if (config('octane.application_server') === 'octane') {
            $this->app->register(OctaneServiceProvider::class);
        }
        // Failed jobs in the database keep a bounded part of their exception.
        $this->app->extend('queue.failer', function (object $failer, $app): object {
            $config = $app['config']['queue.failed'];

            return $failer instanceof DatabaseUuidFailedJobProvider
                ? new TrimmedFailedJobProvider($app['db'], $config['database'], $config['table'])
                : $failer;
        });
        // Keep console commands run as root from creating compiled views that
        // the unprivileged PHP-FPM process cannot later refresh.
        $effectiveUserId = function_exists('posix_geteuid') ? posix_geteuid() : getmyuid();
        $compiledViewPath = storage_path('framework/views/'.$effectiveUserId);
        if (! is_dir($compiledViewPath)
            && ! mkdir($compiledViewPath, 0775, true)
            && ! is_dir($compiledViewPath)) {
            throw new \RuntimeException("Unable to create compiled view directory: {$compiledViewPath}");
        }
        $this->app['config']->set(
            'view.compiled',
            $compiledViewPath,
        );
    }

    /**
     * Bootstrap any application services.
     */
    public function boot(): void
    {
        // Laravel loads the schema dump and writes it through the psql client, and hands that client the TLS mode but not the root
        // certificate. A control database reached over verified TLS needs it there, or the first migration of a fresh database fails.
        if (is_string($root = config('database.connections.pgsql.sslrootcert')) && $root !== '') {
            // Symfony Process builds the child environment from $_SERVER and $_ENV, so putenv() alone does not reach it.
            putenv('PGSSLROOTCERT='.$root);
            $_ENV['PGSSLROOTCERT'] = $_SERVER['PGSSLROOTCERT'] = $root;
        }
        Sanctum::usePersonalAccessTokenModel(ApiToken::class);
        // A token limited to networks is not a credential from anywhere else.
        Sanctum::authenticateAccessTokensUsing(fn (ApiToken $token, bool $valid): bool => $valid && $token->allowsAddress(request()->ip()));
        // An empty cell in a clickable row would be a link with no name, so every empty value shows a dash.
        // A switched-off flag is not a failure: it shows a grey dash, never a red cross.
        IconColumn::configureUsing(fn (IconColumn $column) => $column->falseIcon('phosphor-minus')->falseColor('gray'));
        TextColumn::configureUsing(fn (TextColumn $column) => $column->placeholder('—'));
        // No list scrolls sideways: on a phone each row becomes a block with its labels, on a wider screen the cells wrap.
        Table::configureUsing(fn (Table $table) => $table->stackedOnMobile());
        // List fields say how to add a value instead of Filament's "New tag".
        TagsInput::configureUsing(fn (TagsInput $input) => $input->placeholder('Type a value and press Enter'));
        ProtectionNotices::register();
        FilamentTimezone::set(fn (): string => app(PlatformSettings::class)->displayTimezone());

        // Sign-ins are counted by result and by which surface asked, so a failed-login burst is visible.
        Event::listen(Login::class, function (Login $event): void {
            ControlPlaneMetrics::recordLogin(true, ($event->user->type ?? null) === 'admin' ? 'admin' : 'domain');
            // Panel sign-ins are audited like API sign-ins, so a new network is visible to the SOC.
            if ($event->user instanceof User) {
                AuditLog::record($event->user, 'auth.login', $event->user, ['surface' => 'panel', 'second_step' => $event->user->hasTwoStepSignIn()], request()->ip());
                // A password entered now is a confirmation. A remembered or borrowed sign-in is not.
                if ($event->guard === 'web' && request()->hasSession() && ! Impersonation::active() && ! Auth::guard('web')->viaRemember()) {
                    Protection::markConfirmed($event->user);
                }
            }
        });
        Event::listen(Failed::class, fn (Failed $event) => ControlPlaneMetrics::recordLogin(false, ($event->user->type ?? null) === 'admin' ? 'admin' : 'domain'));

        Queue::before(function (JobProcessing $event): void {
            Context::add('job_id', $event->job->uuid() ?? $event->job->getJobId());
            // A job on a real queue was accepted before; a freeze does not stop it. One run inside the request is not.
            if (! in_array(config("queue.connections.{$event->connectionName}.driver"), ['sync', 'deferred', null], true)) {
                app(Freeze::class)->jobStarting();
            }
        });
        $this->guardFrozenWrites();
        Event::listen(CommandStarting::class, fn (CommandStarting $event) => app(Freeze::class)->commandStarting($event->command));
        Event::listen(CommandStarting::class, fn (CommandStarting $event) => SigningKeySeparation::commandStarting($event->command));
        Event::listen(CommandFinished::class, fn () => app(Freeze::class)->commandFinished());
        $clearJobContext = static fn (JobProcessed|JobExceptionOccurred $event) => Context::forget('job_id');
        Queue::after($clearJobContext);
        Queue::exceptionOccurred($clearJobContext);

        Password::defaults(fn (): Password => Password::min(12)->letters()->mixedCase()->numbers());
        // Spraying one password over many accounts is bounded per address; guessing one account's password
        // from many addresses is bounded per account.
        RateLimiter::for('login', function (Request $request): array {
            $perMinute = max(1, app(PlatformSettings::class)->integer('rate_limits', 'login_per_minute'));

            return [
                Limit::perMinute($perMinute)->by('account|'.strtolower((string) $request->string('email'))),
                Limit::perMinute($perMinute * 10)->by('address|'.$request->ip()),
            ];
        });
        RateLimiter::for('account', function (Request $request): Limit {
            $identity = (string) ($request->user()?->getAuthIdentifier() ?? $request->ip());

            $limit = $request->isMethod('GET')
                ? app(PlatformSettings::class)->integer('rate_limits', 'account_reads_per_minute')
                : app(PlatformSettings::class)->integer('rate_limits', 'account_mutations_per_minute');

            return Limit::perMinute(max(1, $limit))->by($identity);
        });
        // Writes to one domain, across every user and token, so one domain cannot flood the edge and DNS lanes.
        RateLimiter::for('domain-changes', function (Request $request): Limit {
            $domain = $request->route('domain');
            $id = $domain instanceof Domain ? $domain->getKey() : (is_scalar($domain) ? (string) $domain : null);
            if ($id === null || $request->isMethodSafe() || $request->user()?->isAdmin() === true) {
                return Limit::none();
            }

            return Limit::perMinute(max(1, AccountLimits::get('domain_changes_per_minute')))->by('domain|'.$id);
        });
        RateLimiter::for('bulk', fn (Request $request): Limit => Limit::perMinute(app(PlatformSettings::class)->integer('rate_limits', 'bulk_per_minute'))->by((string) ($request->user()?->getAuthIdentifier() ?? $request->ip())));
        RateLimiter::for('origin-test', fn (Request $request): Limit => Limit::perMinute(app(PlatformSettings::class)->integer('rate_limits', 'origin_tests_per_minute'))->by((string) ($request->user()?->getAuthIdentifier() ?? $request->ip())));
        RateLimiter::for('edge-register', fn (Request $request): Limit => Limit::perHour(app(PlatformSettings::class)->integer('rate_limits', 'edge_registrations_per_hour'))->by($request->ip()));
        RateLimiter::for('change-log-delivery', fn (Request $request): Limit => Limit::perMinute((int) config('change_log.delivery.requests_per_minute'))->by((string) ($request->header('X-Edge-Certificate-Serial') ?: $request->ip())));
        RateLimiter::for('purge-log', fn (Request $request): Limit => Limit::perMinute((int) config('change_log.purge_log.requests_per_minute'))->by((string) ($request->header('X-Edge-Certificate-Serial') ?: $request->ip())));
        RateLimiter::for('edge-agent', fn (Request $request): Limit => Limit::perMinute(app(PlatformSettings::class)->integer('rate_limits', 'edge_agent_per_minute'))->by((string) ($request->header('X-Edge-Certificate-Serial') ?: $request->ip())));
    }

    /**
     * The freeze is judged where every change ends up, so no endpoint, action or command can leave it out. It is attached
     * to each connection of the control database as it is made, because the Octane mode drops connections between requests.
     */
    private function guardFrozenWrites(): void
    {
        $guarded = new WeakMap;
        $guard = function (Connection $connection) use ($guarded): void {
            if ($connection->getName() !== config('database.default') || isset($guarded[$connection])) {
                return;
            }
            $guarded[$connection] = true;
            $connection->beforeExecuting(fn (string $query, array $bindings, Connection $connection) => app(Freeze::class)->inspect($query, $connection));
        };
        Event::listen(ConnectionEstablished::class, fn (ConnectionEstablished $event) => $guard($event->connection));
        $guard(DB::connection());
    }
}
