<?php

namespace Tests\Feature;

use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use App\Models\User;
use App\Support\SecurityPresets;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

class SecurityPresetsTest extends TestCase
{
    use RefreshDatabase;

    private function ownedDomain(): array
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'presets.example', 'display_name' => 'Presets', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user->id);

        return [$user, $domain];
    }

    public function test_user_agent_preset_writes_one_rule_per_value_and_replaces_as_a_unit(): void
    {
        Queue::fake();
        [$user, $domain] = $this->ownedDomain();
        $url = "/api/domains/{$domain->id}/security/presets/user-agent";

        $this->actingAs($user)->putJson($url, ['values' => ['sqlmap', 'BadBot', 'badbot', ' Nikto '], 'action' => 'block'])->assertAccepted();
        $rules = $domain->securityRules()->where('preset', 'user_agent')->orderBy('priority')->get();
        $this->assertSame(['sqlmap', 'BadBot', 'Nikto'], $rules->map(fn ($rule) => $rule->conditions[0]['value'])->all());
        $this->assertSame(['user_agent'], $rules->pluck('conditions.0.field')->unique()->values()->all());
        $this->assertSame(2, $domain->refresh()->revision);

        // Saving again replaces the set in one revision, keeps rules the user wrote, and can challenge instead.
        $own = $this->actingAs($user)->postJson("/api/domains/{$domain->id}/security/rules", ['conditions' => [['field' => 'path', 'operator' => 'equals', 'value' => '/x']], 'action' => 'log', 'priority' => 1])->json('data.id');
        $this->actingAs($user)->putJson($url, ['values' => ['curl'], 'action' => 'challenge'])->assertAccepted();
        $this->assertSame(['curl'], $domain->securityRules()->where('preset', 'user_agent')->get()->map(fn ($rule) => $rule->conditions[0]['value'])->all());
        $this->assertSame('challenge', $domain->securityRules()->where('preset', 'user_agent')->firstOrFail()->action);
        $this->assertTrue($domain->securityRules()->whereKey($own)->exists());
        $this->assertSame(['values' => ['curl'], 'action' => 'challenge', 'enabled' => true], $this->actingAs($user)->getJson("/api/domains/{$domain->id}/security/presets")->json('data.user_agent'));

        $this->actingAs($user)->deleteJson($url)->assertAccepted();
        $this->assertSame(0, $domain->securityRules()->where('preset', 'user_agent')->count());
        $this->assertNull($this->actingAs($user)->getJson("/api/domains/{$domain->id}/security/presets")->json('data.user_agent'));
        Queue::assertPushed(ReconcileEdgeDomain::class);
    }

    public function test_user_agent_preset_validates_and_is_bounded(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $url = "/api/domains/{$domain->id}/security/presets/user-agent";
        foreach ([['values' => [], 'action' => 'block'], ['values' => ['x'], 'action' => 'allow'], ['values' => ['x'], 'action' => 'log'], ['values' => [str_repeat('a', 101)], 'action' => 'block'],
            ['values' => array_map(fn (int $i): string => "bot$i", range(1, 51)), 'action' => 'block'], ['values' => ['   '], 'action' => 'block'], ['action' => 'block']] as $body) {
            $this->actingAs($user)->putJson($url, $body)->assertUnprocessable();
        }
        $this->assertSame(0, $domain->securityRules()->count());
        $this->assertSame(1, $domain->refresh()->revision);
        $this->actingAs($user)->putJson($url, ['values' => array_map(fn (int $i): string => "bot$i", range(1, 50)), 'action' => 'block'])->assertAccepted();
        $this->assertSame(50, $domain->securityRules()->count());

        $this->actingAs(User::factory()->create())->putJson($url, ['values' => ['x'], 'action' => 'block'])->assertNotFound();
        $this->actingAs(User::factory()->create())->getJson("/api/domains/{$domain->id}/security/presets")->assertNotFound();
    }

    public function test_hotlink_preset_is_one_rule_that_always_allows_the_domain_itself(): void
    {
        Queue::fake();
        [$user, $domain] = $this->ownedDomain();
        $url = "/api/domains/{$domain->id}/security/presets/hotlink";

        $this->actingAs($user)->putJson($url, ['extensions' => ['JPG', '.png', 'png'], 'allowed_hosts' => ['Partner.example', 'cdn.example']])->assertAccepted();
        $rule = $domain->securityRules()->where('preset', 'hotlink')->firstOrFail();
        $this->assertSame('block', $rule->action);
        $this->assertSame(['field' => 'file_extension', 'operator' => 'in_list', 'value' => ['jpg', 'png']], $rule->conditions[0]);
        $this->assertSame(['field' => 'referer_present', 'operator' => 'equals', 'value' => true], $rule->conditions[1]);
        $this->assertSame('referer_host', $rule->conditions[2]['field']);
        $this->assertSame('not_in_list', $rule->conditions[2]['operator']);
        $this->assertEqualsCanonicalizing(['partner.example', 'cdn.example', 'presets.example', 'www.presets.example'], $rule->conditions[2]['value']);
        $this->assertSame(['extensions' => ['jpg', 'png'], 'allowed_hosts' => ['partner.example', 'cdn.example'], 'enabled' => true], $this->actingAs($user)->getJson("/api/domains/{$domain->id}/security/presets")->json('data.hotlink'));

        $this->actingAs($user)->putJson($url, ['extensions' => ['gif']])->assertAccepted();
        $this->assertSame(1, $domain->securityRules()->where('preset', 'hotlink')->count());
        foreach ([['extensions' => []], ['extensions' => ['not a ext']], ['extensions' => ['jpg'], 'allowed_hosts' => ['bad host!']], ['extensions' => ['jpg'], 'allowed_hosts' => array_fill(0, 49, 'a.example')]] as $bad) {
            $this->actingAs($user)->putJson($url, $bad)->assertUnprocessable();
        }
        $this->actingAs($user)->deleteJson($url)->assertAccepted();
        $this->assertSame(0, $domain->securityRules()->count());
    }

    public function test_editing_a_preset_rule_by_hand_makes_it_an_ordinary_rule(): void
    {
        Queue::fake();
        [$user, $domain] = $this->ownedDomain();
        $this->actingAs($user)->putJson("/api/domains/{$domain->id}/security/presets/user-agent", ['values' => ['sqlmap'], 'action' => 'block'])->assertAccepted();
        $rule = $domain->securityRules()->firstOrFail();
        $this->actingAs($user)->patchJson("/api/domains/{$domain->id}/security/rules/{$rule->id}", ['conditions' => [['field' => 'user_agent', 'operator' => 'contains', 'value' => 'nikto']], 'action' => 'block', 'priority' => 5])->assertAccepted();
        $this->assertNull($rule->refresh()->preset);
        $this->assertNull(SecurityPresets::current($domain, SecurityPresets::USER_AGENT));
    }

    public function test_each_common_preset_writes_the_rules_it_describes_and_reads_its_values_back(): void
    {
        Queue::fake();
        [$user, $domain] = $this->ownedDomain();
        $cases = [
            'probe-paths' => [['paths' => ['/.env', '/.git/'], 'action' => 'block'], [[['field' => 'path', 'operator' => 'contains', 'value' => '/.env']], [['field' => 'path', 'operator' => 'contains', 'value' => '/.git/']]]],
            'private-paths' => [['paths' => ['/admin'], 'addresses' => ['203.0.113.7', '2001:db8::/32'], 'action' => 'block'],
                [[['field' => 'path', 'operator' => 'starts_with', 'value' => '/admin'], ['field' => 'client_ip', 'operator' => 'not_in_list', 'value' => ['203.0.113.7', '2001:db8::/32']]]]],
            'countries' => [['mode' => 'allow', 'countries' => ['SG', 'DE'], 'action' => 'challenge'], [[['field' => 'country', 'operator' => 'not_in_list', 'value' => ['SG', 'DE']]]]],
            'sign-in-limit' => [['paths' => ['/login'], 'requests' => 10, 'block_minutes' => 15, 'action' => 'block'],
                [[['field' => 'path', 'operator' => 'in_list', 'value' => ['/login']], ['field' => 'method', 'operator' => 'equals', 'value' => 'POST']]]],
            'request-limit' => [['path' => '/api/', 'requests' => 300, 'block_minutes' => 5, 'action' => 'log'], [[['field' => 'path', 'operator' => 'starts_with', 'value' => '/api/']]]],
        ];
        foreach ($cases as $slug => [$values, $conditions]) {
            $name = str_replace('-', '_', $slug);
            $url = "/api/domains/{$domain->id}/security/presets/$slug";
            $this->actingAs($user)->putJson($url, $values)->assertAccepted();
            $this->actingAs($user)->putJson($url, $values)->assertAccepted();
            $rules = $domain->securityRules()->where('preset', $name)->orderBy('priority')->get();
            $this->assertEquals($conditions, $rules->pluck('conditions')->all(), $slug);
            $this->assertEquals([...$values, 'enabled' => true], $this->actingAs($user)->getJson("/api/domains/{$domain->id}/security/presets")->json("data.$name"), $slug);
        }
        $limit = $domain->securityRules()->where('preset', 'sign_in_limit')->firstOrFail()->rate_limit;
        $this->assertSame([10, 60, 900, 'client_ip'], [$limit['threshold'], $limit['period_seconds'], $limit['duration_seconds'], $limit['key']]);

        foreach (array_keys($cases) as $slug) {
            $this->actingAs($user)->deleteJson("/api/domains/{$domain->id}/security/presets/$slug")->assertAccepted();
        }
        $this->assertSame(0, $domain->securityRules()->count());
    }

    public function test_common_presets_refuse_values_that_would_not_work(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $url = "/api/domains/{$domain->id}/security/presets";
        foreach ([
            ['probe-paths', ['paths' => ['.env'], 'action' => 'block'], 'paths'], ['probe-paths', ['paths' => [], 'action' => 'block'], 'paths'],
            ['probe-paths', ['paths' => array_map(fn (int $i): string => "/p$i", range(1, 21)), 'action' => 'block'], 'paths'], ['probe-paths', ['paths' => ['/x'], 'action' => 'allow'], 'action'],
            ['private-paths', ['paths' => ['/admin'], 'addresses' => [], 'action' => 'block'], 'addresses'], ['private-paths', ['paths' => ['/admin'], 'addresses' => ['office'], 'action' => 'block'], 'addresses'],
            ['countries', ['mode' => 'allow', 'countries' => ['XX1'], 'action' => 'block'], 'countries.0'], ['countries', ['countries' => ['SG'], 'action' => 'block'], 'mode'],
            ['sign-in-limit', ['paths' => ['/login'], 'requests' => 0, 'block_minutes' => 5, 'action' => 'block'], 'requests'], ['request-limit', ['path' => 'api', 'requests' => 5, 'block_minutes' => 5, 'action' => 'block'], 'path'],
        ] as [$slug, $values, $field]) {
            $this->actingAs($user)->putJson("$url/$slug", $values)->assertUnprocessable()->assertJsonValidationErrors($field);
        }
        $this->assertSame(0, $domain->securityRules()->count());
        $this->actingAs($user)->putJson("$url/unknown", ['action' => 'block'])->assertNotFound();
        $this->actingAs(User::factory()->create())->putJson("$url/probe-paths", ['paths' => ['/.env'], 'action' => 'block'])->assertNotFound();
    }

    public function test_a_preset_cannot_pass_the_rate_limit_rule_limit(): void
    {
        config(['security.maximum_rate_limit_rules' => 1]);
        Queue::fake();
        [$user, $domain] = $this->ownedDomain();
        $url = "/api/domains/{$domain->id}/security/presets";
        $limit = ['requests' => 10, 'block_minutes' => 5, 'action' => 'block'];
        $this->actingAs($user)->putJson("$url/sign-in-limit", ['paths' => ['/login'], ...$limit])->assertAccepted();
        $this->actingAs($user)->putJson("$url/sign-in-limit", ['paths' => ['/signin'], ...$limit])->assertAccepted();
        $this->actingAs($user)->putJson("$url/request-limit", ['path' => '/', ...$limit])->assertConflict();
        $this->assertSame(1, $domain->securityRules()->count());
    }
}
