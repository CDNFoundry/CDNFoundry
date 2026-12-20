<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

/**
 * Where a PoP's agent last read the change log from, as its heartbeat reports it: a regional hub's edge ID,
 * `control`, or `unknown` for a value that names no hub. Both columns stay empty for an agent that does not report
 * a source, so an agent of an older version keeps working. The panel only reads them; Fleet owns the hub list.
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->string('change_log_source', 64)->nullable();
            $table->timestampTz('change_log_source_reported_at')->nullable();
            $table->index('change_log_source');
        });
    }

    public function down(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->dropIndex(['change_log_source']);
            $table->dropColumn(['change_log_source', 'change_log_source_reported_at']);
        });
    }
};
