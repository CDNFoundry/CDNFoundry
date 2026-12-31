<?php

namespace Tests\Feature;

use App\Filament\Admin\Pages\PlatformSettings as PlatformSettingsPage;
use App\Filament\Domain\Resources\Domains\Pages\ViewDomain;
use App\Jobs\ReconcileEdgeDomain;
use App\Jobs\RefreshCrawlerRanges;
use App\Models\CrawlerRange;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\User;
use App\Support\ArtifactSigner;
use App\Support\Crawlers\CrawlerListDownload;
use App\Support\Crawlers\CrawlerListRejected;
use App\Support\Crawlers\CrawlerRanges;
use App\Support\EdgeCertificateAuthority;
use App\Support\PlatformSettings;
use App\Support\SecurityConfig;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Carbon;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Tests\TestCase;

class VerifiedCrawlersTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        // One crawler of each group, at addresses that are not an operator's.
        config(['crawlers.crawlers' => [
            'examplebot' => ['label' => 'ExampleBot', 'operator' => 'Example', 'group' => 'search', 'agent' => 'examplebot', 'url' => 'https://example.com/examplebot.json', 'complete' => false],
            'exampleai' => ['label' => 'ExampleAI', 'operator' => 'Example', 'group' => 'ai', 'agent' => 'exampleai', 'url' => 'https://example.com/exampleai.json', 'complete' => false],
        ]]);
    }

    private function turnOn(): void
    {
        app(PlatformSettings::class)->update('crawlers', ['enabled' => true], User::factory()->admin()->create());
    }

    private function ownedDomain(): array
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'bots.example', 'display_name' => 'bots.example', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user->id);

        return [$user, $domain];
    }

    private static function file(string ...$prefixes): string
    {
        return json_encode(['creationTime' => '2026-01-01T00:00:00', 'prefixes' => array_map(
            fn (string $prefix): array => [str_contains($prefix, ':') ? 'ipv6Prefix' : 'ipv4Prefix' => $prefix], $prefixes)]);
    }

    public function test_no_domain_can_use_it_while_the_platform_switch_is_off(): void
    {
        $this->turnOff('crawlers.enabled');
        Queue::fake();
        Http::fake();
        [$user, $domain] = $this->ownedDomain();

        $this->assertFalse(app(CrawlerRanges::class)->enabled());
        $this->assertSame([], app(CrawlerRanges::class)->document()['crawlers']);
        $this->assertArrayNotHasKey('crawlers', SecurityConfig::compile($domain));
        $this->actingAs($user)->getJson("/api/domains/{$domain->id}/security/crawlers")->assertOk()
            ->assertJsonPath('data.crawlers', null)->assertJsonPath('data.available', false)->assertJsonPath('data.false_crawler_actions', []);
        $this->actingAs($user)->putJson("/api/domains/{$domain->id}/security/crawlers", ['search' => true, 'ai' => false])
            ->assertStatus(409)->assertJsonPath('code', 'crawlers_unavailable');
        $this->artisan('cdnf:crawlers:refresh')->assertSuccessful();
        Queue::assertNothingPushed();
        Http::assertNothingSent();
    }

    public function test_turning_the_platform_switch_on_queues_the_download_and_only_an_administrator_can(): void
    {
        $this->turnOff('crawlers.enabled');
        Queue::fake();
        [$user] = $this->ownedDomain();

        $this->actingAs($user)->patchJson('/api/admin/system/settings/crawlers', ['values' => ['enabled' => true]])->assertForbidden();
        $this->actingAs($user)->getJson('/api/admin/crawlers')->assertForbidden();
        $this->actingAs($user)->postJson('/api/admin/crawlers/refresh')->assertForbidden();
        $admin = User::factory()->admin()->create();
        $this->actingAs($admin)->postJson('/api/admin/crawlers/refresh')->assertStatus(409);
        $this->actingAs($admin)->patchJson('/api/admin/system/settings/crawlers', ['values' => ['stale_after_days' => 31]])->assertUnprocessable();
        $this->actingAs($admin)->patchJson('/api/admin/system/settings/crawlers', ['values' => ['enabled' => true]])->assertSuccessful();
        Queue::assertPushed(RefreshCrawlerRanges::class, 1);
        $this->actingAs($admin)->postJson('/api/admin/crawlers/refresh', ['accept_size_change' => ['unknown']])->assertUnprocessable();
        $id = $this->actingAs($admin)->postJson('/api/admin/crawlers/refresh', ['accept_size_change' => ['examplebot']])->assertStatus(202)->json('data.operation_id');
        $this->actingAs($admin)->postJson('/api/admin/crawlers/refresh', ['accept_size_change' => ['examplebot']])->assertJsonPath('data.operation_id', $id);
        Queue::assertPushed(RefreshCrawlerRanges::class, fn (RefreshCrawlerRanges $job): bool => $job->accept === ['examplebot'] && $job->queue === 'bulk_maintenance');
        $this->assertDatabaseHas('audit_logs', ['action' => 'crawler_ranges.refresh_requested']);
        Http::fake(['*' => Http::response('unavailable', 503)]);
        app()->call([new RefreshCrawlerRanges(['examplebot']), 'handle']);
        $this->actingAs($admin)->getJson("/api/operations/{$id}")->assertOk()->assertJsonPath('data.status', 'failed');
        $this->actingAs($admin)->getJson('/api/admin/crawlers')->assertOk()->assertJsonPath('data.crawlers.0.crawler', 'examplebot')->assertJsonPath('data.crawlers.0.current', false);
    }

    public function test_a_domain_owner_chooses_the_groups_and_the_choice_is_one_revision(): void
    {
        Queue::fake();
        $this->turnOn();
        [$user, $domain] = $this->ownedDomain();
        $url = "/api/domains/{$domain->id}/security/crawlers";

        $this->actingAs(User::factory()->create())->putJson($url, ['search' => true, 'ai' => false])->assertNotFound();
        $this->actingAs($user)->putJson($url, ['search' => true])->assertUnprocessable()->assertJsonValidationErrors('ai');
        $this->actingAs($user)->putJson($url, ['search' => false, 'ai' => false])->assertUnprocessable();
        // No list of this test catalog is complete, so there is nothing a false crawler could be challenged or blocked by.
        foreach (['challenge', 'block', 'deny'] as $action) {
            $this->actingAs($user)->putJson($url, ['search' => true, 'ai' => false, 'false_action' => $action])->assertUnprocessable()->assertJsonValidationErrors('false_action');
        }
        $this->assertNull($domain->refresh()->crawlers);

        $this->actingAs($user)->putJson($url, ['search' => true, 'ai' => false])->assertAccepted();
        $domain->refresh();
        $this->assertSame(2, $domain->revision);
        $this->assertSame(['search' => true, 'ai' => false, 'false_action' => 'log'], SecurityConfig::compile($domain)['crawlers']);
        $this->assertDatabaseHas('audit_logs', ['action' => 'security.crawlers_updated']);
        Queue::assertPushed(ReconcileEdgeDomain::class);

        config(['crawlers.crawlers.examplebot.complete' => true]);
        $this->actingAs($user)->putJson($url, ['search' => false, 'ai' => false, 'false_action' => 'block'])->assertAccepted();
        $this->actingAs($user)->deleteJson($url)->assertAccepted();
        $this->assertNull($domain->refresh()->crawlers);
    }

    public function test_hostile_and_truncated_files_are_refused_with_a_reason(): void
    {
        $download = app(CrawlerListDownload::class);
        $refused = [
            'malformed' => ['', 'not json', '{"prefixes":"x"}', substr(self::file('93.184.0.0/24'), 0, 40), '{"prefixes":[{"ipv4Prefix":"2a00:1450::/32"}]}', '{"prefixes":[{"ipv4Prefix":"999.1.1.1/8"}]}', '{"prefixes":[{"ipv4Prefix":"93.184.0.0/24","ipv6Prefix":"2a00:1450::/32"}]}'],
            'empty' => ['{"prefixes":[]}'],
            'unsafe_network' => [self::file('10.0.0.0/24'), self::file('93.184.0.0/24', '127.0.0.1/32'), self::file('192.168.0.0/16'), self::file('fd00::/32'), self::file('2001:db8::/48'), self::file('203.0.113.0/24')],
            'too_broad' => [self::file('0.0.0.0/0'), self::file('93.0.0.0/8'), self::file('2a00::/12')],
            'too_many' => [self::file(...array_map(fn (int $index): string => '93.'.intdiv($index, 256).'.'.($index % 256).'.1/32', range(0, 5000)))],
        ];
        foreach ($refused as $reason => $bodies) {
            foreach ($bodies as $body) {
                try {
                    $download->parse($body);
                    $this->fail("accepted: $body");
                } catch (CrawlerListRejected $rejected) {
                    $this->assertSame($reason, $rejected->reason, substr($body, 0, 200));
                }
            }
        }
        $this->assertSame(['2a00:1450::/32', '93.184.0.0/24'], $download->parse(self::file('93.184.0.9/24', '2A00:1450::/32', '93.184.0.0/24')));
    }

    public function test_a_failed_or_suspicious_download_keeps_the_last_valid_list(): void
    {
        $this->turnOn();
        $good = self::file(...array_map(fn (int $index): string => "93.184.$index.0/24", range(0, 19)));
        Http::fakeSequence('https://example.com/examplebot.json')
            ->push($good)->push('', 500)->push('<html>', 200)->push(str_repeat(' ', 1048577))->push('', 302, ['Location' => 'https://example.org/'])
            ->push(self::file('93.184.0.0/24'))->push(self::file('93.184.0.0/24'));
        Http::fake(['https://example.com/exampleai.json' => Http::response(self::file('2a00:1450::/32'))]);
        $ranges = app(CrawlerRanges::class);

        $this->assertSame(['examplebot' => null, 'exampleai' => null], $ranges->refresh());
        $held = CrawlerRange::query()->findOrFail('examplebot')->prefixes;
        foreach (['http_status', 'malformed', 'too_large', 'http_status', 'size_change'] as $reason) {
            $this->assertSame($reason, $ranges->refresh()['examplebot']);
            $row = CrawlerRange::query()->findOrFail('examplebot');
            $this->assertSame($held, $row->prefixes);
            $this->assertSame($reason, $row->failure);
        }
        // A person who checked the change accepts it.
        $this->assertNull($ranges->refresh(['examplebot'])['examplebot']);
        $this->assertSame(1, CrawlerRange::query()->findOrFail('examplebot')->prefix_count);
    }

    public function test_the_data_set_carries_compiled_ranges_and_the_day_a_stale_list_stops_marking(): void
    {
        Http::fake(fn () => Http::response(self::file('93.184.0.0/24', '2a00:1450::/32')));
        $this->turnOn();
        $this->travelTo('2026-12-24 15:30:00 UTC');
        app(CrawlerRanges::class)->refresh();
        $document = app(CrawlerRanges::class)->document();

        $this->assertSame(['examplebot', 'exampleai'], array_column($document['crawlers'], 'name'));
        $first = $document['crawlers'][0];
        $this->assertSame([1572339712, 1572339967], $first['v4']);
        $this->assertCount(8, $first['v6']);
        $this->assertFalse($first['complete']);
        $this->assertSame(strtotime('2026-12-31 00:00:00 UTC'), $first['current_until']);

        // Reading it again the same day changes nothing, so no edge has to recompile.
        $this->travelTo('2026-12-24 23:00:00 UTC');
        app(CrawlerRanges::class)->refresh();
        $this->assertSame($document, app(CrawlerRanges::class)->document());

        $this->travelTo('2027-01-02 00:00:00 UTC');
        $this->assertSame($first['current_until'], app(CrawlerRanges::class)->document()['crawlers'][0]['current_until']);
        $this->assertFalse(app(CrawlerRanges::class)->status()[0]['current']);
    }

    public function test_the_panel_and_the_edge_stop_trusting_a_list_at_the_same_second(): void
    {
        Http::fake(fn () => Http::response(self::file('93.184.0.0/24')));
        $this->turnOn();
        $this->travelTo('2026-12-24 15:30:00 UTC');
        app(CrawlerRanges::class)->refresh();
        $until = app(CrawlerRanges::class)->document()['crawlers'][0]['current_until'];

        foreach ([$until - 1 => true, $until => false, $until + 1 => false] as $second => $current) {
            $this->travelTo(Carbon::createFromTimestampUTC($second));
            $this->assertSame($current, app(CrawlerRanges::class)->status()[0]['current'], (string) ($second - $until));
        }
    }

    public function test_an_edge_receives_the_signed_set_and_an_unchanged_checksum_returns_nothing_more(): void
    {
        $this->getJson('/edge/v1/crawler-ranges')->assertUnauthorized();
        $headers = $this->enrolledHeaders();

        $response = $this->withHeaders($headers)->getJson('/edge/v1/crawler-ranges')->assertOk();
        $encoded = base64_decode($response->json('encoded_payload'), true);
        $this->assertSame(['crawlers' => [], 'schema_version' => 1], json_decode($encoded, true));
        $public = hex2bin(ArtifactSigner::publicKey());
        $this->assertTrue(sodium_crypto_sign_verify_detached(hex2bin($response->json('delivery_signature')),
            "crawler-ranges|{$response->json('checksum')}|0|{$response->json('expires_at')}", $public));
        $this->withHeaders($headers)->getJson('/edge/v1/crawler-ranges?checksum='.$response->json('checksum'))
            ->assertOk()->assertExactJson(['unchanged' => true, 'checksum' => $response->json('checksum')]);
    }

    public function test_the_shipped_catalog_calls_only_the_checked_lists_complete(): void
    {
        $catalog = require base_path('config/crawlers.php');

        $this->assertSame(['duckduckbot', 'duckassistbot'], array_keys(array_filter($catalog['crawlers'], fn (array $crawler): bool => $crawler['complete'])), 'Turning a flag on needs a new source check.');
        foreach ($catalog['crawlers'] as $name => $crawler) {
            $this->assertMatchesRegularExpression('/^[a-z][a-z0-9-]{0,39}$/', $name);
            $this->assertStringStartsWith('https://', $crawler['url']);
            $this->assertContains($crawler['group'], ['search', 'ai']);
        }
    }

    public function test_the_domain_page_offers_the_choice_only_after_the_administrator_and_the_settings_page_shows_the_lists(): void
    {
        $this->turnOff('crawlers.enabled');
        Queue::fake();
        [$user, $domain] = $this->ownedDomain();
        Filament::setCurrentPanel(Filament::getPanel('app'));
        $this->actingAs($user);

        Livewire::test(ViewDomain::class, ['record' => $domain->id])->assertDontSee('Verified crawlers')->assertDontSee('Not turned on')->assertActionHidden('crawlers');
        $this->turnOn();
        $this->actingAs($user);
        Livewire::test(ViewDomain::class, ['record' => $domain->id])->assertActionVisible('crawlers')
            ->callAction('crawlers', ['search' => false, 'ai' => false])->assertHasActionErrors(['search']);
        Livewire::test(ViewDomain::class, ['record' => $domain->id])
            ->callAction('crawlers', ['search' => true, 'ai' => true])->assertHasNoActionErrors()->assertNotified('Verified crawlers saved');
        $this->assertSame(['search' => true, 'ai' => true, 'false_action' => 'log'], $domain->refresh()->crawlers);
        Livewire::test(ViewDomain::class, ['record' => $domain->id])->assertSee('Search engines and AI crawlers')
            ->callAction(['crawlers', 'turnOff'])->assertNotified('Verified crawlers turned off');
        $this->assertNull($domain->refresh()->crawlers);

        Filament::setCurrentPanel(Filament::getPanel('admin'));
        $this->actingAs(User::factory()->admin()->create());
        Livewire::test(PlatformSettingsPage::class)->assertSee('Verify crawlers')->assertSee('ExampleBot: not read yet');
    }

    private function enrolledHeaders(): array
    {
        $edge = Edge::query()->create(['name' => 'crawler-edge', 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true, 'registered_at' => now()]);
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        openssl_csr_export(openssl_csr_new(['commonName' => $edge->id], $key, ['digest_alg' => 'sha256']), $csr);
        $signed = EdgeCertificateAuthority::sign($csr, $edge->id);
        $edge->update(['identity_certificate' => $signed['certificate'], 'identity_certificate_serial' => $signed['serial'], 'identity_certificate_expires_at' => $signed['expires_at']]);

        return ['X-Edge-Proxy-Secret' => config('edge.proxy_secret'), 'X-Edge-Certificate-Verify' => 'SUCCESS', 'X-Edge-Certificate-Serial' => $signed['serial'], 'X-Edge-Certificate-Pem' => rawurlencode($signed['certificate'])];
    }
}
