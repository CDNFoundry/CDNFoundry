<?php

namespace Tests\Feature;

use App\Filament\Admin\Pages\PlatformSettings as SettingsPage;
use App\Models\EarlierValue;
use App\Models\PlatformDnsSetting;
use App\Models\PlatformRuleset;
use App\Models\User;
use App\Support\EarlierValues;
use App\Support\PlatformSettings;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Tests\Support\BuildsServingEdges;
use Tests\TestCase;

/** Platform settings, the DNS identity, pools and platform rulesets keep what a change replaced, and can return to it. */
class EarlierValuesTest extends TestCase
{
    use BuildsServingEdges, RefreshDatabase;

    private User $admin;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->admin = User::factory()->admin()->create();
        $this->actingAs($this->admin);
    }

    public function test_platform_settings_return_to_an_earlier_value_as_a_normal_change(): void
    {
        $settings = app(PlatformSettings::class);
        $settings->update('display', ['timezone' => 'Asia/Singapore'], $this->admin);
        $earlier = EarlierValue::query()->sole();
        $this->assertSame(['platform_settings', 'display', $this->admin->id], [$earlier->subject, $earlier->subject_id, $earlier->actor_id]);
        $this->assertSame('UTC', $earlier->values['values']['timezone']);
        $this->getJson('/api/admin/earlier-values/platform_settings/display')->assertOk()->assertJsonPath('data.data.0.id', $earlier->id);

        $this->postJson("/api/admin/earlier-values/{$earlier->id}/restore")->assertOk();

        $this->assertSame('UTC', $settings->row('display', true)->values['timezone']);
        $this->assertDatabaseHas('audit_logs', ['action' => 'platform.earlier_values_restored']);
        $this->assertSame(2, EarlierValue::query()->count(), 'The return is itself a change that can be undone.');
    }

    public function test_a_value_that_is_no_longer_valid_refuses_the_whole_return(): void
    {
        EarlierValue::keep('platform_settings', 'display', ['values' => ['timezone' => 'Nowhere/Gone']]);

        $this->postJson('/api/admin/earlier-values/'.EarlierValue::query()->sole()->id.'/restore')->assertUnprocessable();

        $this->assertSame('UTC', app(PlatformSettings::class)->get('display', 'timezone'));
    }

    public function test_only_an_administrator_reads_or_returns(): void
    {
        EarlierValue::keep('platform_settings', 'display', ['values' => ['timezone' => 'UTC']]);
        $this->actingAs(User::factory()->create());

        $this->getJson('/api/admin/earlier-values/platform_settings/display')->assertForbidden();
        $this->postJson('/api/admin/earlier-values/'.EarlierValue::query()->sole()->id.'/restore')->assertForbidden();
    }

    public function test_kept_values_are_limited_per_object_and_by_age(): void
    {
        config(['platform.earlier_values' => ['per_object' => 3, 'days' => 90]]);
        EarlierValue::keep('pool', 1, ['name' => 'old']);
        $this->travel(91)->days();
        foreach (range(1, 5) as $number) {
            EarlierValue::keep('pool', 2, ['name' => "v{$number}"]);
        }

        $this->assertSame(['v3', 'v4', 'v5'], EarlierValue::query()->orderBy('id')->get()->map(fn (EarlierValue $value): string => $value->values['name'])->all());
    }

    public function test_a_pool_returns_through_the_same_checks_as_an_edit(): void
    {
        $pool = $this->sharedPool();
        $this->patchJson("/api/admin/edge-pools/{$pool->id}", ['maximum_domains_per_cell' => 7])->assertSuccessful();
        $earlier = EarlierValue::query()->where('subject', 'pool')->sole();
        $before = $earlier->values['maximum_domains_per_cell'];
        $this->assertSame(["Maximum Domains Per Cell: 7 -> {$before}"], EarlierValues::differences($earlier));

        $this->postJson("/api/admin/earlier-values/{$earlier->id}/restore")->assertAccepted();

        $this->assertSame($before, $pool->fresh()->maximum_domains_per_cell);

        // A replica count this kind of pool may not have is refused, as an edit would be.
        EarlierValue::keep('pool', $pool->id, ['replicas_per_edge' => 3, 'maximum_domains_per_cell' => 9]);
        $this->postJson('/api/admin/earlier-values/'.EarlierValue::query()->max('id').'/restore')->assertStatus(422);
        $this->assertSame($before, $pool->fresh()->maximum_domains_per_cell);
    }

    public function test_a_ruleset_returns_with_its_rules_and_enforcing_again_needs_its_name(): void
    {
        $ruleset = PlatformRuleset::query()->create(['name' => 'Probes', 'enabled' => true, 'applies_to_all' => true]);
        $url = "/api/admin/platform-rulesets/{$ruleset->id}/rules";
        $rule = ['conditions' => [['field' => 'path', 'operator' => 'equals', 'value' => '/probe']], 'action' => 'block', 'priority' => 10];
        $this->postJson($url, [...$rule, 'mode' => 'enforce', 'confirm_name' => 'Probes'])->assertCreated();
        $this->deleteJson("{$url}/{$ruleset->rules()->sole()->id}")->assertAccepted();
        $restore = '/api/admin/earlier-values/'.EarlierValue::query()->where('subject', 'platform_ruleset')->max('id').'/restore';

        $this->postJson($restore)->assertStatus(409)->assertJsonPath('code', 'rule_starts_in_recording');
        $this->assertSame(0, $ruleset->rules()->count());
        $this->postJson($restore, ['confirm_name' => 'Probes'])->assertAccepted();

        $this->assertSame(['block', 'enforce'], [$ruleset->rules()->sole()->action, $ruleset->rules()->sole()->mode]);
    }

    public function test_the_dns_identity_returns_and_asks_the_earlier_addresses_again(): void
    {
        $nameservers = [['hostname' => 'ns1.cdn.test', 'ipv4' => '8.8.4.4', 'ipv6' => null], ['hostname' => 'ns2.cdn.test', 'ipv4' => '8.8.8.8', 'ipv6' => null]];
        $settings = PlatformDnsSetting::query()->create([
            'id' => 1, 'platform_domain' => 'cdn.test', 'proxy_hostname' => 'proxy.cdn.test', 'nameservers' => $nameservers,
            'soa_primary' => 'ns1.cdn.test', 'soa_mailbox' => 'hostmaster.cdn.test', 'soa_refresh' => 3600, 'soa_retry' => 600,
            'soa_expire' => 1209600, 'soa_minimum_ttl' => 300, 'default_ttl' => 300, 'revision' => 1,
        ]);
        $nameservers[0]['ipv4'] = '1.1.1.1';
        $settings->update(['nameservers' => $nameservers, 'customer_nameserver_pairs' => [$nameservers], 'revision' => 2]);
        $restore = '/api/admin/earlier-values/'.EarlierValue::query()->where('subject', 'dns_identity')->sole()->id.'/restore';

        $this->postJson($restore)->assertStatus(409)->assertJsonPath('code', 'nameserver_not_answering');
        $this->postJson($restore, ['confirm_name' => 'cdn.test'])->assertAccepted();

        $this->assertSame('8.8.4.4', $settings->fresh()->nameservers[0]['ipv4']);
    }

    public function test_the_settings_page_returns_from_its_header(): void
    {
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        app(PlatformSettings::class)->update('display', ['timezone' => 'Asia/Singapore'], $this->admin);
        $earlier = EarlierValue::query()->sole();

        Livewire::test(SettingsPage::class)->callAction('earlierValues', ['earlier' => $earlier->id])->assertHasNoActionErrors();

        $this->assertSame('UTC', app(PlatformSettings::class)->row('display', true)->values['timezone']);
    }
}
