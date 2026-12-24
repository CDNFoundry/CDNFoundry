<?php

namespace Tests\Feature;

use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;
use App\Models\Operation;
use App\Models\User;
use App\Support\PlatformSettings;
use App\Support\SecurityConfig;
use App\Support\ThreatLists\ListedNetworks;
use App\Support\ThreatLists\ThreatLists;
use Illuminate\Http\Client\Factory;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

class ListedNetworksTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        config(['threat_lists.sources.spamhaus_drop.minimum' => 1]);
    }

    public function test_it_is_off_for_the_platform_and_for_every_domain(): void
    {
        [$user, $domain] = $this->owner();

        $this->assertFalse(ListedNetworks::enabled());
        $this->assertSame(['schema_version' => 1, 'lists' => []], ListedNetworks::document());
        $this->assertArrayNotHasKey('listed_networks', SecurityConfig::compile($domain));
        $this->actingAs($user)->putJson($this->url($domain), ['action' => 'block'])->assertConflict()->assertJsonPath('code', 'listed_networks_unavailable');
        $this->assertNull($domain->refresh()->listed_networks);
    }

    public function test_the_switch_alone_does_nothing_without_a_list_that_may_be_acted_on(): void
    {
        $this->settings(['edge_actions' => true, 'tor_exits' => true, 'phishing_database' => true]);

        $this->assertFalse(ListedNetworks::enabled());
        $this->assertSame(['spamhaus_drop'], array_keys(ListedNetworks::sources()));
    }

    public function test_a_domain_starts_with_log_and_its_choice_is_one_signed_revision(): void
    {
        [$user, $domain] = $this->owner();
        $this->settings(['edge_actions' => true, 'spamhaus_drop' => true]);
        $revision = $domain->revision;

        $operation = $this->actingAs($user)->putJson($this->url($domain), [])->assertAccepted()->json('data.operation_id');
        $this->assertNotNull(Operation::query()->find($operation));
        $this->assertSame(['action' => 'log'], $domain->refresh()->listed_networks);
        $this->assertSame($revision + 1, $domain->revision);
        $this->assertSame(['action' => 'log'], SecurityConfig::compile($domain)['listed_networks']);
        $this->assertDatabaseHas('audit_logs', ['action' => 'security.listed_networks_updated']);

        $this->putJson($this->url($domain), ['action' => 'drop'])->assertUnprocessable()->assertJsonValidationErrors('action');
        $this->deleteJson($this->url($domain))->assertAccepted();
        $this->assertNull($domain->refresh()->listed_networks);
    }

    public function test_only_people_with_the_domain_can_read_or_change_it(): void
    {
        [, $domain] = $this->owner();
        $this->settings(['edge_actions' => true, 'spamhaus_drop' => true]);
        $this->actingAs(User::factory()->create());

        $this->getJson($this->url($domain))->assertNotFound();
        $this->putJson($this->url($domain), ['action' => 'log'])->assertNotFound();
    }

    public function test_the_document_holds_the_active_version_and_never_the_platform_or_a_crawler(): void
    {
        $this->settings(['edge_actions' => true, 'spamhaus_drop' => true]);
        $this->download(['45.0.0.0/23', '46.0.0.0/16', '47.0.0.0/16', '48.0.0.0/24'], ['2001:678:254::/48']);
        app(PlatformSettings::class)->update('origin_safety', ['blocked_origin_addresses' => ['46.0.9.9']]);
        DB::table('crawler_ranges')->insert(['crawler' => 'examplebot', 'prefixes' => json_encode(['47.0.8.0/24']), 'prefix_count' => 1, 'fetched_at' => now()]);

        $list = ListedNetworks::document()['lists'][0];

        $this->assertSame('spamhaus_drop', $list['name']);
        // A network with a platform address or a crawler network in it is left out whole.
        $this->assertSame([ip2long('45.0.0.0'), ip2long('45.0.1.255'), ip2long('48.0.0.0'), ip2long('48.0.0.255')], $list['v4']);
        $this->assertCount(8, $list['v6']);
        $this->assertSame(now()->utc()->startOfDay()->addDays(4)->getTimestamp(), $list['expires_at']);
    }

    public function test_an_edge_address_takes_its_network_off_the_list(): void
    {
        $this->settings(['edge_actions' => true, 'spamhaus_drop' => true]);
        $pool = EdgePool::query()->first() ?? EdgePool::query()->create(['name' => 'listed-test']);
        $edge = Edge::query()->create(['name' => 'listed-edge', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true]);
        EdgePoolEndpoint::query()->create(['edge_pool_id' => $pool->id, 'edge_id' => $edge->id, 'ipv4' => '46.0.0.7']);
        $this->download(['46.0.0.0/24', '45.0.0.0/24']);

        $this->assertCount(2, ListedNetworks::document()['lists'][0]['v4']);
    }

    public function test_the_platform_switch_empties_the_document_at_once_and_a_failed_download_keeps_it(): void
    {
        $this->settings(['edge_actions' => true, 'spamhaus_drop' => true]);
        $this->download(['45.0.0.0/24']);
        $held = ListedNetworks::document();

        Http::swap(new Factory);
        Http::fake(['*spamhaus.org*' => Http::response('', 500)]);
        $this->assertFalse(ThreatLists::update('spamhaus_drop'));
        $this->assertSame($held, ListedNetworks::document());

        $this->settings(['edge_actions' => false]);
        $this->assertSame([], ListedNetworks::document()['lists']);
    }

    public function test_the_sheet_count_says_unavailable_when_clickhouse_is_down(): void
    {
        [$user, $domain] = $this->owner();
        $this->settings(['edge_actions' => true, 'spamhaus_drop' => true]);
        $domain->update(['listed_networks' => ['action' => 'log']]);
        Http::fake(fn () => Http::response('', 503));

        $this->actingAs($user)->getJson($this->url($domain))->assertOk()->assertJsonPath('data.recent_matches', null)->assertJsonPath('data.available', true);
    }

    public function test_an_edge_gets_the_document_only_with_its_identity(): void
    {
        $this->getJson('/edge/v1/listed-networks')->assertUnauthorized();
    }

    private function url(Domain $domain): string
    {
        return "/api/domains/{$domain->getKey()}/security/listed-networks";
    }

    /** @return array{0: User, 1: Domain} */
    private function owner(): array
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'listed.example', 'display_name' => 'listed.example', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user);

        return [$user, $domain->refresh()];
    }

    private function settings(array $values): void
    {
        app(PlatformSettings::class)->update('threat_lists', $values);
    }

    private function download(array $four, array $six = ['2001:678:254::/48']): void
    {
        $rows = fn (array $networks): string => implode("\n", [...array_map(fn (string $cidr): string => json_encode(['cidr' => $cidr]), $networks), '{"type":"metadata"}']);
        Http::fake(['*drop_v4.json' => Http::response($rows($four)), '*drop_v6.json' => Http::response($rows($six))]);
        $this->assertTrue(ThreatLists::update('spamhaus_drop'));
    }
}
