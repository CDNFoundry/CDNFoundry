<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

/** Expand step: a new settings group for the Investigate page. It is off until an administrator turns it on. */
return new class extends Migration
{
    public function up(): void
    {
        // A new installation starts with the page on: it only reads. An upgrade adds it switched off, for the administrator to decide.
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'investigate', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['enabled' => ! DB::table('users')->exists(), 'searches_per_minute' => 20, 'outside_lookups' => false, 'lookups_per_minute' => 5], JSON_THROW_ON_ERROR),
        ]);
    }

    public function down(): void
    {
        DB::table('system_settings')->where('group', 'investigate')->delete();
    }
};
