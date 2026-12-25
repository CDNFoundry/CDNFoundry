<?php

namespace Tests\Feature;

use App\Exceptions\ProtectionException;
use App\Filament\Admin\Pages\PlatformSettings as PlatformSettingsPage;
use App\Filament\Admin\Resources\Users\Pages\CreateUser;
use App\Filament\Shared\Pages\ApiTokens;
use App\Filament\Shared\Pages\EditProfile;
use App\Http\Middleware\RefuseWhileFrozen;
use App\Jobs\ReconcileDnsZone;
use App\Jobs\SealAuditChain;
use App\Models\Domain;
use App\Models\PlatformFreeze;
use App\Models\TlsOrder;
use App\Models\User;
use App\Support\Protection\Freeze;
use Filament\Facades\Filament;
use Illuminate\Console\Scheduling\Schedule;
use Illuminate\Database\Connection;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Foundation\Testing\WithConsoleEvents;
use Illuminate\Http\Request;
use Illuminate\Queue\Events\JobProcessing;
use Illuminate\Routing\Route as RoutingRoute;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Hash;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Facades\Route;
use Illuminate\Support\Facades\Schema;
use Livewire\Livewire;
use ReflectionProperty;
use Tests\Support\ProtectsAccounts;
use Tests\TestCase;

/** The freeze against every kind of change, and what has to go on while it is on. */
class FreezeTest extends TestCase
{
    use ProtectsAccounts, RefreshDatabase, WithConsoleEvents;

    /** Operator commands that change desired state. A new command belongs here or in Freeze::COMMANDS_THAT_RUN. */
    private const REFUSED_COMMANDS = [
        'cdnf:admin:create', 'cdnf:change-log:prune', 'cdnf:development:demo', 'cdnf:development:review', 'cdnf:dns:deprovision-due',
        'cdnf:dns:identity:seed', 'cdnf:dns:register-primary', 'cdnf:domains:expire-claims',
        'cdnf:domains:finalize-deprovisioning', 'cdnf:edge:prune-revisions', 'cdnf:edges:enroll', 'cdnf:edges:lifecycle',
        'cdnf:history:prune', 'cdnf:operations:prune', 'cdnf:platform:settings:set', 'cdnf:security-events:prune', 'cdnf:audit:prune',
    ];

