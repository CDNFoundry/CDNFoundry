<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

return new class extends Migration
{
    /** Expand step: the DNS record switches. Wildcard records start off. */
    public function up(): void
    {
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'dns_records', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['wildcard_records' => false], JSON_THROW_ON_ERROR),
        ]);
    }

    public function down(): void
    {
        DB::table('system_settings')->where('group', 'dns_records')->delete();
    }
};
