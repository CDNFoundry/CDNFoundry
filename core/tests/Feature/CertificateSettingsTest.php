<?php

namespace Tests\Feature;

use App\Enums\DomainLifecycleState;
use App\Jobs\EnsureManagedCertificates;
use App\Models\Domain;
use App\Models\SystemSetting;
use App\Models\TlsOrder;
use App\Models\User;
use App\Support\AcmeClient;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Str;
use RuntimeException;
use Tests\TestCase;

class CertificateSettingsTest extends TestCase
{
    use RefreshDatabase;

    public function test_the_defaults_are_the_values_the_environment_used_to_default_to(): void
    {
        // The test environment sets some of these, so start from a migration run with an empty environment.
        SystemSetting::query()->where('group', 'certificates')->delete();
        config(['platform.environment_seed' => []]);
        (require base_path('database/migrations/2026_12_18_000300_move_certificate_and_geoip_tunables_to_platform_settings.php'))->up();
        $this->addSpreadSettings();
        $values = (new PlatformSettings)->values('certificates');

        $this->assertSame([
            'acme_contact_email' => '', 'acme_order_budget_per_hour' => 20, 'acme_renew_before_days' => 30,
            'acme_challenge_lifetime_minutes' => 30, 'acme_dns_ttl' => 30, 'acme_initial_jitter_seconds' => 300,
            'tls_expiry_alert_days' => 14, 'acme_authorities' => ['primary'], 'acme_accounts_per_authority' => 1,
            'acme_ari_enabled' => false, 'acme_renewal_window_days' => 0, 'tls_shared_key_sealing' => false, 'tls_key_epoch_rotation_days' => 30,
        ], $values);
        $this->assertSame(48, app(PlatformSettings::class)->integer('telemetry', 'mmdb_stale_hours'));
    }

    public function test_values_are_validated_with_the_documented_ranges_and_audited(): void
    {
        $admin = User::factory()->admin()->create();
        $patch = fn (string $group, array $values) => $this->actingAs($admin)->withHeader('Idempotency-Key', (string) Str::uuid())
            ->patchJson("/api/admin/system/settings/{$group}", ['values' => $values]);

        $patch('certificates', ['acme_renew_before_days' => 6])->assertUnprocessable()->assertJsonValidationErrors(['acme_renew_before_days']);
        $patch('certificates', ['acme_renew_before_days' => 61])->assertUnprocessable();
        $patch('certificates', ['acme_order_budget_per_hour' => 0])->assertUnprocessable();
        $patch('certificates', ['acme_dns_ttl' => 301])->assertUnprocessable();
        $patch('certificates', ['acme_initial_jitter_seconds' => -1])->assertUnprocessable();
        $patch('certificates', ['acme_challenge_lifetime_minutes' => 4])->assertUnprocessable();
        $patch('certificates', ['tls_expiry_alert_days' => 61])->assertUnprocessable();
        $patch('certificates', ['acme_contact_email' => 'not-an-address'])->assertUnprocessable()->assertJsonValidationErrors(['acme_contact_email']);
        $patch('telemetry', ['mmdb_stale_hours' => 0])->assertUnprocessable()->assertJsonValidationErrors(['mmdb_stale_hours']);
        $patch('telemetry', ['mmdb_stale_hours' => 721])->assertUnprocessable();

        $patch('certificates', ['acme_contact_email' => 'cdn-operations@example.test', 'acme_renew_before_days' => 21])
            ->assertOk()->assertJsonPath('data.operation', null);
        $this->assertSame(21, app(PlatformSettings::class)->integer('certificates', 'acme_renew_before_days'));
        $this->assertDatabaseHas('audit_logs', ['action' => 'system_settings.updated', 'subject_id' => 'certificates']);

        $this->actingAs(User::factory()->create())->withHeader('Idempotency-Key', (string) Str::uuid())
            ->patchJson('/api/admin/system/settings/certificates', ['values' => ['acme_dns_ttl' => 60]])->assertForbidden();
    }

    public function test_the_migration_seeds_from_the_environment_and_falls_back_to_the_default_for_unusable_values(): void
    {
        SystemSetting::query()->where('group', 'certificates')->delete();
        SystemSetting::query()->where('group', 'telemetry')->get()->each(
            fn (SystemSetting $row) => $row->update(['values' => array_diff_key($row->values, ['mmdb_stale_hours' => true])]),
        );
        config(['platform.environment_seed' => [
            'acme_contact_email' => 'ops@example.test', 'acme_order_budget_per_hour' => '40', 'acme_renew_before_days' => '3',
            'acme_challenge_lifetime_minutes' => '45', 'acme_dns_ttl' => 'soon', 'acme_initial_jitter_seconds' => null,
            'tls_expiry_alert_days' => '21', 'mmdb_stale_hours' => '72',
        ]]);

        (require base_path('database/migrations/2026_12_18_000300_move_certificate_and_geoip_tunables_to_platform_settings.php'))->up();
        $this->addSpreadSettings();

        $settings = new PlatformSettings;
        $this->assertSame([
            'acme_contact_email' => 'ops@example.test', 'acme_order_budget_per_hour' => 40, 'acme_renew_before_days' => 30,
            'acme_challenge_lifetime_minutes' => 45, 'acme_dns_ttl' => 30, 'acme_initial_jitter_seconds' => 300,
            'tls_expiry_alert_days' => 21, 'acme_authorities' => ['primary'], 'acme_accounts_per_authority' => 1,
            'acme_ari_enabled' => false, 'acme_renewal_window_days' => 0, 'tls_shared_key_sealing' => false, 'tls_key_epoch_rotation_days' => 30,
        ], $settings->values('certificates'));
        $this->assertSame(72, $settings->integer('telemetry', 'mmdb_stale_hours'));
    }

