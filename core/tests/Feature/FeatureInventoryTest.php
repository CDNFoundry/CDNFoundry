<?php

namespace Tests\Feature;

use App\Filament\Admin\Pages\OptionalFeatures;
use App\Models\Domain;
use App\Models\User;
use App\Support\CachePolicy;
use App\Support\FeatureInventory;
use App\Support\PlatformSettings;
use App\Support\SafeUploadData;
use App\Support\SecurityConfig;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Tests\TestCase;

class FeatureInventoryTest extends TestCase
{
    use RefreshDatabase;

    public function test_every_platform_switch_is_in_the_inventory(): void
    {
        $switches = collect(config('platform.groups'))->flatMap(fn (array $group, string $key): array => collect($group['fields'])
            ->filter(fn (array $field): bool => $field['type'] === 'boolean')->keys()->map(fn (string $field): string => "{$key}.{$field}")->all())->sort()->values()->all();

        $this->assertSame($switches, collect(FeatureInventory::platform(app(PlatformSettings::class)))->pluck('key')->sort()->values()->all());
    }

    public function test_only_a_passive_feature_or_a_known_exception_starts_on(): void
    {
        // Each exception is what a domain owner expects of a CDN, or keeps the behavior of earlier releases.
        $exceptions = ['domain_monitoring.nameserver_enforcement', 'protection.tokens_run_dangerous_actions', 'proxy_defaults.enabled', 'public_headers.enabled'];
        $on = collect(FeatureInventory::platform(app(PlatformSettings::class)))->where('default', 'On');

        $this->assertSame($exceptions, $on->where('effect', '!=', 'passive')->pluck('key')->sort()->values()->all());
        foreach (FeatureInventory::domain() as $feature) {
            $this->assertArrayHasKey($feature['effect'], FeatureInventory::EFFECTS);
        }
    }

    public function test_a_new_installation_stores_the_documented_defaults(): void
    {
        foreach (FeatureInventory::platform(app(PlatformSettings::class)) as $feature) {
            $this->assertSame($feature['default'], $feature['state'], $feature['key']);
        }
    }

    public function test_a_new_domain_has_the_documented_defaults(): void
    {
        $defaults = array_column(FeatureInventory::domain(), 'default', 'name');
        $domain = Domain::query()->create(['name' => 'new.test', 'display_name' => 'New', 'lifecycle_state' => 'active', 'revision' => 1])->refresh();

        $this->assertSame('On', $defaults['Cache']);
        $this->assertTrue(CachePolicy::normalize($domain->cache_settings)['enabled']);
        $this->assertNull(CachePolicy::normalize($domain->cache_settings)['origin_shield']);
        $this->assertSame('standard', ($domain->security_settings ?? SecurityConfig::defaults())['profile']);
        $this->assertSame('off', $domain->waf_profile);
        $this->assertFalse(SafeUploadData::enabled($domain));
        foreach (['security_alert', 'credential_check', 'sensitive_data_check', 'ai_protection', 'crawlers', 'listed_networks', 'virtual_patches', 'api_schema', 'jwt_validation', 'client_security', 'incident_expires_at'] as $column) {
            $this->assertNull($domain->{$column}, $column);
        }
        $this->assertFalse((bool) $domain->reputation_sharing);
        $this->assertSame([], array_diff(array_keys($defaults, 'On'), ['Cache']));
    }

    public function test_an_upgrade_adds_the_investigate_page_switched_off_and_keeps_a_stored_choice(): void
    {
        $migration = require database_path('migrations/2026_12_24_000100_add_investigate_setting.php');
        $enabled = fn (): bool => json_decode(DB::table('system_settings')->where('group', 'investigate')->value('values'), true)['enabled'];
        $this->assertTrue($enabled(), 'a new installation');

        User::factory()->admin()->create();
        $migration->up();
        $this->assertTrue($enabled(), 'running it again changes nothing');
        $migration->down();
        $migration->up();
        $this->assertFalse($enabled(), 'an installation that already has users');
    }

    public function test_administrators_read_the_inventory_and_domain_users_do_not(): void
    {
        $page = $this->actingAs(User::factory()->admin()->create())->get(OptionalFeatures::getUrl(panel: 'admin'))->assertOk()
            ->assertSee('Investigate is available')->assertSee('An upgrade keeps it off.')->assertSee('settings-origin-monitoring', escape: false);
        foreach (FeatureInventory::domain() as $feature) {
            $page->assertSee($feature['name']);
        }
        $this->actingAs(User::factory()->create())->get(OptionalFeatures::getUrl(panel: 'admin'))->assertForbidden();
    }

    public function test_the_reference_page_lists_every_feature_with_its_default(): void
    {
        $page = file_get_contents(is_dir('/docs') ? '/docs/reference/optional-features.md' : base_path('../docs/reference/optional-features.md'));
        foreach ([...FeatureInventory::platform(app(PlatformSettings::class)), ...FeatureInventory::domain()] as $feature) {
            $this->assertStringContainsString("| {$feature['name']} | ".FeatureInventory::EFFECTS[$feature['effect']]." | {$feature['default']} | {$feature['needs']} | {$feature['cost']} | {$feature['reason']} |", $page);
        }
    }
}
