<?php

namespace Tests\Feature;

use App\Filament\Admin\Pages\PlatformSettings as PlatformSettingsPage;
use App\Filament\Domain\Resources\Domains\Pages\ViewDomain;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Models\Domain;
use App\Models\SystemSetting;
use App\Models\User;
use App\Support\MitigationRules;
use App\Support\PlatformSettings;
use App\Support\SecurityConfig;
use App\Support\VirtualPatches;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Tests\TestCase;

class VirtualPatchesTest extends TestCase
{
    use RefreshDatabase;

    private const SHIPPED = 'CVE-2017-9841';

    private function turnOn(bool $enabled = true): void
    {
        app(PlatformSettings::class)->update('virtual_patches', ['enabled' => $enabled], User::factory()->admin()->create());
    }

    private function ownedDomain(): array
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'patched.example', 'display_name' => 'patched.example', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user->id);

        return [$user, $domain, "/api/domains/{$domain->id}/security/virtual-patches"];
    }

    public function test_no_domain_can_use_it_while_the_platform_switch_is_off(): void
    {
        $this->turnOff('virtual_patches.enabled');
        Queue::fake();
        [$user, $domain, $url] = $this->ownedDomain();

        $this->assertFalse(VirtualPatches::enabled());
        $this->assertFalse(SystemSetting::query()->findOrFail('virtual_patches')->values['enabled']);
        $this->assertArrayNotHasKey('virtual_patches', SecurityConfig::compile($domain));
        $this->actingAs($user)->getJson($url)->assertOk()->assertJsonPath('data.virtual_patches', null)->assertJsonPath('data.available', false);
        $this->actingAs($user)->putJson($url, ['action' => 'log'])->assertStatus(409)->assertJsonPath('code', 'virtual_patches_unavailable');
        $this->assertSame(1, $domain->refresh()->revision);
    }

    public function test_only_an_administrator_turns_the_platform_switch_and_it_reaches_every_edge_domain(): void
    {
        $this->turnOff('virtual_patches.enabled');
        Queue::fake();
        $this->actingAs(User::factory()->create())->patchJson('/api/admin/system/settings/virtual_patches', ['values' => ['enabled' => true]])->assertForbidden();
        $this->actingAs(User::factory()->admin()->create())->patchJson('/api/admin/system/settings/virtual_patches', ['values' => ['enabled' => true]])->assertSuccessful();
        Queue::assertPushed(ReconcileAllEdgeDomains::class);
    }

    public function test_a_domain_chooses_log_and_turns_single_patches_off(): void
    {
        Queue::fake();
        $this->turnOn();
        [$user, $domain, $url] = $this->ownedDomain();

        $this->actingAs(User::factory()->create())->putJson($url, ['action' => 'log'])->assertNotFound();
        $this->actingAs($user)->putJson($url, ['action' => 'drop'])->assertUnprocessable();
        $this->actingAs($user)->putJson($url, ['action' => 'log', 'off' => ['CVE-2000-0001']])->assertUnprocessable();
        $this->actingAs($user)->putJson($url, ['action' => 'log', 'off' => [self::SHIPPED, self::SHIPPED]])->assertUnprocessable();
        $this->assertNull($domain->refresh()->virtual_patches);

        $this->actingAs($user)->putJson($url, ['action' => 'log', 'off' => [self::SHIPPED]])->assertStatus(202);
        $this->assertSame(['action' => 'log', 'off' => [self::SHIPPED]], SecurityConfig::compile($domain->refresh())['virtual_patches']);
        $this->assertSame(2, $domain->revision);
        $this->assertDatabaseHas('audit_logs', ['action' => 'security.virtual_patches_updated']);
        $patches = collect($this->actingAs($user)->getJson($url)->assertOk()->assertJsonPath('data.actions', ['log'])->json('data.patches'));
        $this->assertTrue($patches->firstWhere('id', self::SHIPPED)['off']);

        // The platform switch stops every patch without touching what the domain chose.
        app(PlatformSettings::class)->update('virtual_patches', ['enabled' => false], User::factory()->admin()->create());
        $this->assertArrayNotHasKey('virtual_patches', SecurityConfig::compile($domain->refresh()));
        $this->assertNotNull($domain->virtual_patches);

        $this->actingAs($user)->deleteJson($url)->assertStatus(202);
        $this->assertNull($domain->refresh()->virtual_patches);
    }

    public function test_blocking_is_refused_with_a_stable_code_while_it_is_not_offered(): void
    {
        Queue::fake();
        $this->turnOn();
        [$user, $domain, $url] = $this->ownedDomain();

        $this->assertFalse(config('security.virtual_patch_block_available'));
        $this->actingAs($user)->putJson($url, ['action' => 'block'])->assertStatus(409)->assertJsonPath('code', 'virtual_patch_block_unavailable');
        $this->assertNull($domain->refresh()->virtual_patches);
        // A stored block choice from a later release is delivered as log.
        $domain->update(['virtual_patches' => ['action' => 'block', 'off' => []]]);
        $this->assertSame('log', SecurityConfig::compile($domain)['virtual_patches']['action']);

        config(['security.virtual_patch_block_available' => true]);
        $this->actingAs($user)->putJson($url, ['action' => 'block'])->assertStatus(202);
        $this->assertSame('block', SecurityConfig::compile($domain->refresh())['virtual_patches']['action']);
    }

    public function test_a_security_event_names_the_patch(): void
    {
        [, $domain] = $this->ownedDomain();

        $described = MitigationRules::describe($domain, [self::SHIPPED, 'CVE-1999-0001'])[self::SHIPPED];
        $this->assertSame(['virtual_patch', 'Virtual patch CVE-2017-9841, PHPUnit'], [$described['type'], $described['label']]);
    }

    public function test_the_panels_offer_log_only(): void
    {
        $this->turnOff('virtual_patches.enabled');
        Queue::fake();
        [$user, $domain] = $this->ownedDomain();
        Filament::setCurrentPanel(Filament::getPanel('app'));
        $this->actingAs($user);
        Livewire::test(ViewDomain::class, ['record' => $domain->id])->assertDontSee('Virtual patches')->assertDontSee('Not turned on')->assertActionHidden('virtualPatches');

        $this->turnOn();
        $this->actingAs($user);
        Livewire::test(ViewDomain::class, ['record' => $domain->id])->assertActionVisible('virtualPatches')
            ->callAction('virtualPatches', ['action' => 'block'])->assertHasActionErrors(['action']);
        Livewire::test(ViewDomain::class, ['record' => $domain->id])
            ->callAction('virtualPatches', ['action' => 'log', 'off' => [self::SHIPPED]])->assertHasNoActionErrors()->assertNotified('Virtual patches saved');
        $this->assertSame(['action' => 'log', 'off' => [self::SHIPPED]], $domain->refresh()->virtual_patches);
        Livewire::test(ViewDomain::class, ['record' => $domain->id])->assertSee('Logging, 1 turned off')
            ->callAction(['virtualPatches', 'turnOff'])->assertNotified('Virtual patches turned off');
        $this->assertNull($domain->refresh()->virtual_patches);

        // Once the administrator turns the feature off, a saved choice is kept but not shown as if it worked.
        $domain->update(['virtual_patches' => ['action' => 'log', 'off' => []]]);
        $this->turnOn(false);
        $this->actingAs($user);
        Livewire::test(ViewDomain::class, ['record' => $domain->id])->assertDontSee('Virtual patches');
        $this->assertNotNull($domain->refresh()->virtual_patches);

        Filament::setCurrentPanel(Filament::getPanel('admin'));
        $this->actingAs(User::factory()->admin()->create());
        Livewire::test(PlatformSettingsPage::class)->assertSee('Offer virtual patches');
    }
}
