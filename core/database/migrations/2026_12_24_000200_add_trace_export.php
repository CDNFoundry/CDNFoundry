<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

return new class extends Migration
{
    /** Expand step: how a traces destination samples, and the platform switch and maximum, which start off and at 10 %. */
    public function up(): void
    {
        Schema::table('log_push_destinations', function (Blueprint $table): void {
            $table->unsignedTinyInteger('sample_percent')->nullable();
            $table->boolean('trust_visitor_traceparent')->default(false);
        });
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'tracing', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['enabled' => false, 'max_sample_percent' => 10]),
        ]);
    }

    public function down(): void
    {
        DB::table('system_settings')->where('group', 'tracing')->delete();
        DB::table('log_push_destinations')->whereNotNull('sample_percent')->delete();
        Schema::table('log_push_destinations', function (Blueprint $table): void {
            $table->dropColumn(['sample_percent', 'trust_visitor_traceparent']);
        });
    }
};
