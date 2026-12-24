<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step: downloaded public lists and their settings, every source off. The entries are derived data: they can be
 * emptied and are rebuilt by the next download.
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::create('threat_list_sources', function (Blueprint $table): void {
            $table->string('source', 40)->primary();
            $table->unsignedBigInteger('version')->default(0);
            $table->char('sha256', 64)->nullable();
            $table->unsignedInteger('entry_count')->default(0);
            $table->timestampTz('checked_at')->nullable();
            $table->timestampTz('succeeded_at')->nullable();
            $table->timestampTz('source_updated_at')->nullable();
            $table->string('error_code', 40)->nullable();
            $table->string('error', 250)->nullable();
        });
        Schema::create('threat_list_entries', function (Blueprint $table): void {
            $table->id();
            $table->string('source', 40);
            $table->unsignedBigInteger('version');
            $table->char('lookup_key', 64);
            $table->string('value', 1024);
            // Only networks: family digit and 32 hexadecimal digits of the first and last address.
            $table->char('range_first', 33)->nullable();
            $table->char('range_last', 33)->nullable();
            $table->unique(['source', 'version', 'lookup_key']);
            $table->index(['source', 'version', 'range_first']);
        });
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'threat_lists', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['tor_exits' => false, 'spamhaus_drop' => false, 'phishing_database' => false, 'stale_after_hours' => 72], JSON_THROW_ON_ERROR),
        ]);
    }

    public function down(): void
    {
        DB::table('system_settings')->where('group', 'threat_lists')->delete();
        Schema::dropIfExists('threat_list_entries');
        Schema::dropIfExists('threat_list_sources');
    }
};
