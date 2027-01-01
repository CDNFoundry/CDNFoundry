<?php

namespace Tests\Feature;

use App\Models\Domain;
use App\Models\User;
use App\Support\AccountLimits;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

class AccountLimitsTest extends TestCase
{
    use RefreshDatabase;

    private const ORIGIN = ['host' => '8.8.8.8', 'port' => 80, 'scheme' => 'http', 'host_header' => 'origin.example', 'verify_tls' => false,
        'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0];

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
    }

    public function test_the_defaults_keep_the_caps_that_were_fixed_in_code(): void
    {
        $this->assertSame(10000, AccountLimits::get('dns_records_per_domain'));
        $this->assertSame(1000, AccountLimits::get('security_rules_per_domain'));
        $this->assertSame(50, AccountLimits::get('request_rules_per_type'));
        $this->assertSame(20, AccountLimits::get('pending_domains_per_user'));
    }

    public function test_dns_record_limit_refuses_growth_but_keeps_editing_and_deleting(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $this->limit(['dns_records_per_domain' => 2]);
        $first = $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->a('one', '192.0.2.1'))->assertCreated()->json('data.id');
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->a('two', '192.0.2.2'))->assertCreated();

        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->a('three', '192.0.2.3'))
            ->assertStatus(409)->assertJsonPath('code', 'account_limit_reached')
            ->assertJsonPath('details.limit', 'dns_records_per_domain')->assertJsonPath('details.maximum', 2);
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records/bulk", ['actions' => [
            ['action' => 'create', 'record' => $this->a('three', '192.0.2.3')],
        ]])->assertStatus(409)->assertJsonPath('details.limit', 'dns_records_per_domain');
        $this->assertSame(2, $domain->dnsRecords()->count());

        // A domain already over a lowered limit keeps its records and can still change or remove them.
        $this->limit(['dns_records_per_domain' => 1]);
        $this->actingAs($user)->patchJson("/api/domains/{$domain->id}/dns/records/{$first}", ['ttl' => 600])->assertOk();
        $this->actingAs($user)->deleteJson("/api/domains/{$domain->id}/dns/records/{$first}")->assertNoContent();
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records/bulk", ['actions' => [
            ['action' => 'create', 'record' => $this->a('four', '192.0.2.4')],
        ]])->assertStatus(409);
    }

    public function test_proxied_record_limit_counts_only_proxied_records(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $this->limit(['proxied_records_per_domain' => 1]);
        $domain->dnsRecords()->create(['name' => 'www.example.com', 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'mode' => 'proxied', 'ttl' => 60, 'origin' => self::ORIGIN]);

        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->a('plain', '192.0.2.11'))->assertCreated();
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records/bulk", ['actions' => [
            ['action' => 'create', 'record' => $this->a('app', '192.0.2.12', proxied: true)],
        ]])->assertStatus(409)->assertJsonPath('details.limit', 'proxied_records_per_domain');
        $this->assertSame(1, $domain->dnsRecords()->where('mode', 'proxied')->count());
    }

    public function test_firewall_and_request_rule_limits_follow_the_setting(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $this->limit(['security_rules_per_domain' => 1, 'request_rules_per_type' => 1]);
        $rule = fn (string $value): array => ['conditions' => [['field' => 'path', 'operator' => 'starts_with', 'value' => $value]], 'action' => 'block', 'priority' => 10];

        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/security/rules", $rule('/one'))->assertCreated();
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/security/rules", $rule('/two'))
            ->assertStatus(409)->assertJsonPath('details.limit', 'security_rules_per_domain');
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/security/rules/import", ['rules' => [$rule('/two')]])
            ->assertStatus(409)->assertJsonPath('details.limit', 'security_rules_per_domain');
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/security/rules/import", ['rules' => [$rule('/two')], 'replace_existing' => true])->assertSuccessful();
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/security/rules/import", ['rules' => [$rule('/three'), $rule('/four')], 'replace_existing' => true])
            ->assertStatus(409);
        $this->assertSame(['/two'], $domain->securityRules()->get()->pluck('conditions.0.value')->all());

        $redirect = fn (string $from): array => ['type' => 'redirect', 'priority' => 100,
            'conditions' => [['field' => 'path', 'operator' => 'equals', 'value' => $from]],
            'action' => ['target' => 'url', 'url' => '/new', 'status_code' => 301, 'preserve_query' => false]];
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/request-rules", $redirect('/old'))->assertAccepted();
        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/request-rules", $redirect('/older'))
            ->assertStatus(409)->assertJsonPath('details.limit', 'request_rules_per_type');
    }

    public function test_domain_users_are_limited_and_administrators_are_not(): void
    {
        $user = User::factory()->create();
        $admin = User::factory()->admin()->create();
        $this->limit(['domains_per_user' => 1]);

        $this->actingAs($user)->postJson('/api/domains', ['name' => 'first.example'])->assertCreated();
        $this->actingAs($user)->postJson('/api/domains', ['name' => 'second.example'])
            ->assertStatus(409)->assertJsonPath('code', 'account_limit_reached')->assertJsonPath('details.limit', 'domains_per_user');
        $this->actingAs($admin)->postJson('/api/domains', ['name' => 'second.example'])->assertCreated();
        $this->actingAs($admin)->postJson('/api/domains', ['name' => 'third.example'])->assertCreated();

        $this->limit(['domains_per_user' => 10, 'pending_domains_per_user' => 1]);
        $this->actingAs($user)->postJson('/api/domains', ['name' => 'fourth.example'])
            ->assertStatus(409)->assertJsonPath('details.limit', 'pending_domains_per_user');
    }

    public function test_writes_to_one_domain_are_rate_limited_across_users_but_reads_and_admins_are_not(): void
    {
        [$user, $domain] = $this->ownedDomain();
        $colleague = User::factory()->create();
        $domain->users()->attach($colleague);
        $admin = User::factory()->admin()->create();
        [, $other] = $this->ownedDomain('example.net', $user);
        $this->limit(['domain_changes_per_minute' => 2]);

        $this->actingAs($user)->postJson("/api/domains/{$domain->id}/dns/records", $this->a('one', '192.0.2.1'))->assertCreated();
        $this->actingAs($colleague)->postJson("/api/domains/{$domain->id}/dns/records", $this->a('two', '192.0.2.2'))->assertCreated();
        $this->actingAs($colleague)->postJson("/api/domains/{$domain->id}/dns/records", $this->a('three', '192.0.2.3'))->assertTooManyRequests();
        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/dns/records")->assertOk();
        $this->actingAs($user)->postJson("/api/domains/{$other->id}/dns/records", $this->a('one', '192.0.2.1', zone: 'example.net'))->assertCreated();
        $this->actingAs($admin)->postJson("/api/domains/{$domain->id}/dns/records", $this->a('three', '192.0.2.3'))->assertCreated();
    }

    public function test_the_limits_are_part_of_the_platform_settings(): void
    {
        $admin = User::factory()->admin()->create();
        $group = collect($this->actingAs($admin)->getJson('/api/admin/system/settings')->assertOk()->json('data'))->firstWhere('group', 'account_limits');

        $this->assertSame(['domains_per_user', 'pending_domains_per_user', 'dns_records_per_domain', 'proxied_records_per_domain',
            'security_rules_per_domain', 'domain_requests_per_second', 'request_rules_per_type', 'domain_changes_per_minute'], array_column($group['fields'], 'key'));
        $this->actingAs($admin)->patchJson('/api/admin/system/settings/account_limits', ['values' => ['request_rules_per_type' => 51]])
            ->assertUnprocessable();
    }

    private function limit(array $values): void
    {
        app(PlatformSettings::class)->update('account_limits', $values);
        app()->forgetInstance(PlatformSettings::class);
    }

    private function a(string $name, string $content, bool $proxied = false, string $zone = 'example.com'): array
    {
        return ['type' => 'A', 'name' => $name, 'content' => $content, 'ttl' => 300]
            + ($proxied ? ['mode' => 'proxied', 'origin' => self::ORIGIN] : []);
    }

    private function ownedDomain(string $name = 'example.com', ?User $user = null): array
    {
        $user ??= User::factory()->create();
        $domain = Domain::query()->create(['name' => $name, 'display_name' => $name, 'lifecycle_state' => 'active', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user);

        return [$user, $domain];
    }
}
