<?php

namespace Tests\Feature;

use App\Enums\DomainLifecycleState;
use App\Filament\Admin\Pages\Investigate as AdminInvestigate;
use App\Filament\Domain\Pages\Investigate as DomainInvestigate;
use App\Models\Domain;
use App\Models\User;
use App\Support\PlatformSettings;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Tests\TestCase;

class InvestigatePanelTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        Http::fake(fn () => Http::response(''));
    }

    public function test_the_pages_exist_only_while_the_feature_is_on(): void
    {
        [$admin, $user] = $this->accounts();
        $this->enable(['enabled' => false]);

        $this->actingAs($admin)->get('/admin/investigate')->assertForbidden();
        $this->actingAs($user)->get('/app/investigate')->assertForbidden();

        $this->enable();
        $this->actingAs($admin)->get('/admin/investigate')->assertOk()->assertSee('investigate-query', false);
        $this->actingAs($user)->get('/app/investigate')->assertOk()->assertSee('investigate-query', false);
    }

    public function test_the_page_blocks_and_lists_through_the_ordinary_rules_and_lists(): void
    {
        [, $user, $mine, $other] = $this->accounts();
        $this->enable();
        Filament::setCurrentPanel(Filament::getPanel('app'));
        $this->actingAs($user);

        Livewire::test(DomainInvestigate::class)->set('q', '198.51.100.7')->call('search')
            ->assertSee('198.51.100.0/24')
            ->callAction('blockSubject', ['domain_id' => $mine->id])->assertHasNoActionErrors()
            ->callAction('listSubject', ['domain_id' => $mine->id, 'list' => 'abusers'])->assertHasNoActionErrors();

        $rule = $mine->securityRules()->sole();
        $this->assertSame([['field' => 'client_ip', 'operator' => 'equals', 'value' => '198.51.100.7']], $rule->conditions);
        $this->assertSame('block', $rule->action);
        $this->assertSame(['198.51.100.7/32'], $mine->ipLists()->where('name', 'abusers')->sole()->entries);

        Livewire::test(DomainInvestigate::class)->set('q', 'AS64500')->call('search')
            ->callAction('challengeSubject', ['domain_id' => $other->id]);
        $this->assertSame(0, $other->securityRules()->count());
    }

    public function test_the_page_keeps_the_selected_week_for_an_all_domain_search(): void
    {
        [$admin, $user] = $this->accounts();
        $this->enable();
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        $this->actingAs($admin);

        Livewire::test(AdminInvestigate::class)->set('q', 'AS64500')->set('window', '7d')->call('search')
            ->assertSee('Last 7 days')->assertDontSee('Showing the last 24 hours.')
            ->set('q', '198.51.100.7')->call('search')->assertDontSee('Showing the last 24 hours.');

        Filament::setCurrentPanel(Filament::getPanel('app'));
        $this->actingAs($user);
        Livewire::test(DomainInvestigate::class)->set('q', 'AS64500')->set('window', '7d')->call('search')
            ->assertSee('Last 7 days')->assertDontSee('Showing the last 24 hours.');
    }

    public function test_an_invalid_value_and_an_outage_are_said_on_the_page(): void
    {
        [$admin] = $this->accounts();
        $this->enable();
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        $this->actingAs($admin);

        Livewire::withQueryParams(['q' => 'javascript://x'])->test(AdminInvestigate::class)->assertSee('This search cannot run');
        Http::assertNothingSent();
    }

    private function enable(array $values = []): void
    {
        app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => true, 'searches_per_minute' => 100, ...$values]]);
    }

    /** @return array{0: User, 1: User, 2: Domain, 3: Domain} */
    private function accounts(): array
    {
        $admin = User::factory()->admin()->create();
        $user = User::factory()->create();
        $domain = fn (string $name): Domain => Domain::query()->create(['name' => $name, 'display_name' => $name, 'lifecycle_state' => DomainLifecycleState::Active, 'revision' => 1, 'nameservers_verified_at' => now()]);
        $mine = $domain('mine.example.test');
        $other = $domain('theirs.example.test');
        $mine->users()->attach($user, ['created_at' => now()]);

        return [$admin, $user, $mine, $other];
    }
}
