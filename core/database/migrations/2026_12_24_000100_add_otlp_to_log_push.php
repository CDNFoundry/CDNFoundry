<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

return new class extends Migration
{
    /** Expand step: the OTLP destination kind, the rows a receiver rejected, and the platform switch, which starts off. */
    public function up(): void
    {
        Schema::table('log_push_destinations', function (Blueprint $table): void {
            $table->unsignedBigInteger('rejected_rows')->default(0);
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement('alter table log_push_destinations drop constraint if exists log_push_destinations_kind_check');
            DB::statement("alter table log_push_destinations add constraint log_push_destinations_kind_check check (kind in ('https', 's3', 'otlp'))");
        }
        $this->settings(fn (array $values): array => $values + ['otlp_export' => false]);
    }

    public function down(): void
    {
        DB::table('log_push_destinations')->where('kind', 'otlp')->delete();
        if (DB::getDriverName() === 'pgsql') {
            DB::statement('alter table log_push_destinations drop constraint if exists log_push_destinations_kind_check');
            DB::statement("alter table log_push_destinations add constraint log_push_destinations_kind_check check (kind in ('https', 's3'))");
        }
        Schema::table('log_push_destinations', function (Blueprint $table): void {
            $table->dropColumn('rejected_rows');
        });
        $this->settings(fn (array $values): array => array_diff_key($values, ['otlp_export' => null]));
    }

    private function settings(Closure $change): void
    {
        $row = DB::table('system_settings')->where('group', 'log_push')->first();
        if ($row === null) {
            return;
        }
        DB::table('system_settings')->where('group', 'log_push')->update([
            'values' => json_encode($change(json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR)), JSON_THROW_ON_ERROR),
            'revision' => $row->revision + 1, 'updated_at' => now(),
        ]);
    }
};
