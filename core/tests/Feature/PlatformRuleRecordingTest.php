<?php

namespace Tests\Feature;

use App\Filament\Admin\Resources\PlatformRulesets\Pages\EditPlatformRuleset;
use App\Filament\Admin\Resources\PlatformRulesets\RelationManagers\RulesRelationManager;
use App\Models\PlatformRuleset;
use App\Models\User;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Tests\TestCase;

/** A new platform rule that blocks or challenges records first, and is enforced by a second step or the typed name. */
class PlatformRuleRecordingTest extends TestCase
{
    use RefreshDatabase;

    private PlatformRuleset $ruleset;

    private string $url;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->actingAs(User::factory()->admin()->create());
        $this->ruleset = PlatformRuleset::query()->create(['name' => 'Probes', 'enabled' => true, 'applies_to_all' => true]);
        $this->url = "/api/admin/platform-rulesets/{$this->ruleset->id}/rules";
    }

    public function test_a_new_blocking_rule_records_first_and_the_second_step_enforces_it(): void
    {
        $this->postJson($this->url, $this->rule())->assertCreated()->assertJsonPath('data.mode', 'shadow');
        $rule = $this->ruleset->rules()->sole();

        // A change that names no mode keeps the stored one.
        $this->patchJson("{$this->url}/{$rule->id}", [...$this->rule(), 'name' => 'Renamed'])->assertAccepted();
        $this->assertSame('shadow', $rule->fresh()->mode);
        $this->patchJson("{$this->url}/{$rule->id}", $this->rule(['mode' => 'enforce']))->assertAccepted();
        $this->assertSame('enforce', $rule->fresh()->mode);
        $this->assertDatabaseMissing('audit_logs', ['action' => 'platform.safeguard_overridden']);
    }

    public function test_enforcing_something_that_never_recorded_needs_the_ruleset_name(): void
    {
        $this->postJson($this->url, $this->rule(['mode' => 'enforce']))->assertStatus(409)
            ->assertJsonPath('code', 'rule_starts_in_recording')->assertJsonPath('details.confirm_name', 'Probes');
        $this->assertSame(0, $this->ruleset->rules()->count());
        $this->postJson($this->url, $this->rule(['mode' => 'enforce', 'confirm_name' => 'Probes']))->assertCreated()->assertJsonPath('data.mode', 'enforce');
        $this->assertDatabaseHas('audit_logs', ['action' => 'platform.safeguard_overridden']);

        // Widening an enforced rule is a new rule as far as visitors are concerned; renaming it is not.
        $rule = $this->ruleset->rules()->sole();
        $wider = $this->rule(['conditions' => [['field' => 'path', 'operator' => 'starts_with', 'value' => '/']]]);
        $this->patchJson("{$this->url}/{$rule->id}", $wider)->assertStatus(409)->assertJsonPath('code', 'rule_starts_in_recording');
        $this->patchJson("{$this->url}/{$rule->id}", [...$wider, 'mode' => 'shadow'])->assertAccepted();
        $this->assertSame('shadow', $rule->fresh()->mode);
    }

    public function test_rules_that_do_not_block_act_as_written(): void
    {
        $this->postJson($this->url, $this->rule(['action' => 'log']))->assertCreated()->assertJsonPath('data.mode', 'enforce');
    }

    public function test_a_ruleset_still_in_shadow_records_its_rules_and_its_stage_is_the_second_step(): void
    {
        $this->ruleset->update(['rollout_stage' => 'shadow']);

        $this->postJson($this->url, $this->rule())->assertCreated()->assertJsonPath('data.mode', 'enforce');
    }

    public function test_the_estimate_counts_every_reached_domain_and_says_when_analytics_is_down(): void
    {
        $down = false;
        Http::fake(function () use (&$down) {
            return $down ? Http::response('down', 500) : Http::response('{"examined":"200","matched":"7"}');
        });
        $this->postJson("{$this->url}/estimate", $this->rule())->assertOk()
            ->assertJsonPath('data.matched', 7)->assertJsonPath('data.events_examined', 200);

        $down = true;
        $this->postJson("{$this->url}/estimate", $this->rule())->assertStatus(503)->assertJsonPath('code', 'analytics_unavailable');
    }

    public function test_the_panel_creates_in_shadow_and_enforces_in_a_second_step(): void
    {
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        Http::fake(fn () => Http::response('down', 500));
        $manager = fn () => Livewire::test(RulesRelationManager::class, ['ownerRecord' => $this->ruleset, 'pageClass' => EditPlatformRuleset::class]);

        $manager()->callTableAction('create', data: $this->rule(['enabled' => true]))->assertHasNoTableActionErrors();
        $rule = $this->ruleset->rules()->sole();
        $this->assertSame('shadow', $rule->mode);
        $enforce = $manager()->mountTableAction('enforce', $rule);
        $this->assertStringContainsString('Analytics is not answering', (string) $enforce->instance()->getMountedAction()->getModalDescription());
        $enforce->callMountedTableAction()->assertHasNoTableActionErrors();
        $this->assertSame('enforce', $rule->fresh()->mode);

        $manager()->callTableAction('create', data: $this->rule(['enabled' => true, 'mode' => 'enforce', 'action' => 'challenge']))->assertHasTableActionErrors(['confirm_name' => 'required']);
        $manager()->callTableAction('create', data: $this->rule(['enabled' => true, 'mode' => 'enforce', 'action' => 'challenge', 'confirm_name' => 'Probes']))->assertHasNoTableActionErrors();
        $this->assertSame(2, $this->ruleset->rules()->count());
    }

    /**
     * @param  array<string, mixed>  $extra
     * @return array<string, mixed>
     */
    private function rule(array $extra = []): array
    {
        return ['conditions' => [['field' => 'path', 'operator' => 'equals', 'value' => '/probe']], 'action' => 'block', 'priority' => 10, ...$extra];
    }
}
