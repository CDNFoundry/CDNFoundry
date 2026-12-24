<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step for origin load balancing: pools of origins per domain, a proxied record's choice of pools (null means the
 * record keeps using its own origin), and the platform switch (off). An existing origin and backup are not touched.
 */
return new class extends Migration
{
    public function up(): void
    {
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'load_balancing', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['enabled' => false], JSON_THROW_ON_ERROR),
        ]);
        $json = DB::getDriverName() === 'pgsql' ? 'jsonb' : 'json';

        Schema::create('origin_pools', function (Blueprint $table) use ($json): void {
            $table->id();
            $table->foreignId('domain_id')->constrained()->cascadeOnDelete();
            $table->string('name', 40);
            $table->string('steering', 16)->default('weighted');
            $table->{$json}('health_check')->nullable();
            $table->timestampsTz();
            $table->unique(['domain_id', 'name']);
        });
        Schema::create('origin_pool_origins', function (Blueprint $table) use ($json): void {
            $table->id();
            $table->foreignId('origin_pool_id')->constrained()->cascadeOnDelete();
            $table->unsignedSmallInteger('position');
            $table->unsignedSmallInteger('weight');
            $table->boolean('enabled')->default(true);
            $table->{$json}('endpoint');
            $table->unique(['origin_pool_id', 'position']);
        });
        Schema::table('dns_records', function (Blueprint $table) use ($json): void {
            $table->{$json}('load_balancing')->nullable();
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE origin_pools ADD CONSTRAINT origin_pools_steering CHECK (steering IN ('weighted', 'latency'))");
            DB::statement("ALTER TABLE origin_pools ADD CONSTRAINT origin_pools_health_check CHECK (health_check IS NULL OR jsonb_typeof(health_check) = 'object')");
            DB::statement('ALTER TABLE origin_pool_origins ADD CONSTRAINT origin_pool_origins_weight CHECK (weight BETWEEN 1 AND 100)');
            DB::statement("ALTER TABLE origin_pool_origins ADD CONSTRAINT origin_pool_origins_endpoint CHECK (jsonb_typeof(endpoint) = 'object')");
            DB::statement("ALTER TABLE dns_records ADD CONSTRAINT dns_records_load_balancing CHECK (load_balancing IS NULL OR (mode = 'proxied' AND jsonb_typeof(load_balancing) = 'object'))");
        }
    }

    public function down(): void
    {
        if (DB::getDriverName() === 'pgsql') {
            DB::statement('ALTER TABLE dns_records DROP CONSTRAINT IF EXISTS dns_records_load_balancing');
        }
        Schema::table('dns_records', fn (Blueprint $table) => $table->dropColumn('load_balancing'));
        Schema::dropIfExists('origin_pool_origins');
        Schema::dropIfExists('origin_pools');
        DB::table('system_settings')->where('group', 'load_balancing')->delete();
    }
};
