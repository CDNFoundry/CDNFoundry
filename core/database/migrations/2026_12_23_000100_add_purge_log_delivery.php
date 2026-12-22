<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step for the purge log. A purge row marked `delivered_by_log` is read by the hosts that follow the log
 * instead of being sent to them as one task each; every other purge is unchanged. A host records how far it applied
 * the log and when it last asked, and the optional `purge_log` settings group is added with its defaults, so a node
 * on the previous release, which does not know the group, ignores it.
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::table('cache_purges', function (Blueprint $table): void {
            $table->boolean('delivered_by_log')->default(false);
            $table->index(['delivered_by_log', 'sequence'], 'cache_purges_delivered_by_log_sequence_index');
        });
        Schema::table('edges', function (Blueprint $table): void {
            $table->unsignedBigInteger('purge_log_applied_sequence')->nullable();
            $table->timestampTz('purge_log_polled_at')->nullable();
        });
        // The highest sequence whose log rows were pruned. A reader behind it is told to drop everything it cached before it.
        Schema::create('purge_log_state', function (Blueprint $table): void {
            $table->unsignedSmallInteger('id')->primary();
            $table->unsignedBigInteger('pruned_sequence')->default(0);
        });
        DB::table('purge_log_state')->insert(['id' => 1, 'pruned_sequence' => 0]);
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'purge_log', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['enabled' => false, 'entries_per_response' => 1000], JSON_THROW_ON_ERROR),
        ]);
    }

    public function down(): void
    {
        DB::table('system_settings')->where('group', 'purge_log')->delete();
        Schema::dropIfExists('purge_log_state');
        Schema::table('edges', function (Blueprint $table): void {
            $table->dropColumn(['purge_log_applied_sequence', 'purge_log_polled_at']);
        });
        Schema::table('cache_purges', function (Blueprint $table): void {
            $table->dropIndex('cache_purges_delivered_by_log_sequence_index');
            $table->dropColumn('delivered_by_log');
        });
    }
};
