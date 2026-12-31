<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/** Expand step: a domain's choice for visitors from a listed network (null means off) and the platform switch, which starts off. */
return new class extends Migration
{
    public function up(): void
    {
        Schema::table('domains', function (Blueprint $table): void {
            $table->{DB::getDriverName() === 'pgsql' ? 'jsonb' : 'json'}('listed_networks')->nullable();
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE domains ADD CONSTRAINT domains_listed_networks_object CHECK (listed_networks IS NULL OR jsonb_typeof(listed_networks) = 'object')");
        }
        $this->settings(fn (array $values): array => $values + ['edge_actions' => false]);
    }

    public function down(): void
    {
        Schema::table('domains', function (Blueprint $table): void {
            if (DB::getDriverName() === 'pgsql') {
                DB::statement('ALTER TABLE domains DROP CONSTRAINT IF EXISTS domains_listed_networks_object');
            }
            $table->dropColumn('listed_networks');
        });
        $this->settings(fn (array $values): array => array_diff_key($values, ['edge_actions' => null]));
    }

    private function settings(Closure $change): void
    {
        $row = DB::table('system_settings')->where('group', 'threat_lists')->first();
        if ($row === null) {
            return;
        }
        DB::table('system_settings')->where('group', 'threat_lists')->update([
            'values' => json_encode($change(json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR)), JSON_THROW_ON_ERROR),
            'revision' => $row->revision + 1, 'updated_at' => now(),
        ]);
    }
};
