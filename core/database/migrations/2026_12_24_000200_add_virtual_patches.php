<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/** Expand step for virtual patches: the platform switch (off) and a domain's own choice (null means off). */
return new class extends Migration
{
    public function up(): void
    {
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'virtual_patches', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['enabled' => false], JSON_THROW_ON_ERROR),
        ]);

        Schema::table('domains', function (Blueprint $table): void {
            $table->{DB::getDriverName() === 'pgsql' ? 'jsonb' : 'json'}('virtual_patches')->nullable();
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE domains ADD CONSTRAINT domains_virtual_patches_object CHECK (virtual_patches IS NULL OR jsonb_typeof(virtual_patches) = 'object')");
        }
    }

    public function down(): void
    {
        Schema::table('domains', function (Blueprint $table): void {
            if (DB::getDriverName() === 'pgsql') {
                DB::statement('ALTER TABLE domains DROP CONSTRAINT IF EXISTS domains_virtual_patches_object');
            }
            $table->dropColumn('virtual_patches');
        });
        DB::table('system_settings')->where('group', 'virtual_patches')->delete();
    }
};