    public function test_a_missing_row_answers_the_default_during_a_rolling_upgrade(): void
    {
        SystemSetting::query()->where('group', 'certificates')->delete();

        $this->assertSame(30, (new PlatformSettings)->valueOrDefault('certificates', 'acme_renew_before_days'));
    }

    public function test_the_acme_account_needs_the_contact_email_setting(): void
    {
        config(['services.acme.enabled' => true]);
        app(PlatformSettings::class)->update('certificates', ['acme_contact_email' => '']);
        $this->expectException(RuntimeException::class);
        $this->expectExceptionMessage('contact email');

        app(AcmeClient::class)->account();
    }

    public function test_renewal_window_and_first_order_spread_come_from_the_settings(): void
    {
        Queue::fake();
        $domain = Domain::query()->create([
            'name' => 'example.test', 'display_name' => 'Example', 'revision' => 1,
            'lifecycle_state' => DomainLifecycleState::Active, 'nameservers_verified_at' => now(),
        ]);
        $domain->dnsRecords()->create([
            'type' => 'A', 'name' => 'www.example.test', 'content' => '8.8.8.8', 'ttl' => 300, 'mode' => 'proxied',
            'origin' => ['host' => '8.8.8.8'], 'content_hash' => hash('sha256', 'www'),
        ]);
        app(PlatformSettings::class)->update('certificates', ['acme_initial_jitter_seconds' => 0]);
        (new EnsureManagedCertificates($domain->id))->handle();
        $this->assertLessThanOrEqual(1, abs(TlsOrder::query()->firstOrFail()->available_at->diffInSeconds(now())));

        // With the default spread a single new domain still orders at once; only behind waiting orders is it spread.
        TlsOrder::query()->delete();
        app(PlatformSettings::class)->update('certificates', ['acme_initial_jitter_seconds' => 3600]);
        (new EnsureManagedCertificates($domain->id))->handle();
        $this->assertLessThanOrEqual(1, abs(TlsOrder::query()->firstOrFail()->available_at->diffInSeconds(now())));
        TlsOrder::query()->delete();
        $busy = Domain::query()->create(['name' => 'busy.test', 'display_name' => 'Busy', 'revision' => 1, 'lifecycle_state' => DomainLifecycleState::Active, 'nameservers_verified_at' => now()]);
        foreach (range(1, 5) as $number) {
            TlsOrder::query()->create(['domain_id' => $busy->id, 'status' => 'pending', 'names' => ["h{$number}.busy.test"], 'names_hash' => hash('sha256', (string) $number), 'available_at' => now()]);
        }
        $delays = [];
        foreach (range(1, 5) as $attempt) {
            TlsOrder::query()->where('domain_id', $domain->id)->delete();
            (new EnsureManagedCertificates($domain->id))->handle();
            $delays[] = (int) abs(TlsOrder::query()->where('domain_id', $domain->id)->firstOrFail()->available_at->diffInSeconds(now()));
        }
        $this->assertGreaterThan(5, max($delays), 'an order behind others is spread over the hour');

        // A certificate 20 days from expiry is inside the 30-day default window, outside a 14-day one.
        TlsOrder::query()->delete();
        $domain->tlsCertificates()->create([
            'kind' => 'managed', 'status' => 'active', 'certificate_pem' => 'pem', 'chain_pem' => '',
            'private_key_ciphertext' => 'key', 'names' => ['example.test', '*.example.test'],
            'fingerprint_sha256' => str_repeat('a', 64), 'not_before' => now()->subDay(),
            'expires_at' => now()->addDays(20), 'activated_at' => now(),
        ]);
        app(PlatformSettings::class)->update('certificates', ['acme_renew_before_days' => 30]);
        (new EnsureManagedCertificates($domain->id))->handle();
        $this->assertSame(1, TlsOrder::query()->count(), 'inside the default window');

        TlsOrder::query()->delete();
        app(PlatformSettings::class)->update('certificates', ['acme_renew_before_days' => 14]);
        (new EnsureManagedCertificates($domain->id))->handle();
        $this->assertSame(0, TlsOrder::query()->count(), 'outside a 14-day window');
    }

    /** The settings the expand migration adds to the row the older migration just recreated. */
    private function addSpreadSettings(): void
    {
        $migration = require base_path('database/migrations/2026_12_19_000300_add_certificate_authority_spread_and_shared_key_sealing.php');
        $row = SystemSetting::query()->find('certificates');
        $reflection = new \ReflectionClassConstant($migration, 'SETTINGS');
        $row->update(['values' => $row->values + $reflection->getValue()]);
    }
}
