<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

/**
 * A new installation starts with the optional features on that wait for somebody to use them, or that have no real drawback. An installation that already
 * has users keeps every stored choice, so an upgrade turns nothing on.
 */
return new class extends Migration
{
    private const SWITCHES = [
        'certificates' => ['acme_ari_enabled'], 'crawlers' => ['enabled'], 'dns_records' => ['wildcard_records'],
        'internet' => ['enabled', 'public_sources'], 'investigate' => ['outside_lookups'], 'load_balancing' => ['enabled'],
        'log_push' => ['domain_user_log_push', 'otlp_export'], 'notifications' => ['domain_user_channels'], 'origin_monitoring' => ['enabled', 'manual_tests_when_off'],
        'protection' => ['export_audit_entries'], 'proxy_defaults' => ['redirect_https'], 'public_headers' => ['show_pop_location'], 'threat_lists' => ['tor_exits'], 'virtual_patches' => ['enabled'],
    ];

    public function up(): void
    {
        if (DB::table('users')->exists()) {
            return;
        }
        foreach (self::SWITCHES as $group => $switches) {
            $values = json_decode((string) DB::table('system_settings')->where('group', $group)->value('values'), true, 16, JSON_THROW_ON_ERROR);
            DB::table('system_settings')->where('group', $group)->update([
                'values' => json_encode([...$values, ...array_fill_keys($switches, true)], JSON_THROW_ON_ERROR), 'updated_at' => now(),
            ]);
        }
    }

    public function down(): void
    {
        // The stored choices are valid for the earlier release too, and an administrator may have made them since.
    }
};