    private User $admin;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->admin = User::factory()->admin()->create();
        Filament::setCurrentPanel(Filament::getPanel('admin'));
    }

    public function test_every_changing_api_route_is_refused_unless_it_is_listed_as_open(): void
    {
        Freeze::set('examining an incident', 'api', $this->admin);
        $open = [];
        $refused = 0;
        foreach (Route::getRoutes() as $route) {
            /** @var RoutingRoute $route */
            if (! str_starts_with($route->uri(), 'api/') || ! in_array('auth:sanctum', $route->gatherMiddleware(), true)) {
                continue;
            }
            foreach (array_diff($route->methods(), ['GET', 'HEAD', 'OPTIONS']) as $method) {
                $this->assertContains('freeze', $route->gatherMiddleware(), "{$method} {$route->uri()} does not pass the freeze.");
                $request = Request::create('/'.$route->uri(), $method);
                $request->setRouteResolver(fn (): RoutingRoute => $route);
                try {
                    (new RefuseWhileFrozen)->handle($request, fn () => response()->noContent());
                    $open[] = "{$method} {$route->uri()}";
                } catch (ProtectionException $exception) {
                    $this->assertSame('platform_frozen', $exception->errorCode);
                    $refused++;
                }
            }
        }

        sort($open);
        $listed = Freeze::ROUTES_THAT_RUN;
        sort($listed);
        $this->assertSame($listed, $open, 'Every open route exists, and no other changing route is open.');
        $this->assertGreaterThan(150, $refused);
    }

    public function test_every_way_to_change_desired_state_is_refused_by_token_and_by_session(): void
    {
        $domain = Domain::query()->create(['name' => 'frozen.example.com', 'display_name' => 'Frozen', 'nameservers_verified_at' => now()]);
        $token = $this->token($this->admin);
        $this->as($token)->postJson('/api/admin/protection/freeze', ['reason' => 'examining'])->assertCreated()->assertJsonPath('data.frozen', true);
        $before = $this->desiredState();

        foreach ([
            ['post', '/api/domains', ['name' => 'new.example.com', 'display_name' => 'New']],
            ['patch', "/api/domains/{$domain->id}", ['display_name' => 'Changed']],
            ['delete', "/api/domains/{$domain->id}", []],
            ['post', "/api/domains/{$domain->id}/dns/records", ['name' => '@', 'type' => 'TXT', 'content' => 'x', 'ttl' => 300]],
            ['post', "/api/domains/{$domain->id}/cache/purge", ['everything' => true]],
            ['post', '/api/admin/users', ['name' => 'Intruder', 'email' => 'intruder@example.com', 'password' => 'Intruder-Password-42', 'type' => 'admin']],
            ['patch', '/api/admin/system/settings/display', ['values' => ['timezone' => 'Asia/Singapore']]],
            ['post', '/api/admin/edges', ['name' => 'pop-9', 'country_code' => 'SG', 'continent_code' => 'AS']],
            ['post', '/api/admin/reconcile/dns', []],
        ] as [$method, $uri, $body]) {
            $this->app['auth']->forgetGuards();
            $this->as($token)->json($method, $uri, $body)->assertStatus(423)->assertJsonPath('code', 'platform_frozen');
            $this->app['auth']->forgetGuards();
            $this->actingAs($this->admin)->json($method, $uri, $body)->assertStatus(423);
        }
        $this->assertSame($before, $this->desiredState());
    }

    public function test_the_panel_cannot_change_anything_and_every_table_is_guarded_by_default(): void
    {
        $this->actingAs($this->admin);
        Freeze::set('examining', 'panel', $this->admin);
        $users = User::query()->count();

        Livewire::test(CreateUser::class)->fillForm(['name' => 'Intruder', 'email' => 'intruder@example.com', 'type' => 'admin', 'password' => 'Intruder-Password-42'])
            ->call('create')->assertNotified('Change refused');
        $this->assertSame($users, User::query()->count());
        Livewire::test(PlatformSettingsPage::class)->set('data.display.timezone', 'Asia/Singapore')->call('save')->assertNotified('Change refused');
        // A new token would outlast the examination; revoking one stays possible.
        Livewire::test(ApiTokens::class)->set('name', 'evidence')->call('createToken')->assertNotified('Change refused');
        $this->assertSame(0, $this->admin->tokens()->count());

        $freeze = app(Freeze::class);
        foreach (Schema::getTableListing(schemaQualified: false) as $table) {
            foreach (["insert into \"{$table}\" (\"id\") values (?)", "update \"{$table}\" set \"name\" = ? where \"id\" = ?", "delete from \"{$table}\""] as $statement) {
                try {
                    $freeze->inspect($statement, DB::connection());
                    $this->assertContains($table, Freeze::UNGUARDED_TABLES, $statement);
                } catch (ProtectionException) {
                    $this->assertNotContains($table, Freeze::UNGUARDED_TABLES, $statement);
                }
            }
        }
        $freeze->inspect('select * from "domains"', DB::connection());
        $freeze->inspect('update "users" set "remember_token" = ?, "updated_at" = ? where "id" = ?', DB::connection());
        foreach (['update "users" set "type" = ?, "updated_at" = ? where "id" = ?', 'update "users" set "remember_token" = ?, "password" = ? where "id" = ?',
            'with "x" as (select 1) delete from "domains"'] as $statement) {
            $this->assertThrows(fn () => $freeze->inspect($statement, DB::connection()), ProtectionException::class);
        }
    }

    public function test_the_guard_is_attached_to_a_connection_made_after_boot(): void
    {
        // The Octane mode drops the connections between requests; the next one must be guarded as well.
        config(['database.connections.probe' => ['driver' => 'sqlite', 'database' => ':memory:'], 'database.default' => 'probe']);
        $callbacks = (new ReflectionProperty(Connection::class, 'beforeExecutingCallbacks'))->getValue(DB::connection('probe'));
        config(['database.default' => 'sqlite']);
        DB::purge('probe');

        $this->assertCount(1, $callbacks);
    }

    public function test_a_password_change_in_the_profile_passes_and_nothing_else_slips_through_with_it(): void
    {
        $this->actingAs($this->admin);
        Freeze::set('examining', 'panel', $this->admin);
        $email = $this->admin->email;

        Livewire::test(EditProfile::class)->fillForm(['email' => 'intruder@example.com', 'password' => 'Another-Password-42',
            'passwordConfirmation' => 'Another-Password-42', 'currentPassword' => 'password'])->call('save')->assertNotified('Change refused');
        $this->assertSame($email, $this->admin->fresh()->email);

        // A real request reads the account again; the refused save left the new hash on this test's copy.
        $this->actingAs($this->admin->fresh());
        Livewire::test(EditProfile::class)->fillForm(['password' => 'Another-Password-42', 'passwordConfirmation' => 'Another-Password-42',
            'currentPassword' => 'password'])->call('save')->assertHasNoFormErrors();
        $this->assertTrue(Hash::check('Another-Password-42', $this->admin->fresh()->password));
    }

    public function test_a_freeze_from_the_panel_becomes_a_host_freeze_when_set_on_the_host(): void
    {
        Freeze::set('examining', 'panel', $this->admin);
        $this->artisan('cdnf:platform:freeze')->assertSuccessful();

        $this->assertSame('host', Freeze::current()?->source);
        $this->assertSame(1, PlatformFreeze::query()->count());
    }

    public function test_every_panel_screen_still_opens_while_frozen(): void
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'screens.example.com', 'display_name' => 'Screens', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user);
        Freeze::set('examining', 'panel', $this->admin);
        Http::fake(fn () => Http::response('', 500));
        Livewire::withoutLazyLoading();

        $visited = 0;
        foreach (['admin' => $this->admin, 'app' => $user] as $panel => $account) {
            foreach (Route::getRoutes() as $route) {
                $name = (string) $route->getName();
                if (! str_starts_with($name, "filament.{$panel}.") || str_contains($name, '.auth.') || ! in_array('GET', $route->methods(), true)) {
                    continue;
                }
                $parameters = [];
                foreach ($route->parameterNames() as $parameter) {
                    $record = $this->record($route->getActionName(), $domain);
                    if ($parameter !== 'record' || $record === null) {
                        continue 2;
                    }
                    $parameters[$parameter] = $record->getRouteKey();
                }
                $this->app['auth']->forgetGuards();
                $response = $this->actingAs($account)->get(route($name, $parameters));
                $this->assertContains($response->getStatusCode(), [200, 302, 403, 404], "{$name} answered {$response->getStatusCode()} while frozen.");
                if ($response->getStatusCode() === 200) {
                    $response->assertSee('Changes are frozen');
                }
                $visited++;
            }
        }
        $this->assertGreaterThan(20, $visited);
    }

    public function test_every_command_is_classified_and_operator_changes_are_refused(): void
    {
        $commands = array_values(array_filter(array_keys(Artisan::all()), fn (string $name): bool => str_starts_with($name, 'cdnf:')));
        $this->assertSame([], array_diff($commands, Freeze::COMMANDS_THAT_RUN, self::REFUSED_COMMANDS), 'Decide whether a new command runs while frozen.');
        $this->assertSame([], array_intersect(Freeze::COMMANDS_THAT_RUN, self::REFUSED_COMMANDS));
        foreach (Freeze::SCHEDULE_PAUSED as $paused) {
            $this->assertTrue($paused === 'cdnf:backups:maintain prune' || in_array($paused, self::REFUSED_COMMANDS, true), $paused);
        }

        $this->artisan('cdnf:platform:freeze', ['--reason' => 'panel not trusted'])->assertSuccessful();
        $this->assertThrows(fn () => Artisan::call('cdnf:platform:settings:set', ['group' => 'display', 'values' => '{"timezone":"Asia/Singapore"}']), ProtectionException::class);
        $this->assertDatabaseMissing('audit_logs', ['action' => 'system_settings.updated']);
        $this->artisan('cdnf:platform:unfreeze')->assertSuccessful();
        $this->assertSame(0, Artisan::call('cdnf:platform:settings:set', ['group' => 'display', 'values' => '{"timezone":"Asia/Singapore"}']));
    }

    public function test_renewal_queued_work_sign_in_and_containment_continue(): void
    {
        $domain = Domain::query()->create(['name' => 'renewal.example.test', 'display_name' => 'Renewal', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $order = TlsOrder::query()->create(['domain_id' => $domain->id, 'status' => 'validating', 'names' => ['renewal.example.test'], 'names_hash' => hash('sha256', 'r'), 'dns_revision' => 1]);
        $order->challenges()->create(['hostname' => 'renewal.example.test', 'record_name' => '_acme-challenge.renewal.example.test', 'record_value' => 'v', 'status' => 'valid', 'expires_at' => now()->subMinute()]);
        $intruder = User::factory()->admin()->create();
        Freeze::set('examining', 'panel', $this->admin);

        // The scheduler's certificate maintenance changes the zone and queues its publication as usual.
        $this->assertSame(0, Artisan::call('cdnf:tls:dispatch-maintenance'));
        $this->assertSame(2, $domain->refresh()->revision);
        Queue::assertPushed(ReconcileDnsZone::class);
        (new SealAuditChain)->handle();

        // A job accepted before writes as usual, even where the worker has a signed-in user.
        $this->actingAs($this->admin);
        $job = new class
        {
            public function uuid(): string
            {
                return 'job';
            }

            /** @return array<string, mixed> */
            public function payload(): array
            {
                return [];
            }
        };
        event(new JobProcessing('redis', $job));
        $domain->update(['display_name' => 'Renamed by a job']);
        app()->forgetScopedInstances();
        $this->assertThrows(fn () => $domain->update(['display_name' => 'Renamed by hand']), ProtectionException::class);

        $this->app['auth']->forgetGuards();
        $token = $this->postJson('/api/auth/login', ['email' => $this->admin->email, 'password' => 'password'])->assertOk()->json('data.token');
        $this->as($token)->postJson("/api/admin/users/{$intruder->id}/disable")->assertOk();
        $this->assertTrue($intruder->fresh()->isDisabled());
        $this->as($token)->postJson("/api/admin/users/{$intruder->id}/enable")->assertStatus(423);
        $this->as($token)->putJson('/api/me/password', ['current_password' => 'password', 'password' => 'Another-Password-42', 'password_confirmation' => 'Another-Password-42'])->assertOk();
        $this->as($token)->postJson('/api/auth/logout')->assertOk();
    }

    public function test_the_scheduler_pauses_only_what_destroys(): void
    {
        $due = fn (string $command) => collect(app(Schedule::class)->events())
            ->first(fn ($event): bool => str_contains($event->command.' '.$event->description, $command));
        $this->artisan('schedule:list')->assertSuccessful();
        foreach (Freeze::SCHEDULE_PAUSED as $command) {
            if (str_starts_with($command, 'cdnf:backups')) {
                continue;
            }
            $this->assertTrue($due($command)->filtersPass(app()), $command);
        }
        Freeze::set('examining', 'host');
        foreach (Freeze::SCHEDULE_PAUSED as $command) {
            if (! str_starts_with($command, 'cdnf:backups')) {
                $this->assertFalse($due($command)->filtersPass(app()), $command);
            }
        }
        foreach (['cdnf:tls:dispatch-maintenance', 'cdnf:health:publish', 'cdnf:edge:promote-placements'] as $command) {
            $this->assertTrue($due($command)->filtersPass(app()), $command);
        }
    }

    public function test_lifting_needs_a_confirmation_and_a_freeze_from_the_host_is_lifted_there(): void
    {
        $token = $this->token($this->admin);
        $this->as($token)->postJson('/api/admin/protection/freeze', ['reason' => 'x'])->assertCreated();
        $this->as($token)->deleteJson('/api/admin/protection/freeze')->assertForbidden()->assertJsonPath('code', 'confirmation_required');
        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'password'])->assertOk();
        $this->as($token)->deleteJson('/api/admin/protection/freeze')->assertOk()->assertJsonPath('data.frozen', false);

        $this->app['auth']->forgetGuards();
        $this->artisan('cdnf:platform:freeze', ['--reason' => 'panel not trusted'])->assertSuccessful();
        $this->as($token)->deleteJson('/api/admin/protection/freeze')->assertConflict()->assertJsonPath('code', 'freeze_set_on_host');
        $this->app['auth']->forgetGuards();
        $this->actingAs($this->admin);
        Livewire::test(PlatformSettingsPage::class)->callAction('unfreeze')->assertNotified();
        $this->assertNotNull(Freeze::current());
        $this->app['auth']->forgetGuards();
        $this->artisan('cdnf:platform:unfreeze')->assertSuccessful();
        $this->assertNull(Freeze::current());
        $this->assertSame(2, PlatformFreeze::query()->count());
    }

    public function test_the_panel_freezes_with_a_reason(): void
    {
        $this->actingAs($this->admin);
        Livewire::test(PlatformSettingsPage::class)->callAction('freeze', ['reason' => 'token leaked'])->assertHasNoActionErrors();
        $this->assertSame('token leaked', Freeze::current()?->reason);
    }

    /** @return array<string, mixed> */
    private function desiredState(): array
    {
        return collect(['domains', 'dns_records', 'users', 'system_settings', 'edges', 'edge_pools', 'operations', 'cache_purges'])
            ->mapWithKeys(fn (string $table): array => [$table => DB::table($table)->get()->toJson()])->all();
    }

    private function record(string $action, Domain $domain): ?Model
    {
        $page = explode('@', $action)[0];
        if (! method_exists($page, 'getResource')) {
            return null;
        }
        $model = $page::getResource()::getModel();

        return $model === Domain::class ? $domain : $model::query()->first();
    }
}
