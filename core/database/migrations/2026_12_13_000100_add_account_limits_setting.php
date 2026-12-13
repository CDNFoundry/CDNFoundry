<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

return new class extends Migration
{
    /** Expand step: the account limits start at the caps that were fixed in code, plus the new ones at generous defaults. */
    public function up(): void
    {
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'account_limits', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode([
                'domains_per_user' => 100, 'pending_domains_per_user' => 20, 'dns_records_per_domain' => 10000,
                'proxied_records_per_domain' => 1000, 'security_rules_per_domain' => 1000, 'request_rules_per_type' => 50,
                'domain_changes_per_minute' => 120,
            ], JSON_THROW_ON_ERROR),
        ]);
    }

    public function down(): void
    {
        DB::table('system_settings')->where('group', 'account_limits')->delete();
    }
};
