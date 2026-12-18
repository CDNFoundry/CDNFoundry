<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * A regional hub is an enrolled host that relays the change log. It has no cells and serves no traffic, so it is
 * kept in `edges` only for its identity and heartbeat, and `kind` tells the two apart. `change_log_verified_sequence`
 * is the last log sequence a host reported as verified (agents) or cached and verified (hubs).
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->string('kind', 8)->default('pop');
            $table->unsignedBigInteger('change_log_verified_sequence')->nullable();
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE edges ADD CONSTRAINT edges_kind_known CHECK (kind IN ('pop', 'hub'))");
        }
    }

    public function down(): void
    {
        if (DB::getDriverName() === 'pgsql') {
            DB::statement('ALTER TABLE edges DROP CONSTRAINT IF EXISTS edges_kind_known');
        }
        Schema::table('edges', function (Blueprint $table): void {
            $table->dropColumn(['kind', 'change_log_verified_sequence']);
        });
    }
};
