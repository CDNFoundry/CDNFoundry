<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

/**
 * Expand step: a new settings group, so a node still running the previous release, which does not know the group,
 * ignores the row. Existing rows are untouched.
 */
return new class extends Migration
{
    public function up(): void
    {
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'change_log', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['recompile_chunk_domains' => 1000], JSON_THROW_ON_ERROR),
        ]);
    }

    public function down(): void
    {
        DB::table('system_settings')->where('group', 'change_log')->delete();
    }
};
