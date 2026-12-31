<?php

namespace Tests\Feature;

use App\Filament\Admin\Pages\ConfirmIdentity;
use App\Filament\Admin\Pages\PlatformSettings as PlatformSettingsPage;
use App\Filament\Admin\Resources\Users\Pages\EditUser;
use App\Filament\Shared\Pages\ApiTokens;
use App\Models\ApiToken;
use App\Models\Backup;
use App\Models\Edge;
use App\Models\User;
use App\Support\PlatformSettings;
use App\Support\ResticBackupRepository;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Hash;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Symfony\Component\Process\Process;
use Tests\Support\BuildsServingEdges;
use Tests\Support\ProtectsAccounts;
use Tests\TestCase;

/** Two-factor sign-in, confirming again, token limits and backup protection, by session and by token. */
class AccountProtectionTest extends TestCase
{
    use BuildsServingEdges, ProtectsAccounts, RefreshDatabase;

    private User $admin;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->admin = User::factory()->admin()->create();
        Filament::setCurrentPanel(Filament::getPanel('admin'));
    }

    public function test_everything_is_off_after_the_upgrade_and_existing_behaviour_stays(): void
    {
        $token = $this->token($this->admin);
        $other = User::factory()->create();

        $this->as($token)->deleteJson("/api/admin/users/{$other->id}")->assertNoContent();
        $this->as($token)->postJson('/api/me/tokens', ['name' => 'second'])->assertCreated();
        $this->app['auth']->forgetGuards();
        $this->actingAs($this->admin, 'web')->get('/admin')->assertOk();
    }

    public function test_dangerous_actions_ask_again_from_a_token_and_a_session(): void
    {
        $this->protect(['confirm_dangerous_actions' => true]);
        $other = User::factory()->create();
        $token = $this->token($this->admin);

        $this->as($token)->deleteJson("/api/admin/users/{$other->id}")->assertForbidden()->assertJsonPath('code', 'confirmation_required');
        $this->assertModelExists($other);
        $this->as($token)->postJson('/api/me/tokens', ['name' => 'full'])->assertForbidden()->assertJsonPath('code', 'confirmation_required');
        // A read token is not full access and is not asked.
        $this->as($token)->postJson('/api/me/tokens', ['name' => 'read', 'abilities' => ['read']])->assertCreated();

        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'wrong'])->assertUnprocessable();
        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'password'])->assertOk()->assertJsonStructure(['data' => ['confirmed_until']]);
        $this->as($token)->deleteJson("/api/admin/users/{$other->id}")->assertNoContent();

        // The confirmation belongs to that token, and it ages.
        $third = User::factory()->create();
        $this->as($this->token($this->admin))->deleteJson("/api/admin/users/{$third->id}")->assertForbidden();
        $this->travel(11)->minutes();
        $this->as($token)->deleteJson("/api/admin/users/{$third->id}")->assertForbidden();

        $this->app['auth']->forgetGuards();
        $this->actingAs($this->admin)->deleteJson("/api/admin/users/{$third->id}")->assertForbidden()->assertJsonPath('code', 'confirmation_required');
        $this->actingAs($this->admin)->postJson('/api/me/confirm', ['secret' => 'password'])->assertOk();
        $this->actingAs($this->admin)->deleteJson("/api/admin/users/{$third->id}")->assertNoContent();
    }

    public function test_a_two_factor_code_and_a_recovery_code_confirm_and_attempts_are_bounded(): void
    {
        $this->withSecondFactor($this->admin)->saveAppAuthenticationRecoveryCodes([Hash::make('recovery-one')]);
        $token = $this->token($this->admin->refresh());

        $this->as($token)->postJson('/api/me/confirm', ['secret' => $this->code($this->admin)])->assertOk();
        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'recovery-one'])->assertOk();
        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'recovery-one'])->assertUnprocessable();
        foreach (range(1, 4) as $attempt) {
            $this->as($token)->postJson('/api/me/confirm', ['secret' => 'wrong'])->assertUnprocessable();
        }
        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'password'])->assertTooManyRequests();
        $this->assertDatabaseHas('audit_logs', ['action' => 'auth.confirmation_failed', 'actor_id' => $this->admin->id]);
    }

    public function test_dangerous_actions_can_be_closed_to_tokens_altogether(): void
    {
        $this->protect(['tokens_run_dangerous_actions' => false]);
        $other = User::factory()->create();
        $edge = Edge::query()->create(['name' => 'pop-1', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => false, 'drained' => true]);
        $token = $this->token($this->admin);
        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'password'])->assertOk();

        $this->as($token)->deleteJson("/api/admin/users/{$other->id}")->assertForbidden()->assertJsonPath('code', 'token_action_closed');
        $this->as($token)->deleteJson("/api/admin/edges/{$edge->id}")->assertForbidden()->assertJsonPath('code', 'token_action_closed');
        $this->as($token)->patchJson('/api/admin/system/settings/protection', ['values' => ['tokens_run_dangerous_actions' => true]])
            ->assertForbidden()->assertJsonPath('code', 'token_action_closed');
        $this->app['auth']->forgetGuards();
        $this->actingAs($this->admin)->deleteJson("/api/admin/users/{$other->id}")->assertNoContent();
        $this->actingAs($this->admin)->deleteJson("/api/admin/edges/{$edge->id}")->assertNoContent();
    }

    public function test_deleting_an_edge_and_an_override_need_a_confirmation(): void
    {
        $this->protect(['confirm_dangerous_actions' => true]);
        $this->pool = $this->sharedPool();
        $only = $this->pop('pop-1', 1);
        $this->domain('example.com');
        $token = $this->token($this->admin);

        $this->as($token)->postJson("/api/admin/edges/{$only->edge->id}/drain", ['confirm_name' => 'pop-1'])
            ->assertForbidden()->assertJsonPath('code', 'confirmation_required');
        $this->assertFalse($only->edge->fresh()->drained);
        $this->assertDatabaseMissing('audit_logs', ['action' => 'platform.safeguard_overridden']);
        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'password'])->assertOk();
        $this->as($token)->postJson("/api/admin/edges/{$only->edge->id}/drain", ['confirm_name' => 'pop-1'])->assertSuccessful();
        $this->assertDatabaseHas('audit_logs', ['action' => 'platform.safeguard_overridden']);

        $this->travel(11)->minutes();
        $only->edge->fresh()->update(['enabled' => false]);
        $this->as($token)->deleteJson("/api/admin/edges/{$only->edge->id}")->assertForbidden()->assertJsonPath('code', 'confirmation_required');
        $this->assertModelExists($only->edge);
    }

    public function test_requiring_two_factor_cannot_lock_everyone_out(): void
    {
        $token = $this->token($this->admin);
        $this->as($token)->patchJson('/api/admin/system/settings/protection', ['values' => ['require_two_factor' => true]])
            ->assertUnprocessable()->assertJsonValidationErrors('require_two_factor');
        $this->app['auth']->forgetGuards();
        $this->artisan('cdnf:platform:settings:set', ['group' => 'protection', 'values' => '{"require_two_factor":true}'])->assertFailed();

        $this->withSecondFactor($this->admin);
        $without = User::factory()->admin()->create();
        $oldToken = $this->token($without);
        $this->as($this->token($this->admin))->patchJson('/api/admin/system/settings/protection', ['values' => ['require_two_factor' => true]])->assertOk();

        // The administrator without it sets it up first; a token made before keeps working.
        $this->app['auth']->forgetGuards();
        $this->actingAs($without, 'web')->get('/admin')->assertRedirect(Filament::getPanel('admin')->getSetUpRequiredMultiFactorAuthenticationUrl());
        $this->actingAs($without)->getJson('/api/admin/users')->assertForbidden()->assertJsonPath('code', 'two_factor_setup_required');
        // Nor can that session use the rest of the API, apart from its own account.
        $this->actingAs($without)->getJson('/api/domains')->assertForbidden()->assertJsonPath('code', 'two_factor_setup_required');
        $this->actingAs($without)->getJson('/api/me')->assertOk();
        $this->app['auth']->forgetGuards();
        $this->postJson('/api/auth/login', ['email' => $without->email, 'password' => 'password'])->assertForbidden()->assertJsonPath('code', 'two_factor_setup_required');
        $this->as($oldToken)->getJson('/api/admin/users')->assertOk();
        $this->app['auth']->forgetGuards();
        $this->actingAs($this->admin, 'web')->get('/admin')->assertOk();
        $this->actingAs($this->admin)->getJson('/api/admin/system/components')->assertOk()
            ->assertJsonPath('data.components.account_protection.status', 'degraded')->assertJsonPath('data.components.account_protection.details.administrators_without_two_factor', 1);
    }

    public function test_the_control_host_recovers_a_lost_second_factor_and_a_lockout(): void
    {
        $this->withSecondFactor($this->admin);
        $this->protect(['require_two_factor' => true]);
        $token = $this->token($this->admin->refresh());

        $this->artisan('cdnf:admin:recover', ['email' => $this->admin->email, '--reset-two-factor' => true, '--allow-password-only' => true])
            ->expectsOutputToContain('two-factor sign-in removed')->assertSuccessful();

        $this->assertFalse($this->admin->fresh()->hasTwoStepSignIn());
        $this->assertSame(0, $this->admin->tokens()->count());
        $this->as($token)->getJson('/api/me')->assertUnauthorized();
        $this->assertFalse(app(PlatformSettings::class)->row('protection', true)->values['require_two_factor']);
        $this->assertDatabaseHas('audit_logs', ['action' => 'user.recovered_on_host']);
        $this->assertDatabaseHas('audit_logs', ['action' => 'protection.weakened']);

        $this->artisan('cdnf:admin:recover', ['email' => $this->admin->email, '--password' => true])
            ->expectsQuestion('New password', 'Another-Password-42')->expectsQuestion('Confirm password', 'Another-Password-42')->assertSuccessful();
        $this->artisan('cdnf:admin:recover', ['email' => $this->admin->email, '--disable' => true])->assertSuccessful();
        $this->assertTrue($this->admin->fresh()->isDisabled());
        $this->artisan('cdnf:admin:recover', ['email' => 'nobody@example.com'])->assertFailed();
    }

    public function test_sign_in_setting_changes_need_a_confirmation_and_a_weakening_is_recorded(): void
    {
        $this->protect(['confirm_dangerous_actions' => true]);
        $token = $this->token($this->admin);

        $this->as($token)->patchJson('/api/admin/system/settings/rate_limits', ['values' => ['login_per_minute' => 900]])
            ->assertForbidden()->assertJsonPath('code', 'confirmation_required');
        $this->as($token)->patchJson('/api/admin/system/settings/rate_limits', ['values' => ['bulk_per_minute' => 30]])->assertOk();
        $this->as($token)->postJson('/api/me/confirm', ['secret' => 'password'])->assertOk();
        $this->as($token)->patchJson('/api/admin/system/settings/protection', ['values' => ['confirm_dangerous_actions' => false]])->assertOk();
        $this->assertDatabaseHas('audit_logs', ['action' => 'protection.weakened']);
    }

    public function test_full_access_tokens_end_and_can_be_limited_to_ipv4_and_ipv6_networks(): void
    {
        $token = $this->token($this->admin);
        $created = $this->as($token)->postJson('/api/me/tokens', ['name' => 'ci', 'allowed_networks' => ['192.0.2.0/24', '2001:db8::/32']])->assertCreated();
        $this->assertNotNull($created->json('data.expires_at'));
        $limited = $created->json('data.token');
        $this->as($token)->postJson('/api/me/tokens', ['name' => 'bad', 'allowed_networks' => ['192.0.2.0/33']])->assertUnprocessable();
        $this->as($token)->postJson('/api/me/tokens', ['name' => 'bad', 'allowed_networks' => array_fill(0, ApiToken::MAX_NETWORKS + 1, '192.0.2.1')])->assertUnprocessable();

        foreach (['192.0.2.7' => 200, '2001:db8::9' => 200, '198.51.100.1' => 401, '2001:db9::1' => 401] as $address => $status) {
            $this->app['auth']->forgetGuards();
            $this->withServerVariables(['REMOTE_ADDR' => $address])->withToken($limited)->getJson('/api/me')->assertStatus($status);
        }
    }

    public function test_a_backup_inside_the_protected_period_cannot_be_deleted_from_the_panel_or_api(): void
    {
        $this->protect(['backup_protection_days' => 7]);
        $backup = Backup::query()->create(['status' => 'succeeded', 'snapshot_id' => str_repeat('a', 64)]);
        $token = $this->token($this->admin);

        $this->as($token)->deleteJson("/api/admin/backups/{$backup->id}")->assertConflict()->assertJsonPath('code', 'backup_protected');
        $this->assertSame('succeeded', $backup->fresh()->status);
        $this->travel(8)->days();
        $this->as($this->token($this->admin))->deleteJson("/api/admin/backups/{$backup->id}")->assertAccepted();
        $this->assertSame('deleting', $backup->fresh()->status);
    }

    public function test_pruning_keeps_every_snapshot_of_the_protected_period(): void
    {
        config(['services.backups.repository' => '/tmp/repository', 'services.backups.password_file' => __FILE__]);
        $repository = new class extends ResticBackupRepository
        {
            /** @var list<list<string>> */
            public array $commands = [];

            protected function process(array $command, int $timeout): Process
            {
                $this->commands[] = $command;

                return new Process(['true']);
            }
        };

        $repository->prune();
        $this->assertNotContains('--keep-within', $repository->commands[0]);
        $this->protect(['backup_protection_days' => 30]);
        $repository->commands = [];
        $repository->prune();
        foreach ($repository->commands as $command) {
            $this->assertSame('30d', $command[array_search('--keep-within', $command, true) + 1]);
        }
    }

    public function test_the_panel_asks_again_and_the_confirmation_page_returns(): void
    {
        $this->protect(['confirm_dangerous_actions' => true]);
        $other = User::factory()->create();
        $this->actingAs($this->admin);

        Livewire::test(EditUser::class, ['record' => $other->id])->callAction('delete')->assertNotified('Confirm it is you');
        $this->assertModelExists($other);
        Livewire::test(ApiTokens::class)->set('name', 'full')->call('createToken')->assertNotified('Confirm it is you');
        $this->assertSame(0, $this->admin->tokens()->count());

        Livewire::test(ConfirmIdentity::class)->set('secret', 'wrong')->call('confirm')->assertHasErrors('secret');
        Livewire::test(ConfirmIdentity::class, ['back' => '//example.net'])->set('secret', 'password')->call('confirm')->assertRedirect('/admin');
        Livewire::test(EditUser::class, ['record' => $other->id])->callAction('delete');
        $this->assertModelMissing($other);
    }

    public function test_the_settings_page_names_the_lockout_and_saves_nothing(): void
    {
        $this->actingAs($this->admin);

        Livewire::test(PlatformSettingsPage::class)
            ->set('data.protection.require_two_factor', true)->set('data.display.timezone', 'Asia/Singapore')
            ->call('save')->assertHasErrors(['data.protection.require_two_factor']);
        $this->assertSame('UTC', app(PlatformSettings::class)->row('display', true)->values['timezone']);
    }
}
