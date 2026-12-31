<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step for verified crawlers: the last valid address list of each crawler, the platform setting (off), and a domain's
 * own choice (null means off).
 */
return new class extends Migration
{
    public function up(): void
    {
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'crawlers', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['enabled' => false, 'stale_after_days' => 7], JSON_THROW_ON_ERROR),
        ]);

        Schema::create('crawler_ranges', function (Blueprint $table): void {
            $table->string('crawler', 40)->primary();
            $table->{DB::getDriverName() === 'pgsql' ? 'jsonb' : 'json'}('prefixes')->nullable();
            $table->unsignedInteger('prefix_count')->default(0);
            $table->timestampTz('fetched_at')->nullable();
            $table->timestampTz('changed_at')->nullable();
            $table->timestampTz('attempted_at')->nullable();
            $table->string('failure', 40)->nullable();
        });

        Schema::table('domains', function (Blueprint $table): void {
            $table->{DB::getDriverName() === 'pgsql' ? 'jsonb' : 'json'}('crawlers')->nullable();
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE domains ADD CONSTRAINT domains_crawlers_object CHECK (crawlers IS NULL OR jsonb_typeof(crawlers) = 'object')");
            DB::statement("ALTER TABLE crawler_ranges ADD CONSTRAINT crawler_ranges_prefixes_array CHECK (prefixes IS NULL OR jsonb_typeof(prefixes) = 'array')");
        }
    }

    public function down(): void
    {
        Schema::table('domains', function (Blueprint $table): void {
            if (DB::getDriverName() === 'pgsql') {
                DB::statement('ALTER TABLE domains DROP CONSTRAINT IF EXISTS domains_crawlers_object');
            }
            $table->dropColumn('crawlers');
        });
        Schema::dropIfExists('crawler_ranges');
        DB::table('system_settings')->where('group', 'crawlers')->delete();
    }
};
