<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step for sampled raw request rows. Null means every request is kept as a raw row, as before. A percentage keeps
 * errors, security events and that share of the other requests. The end time of the last sampling keeps screens saying that
 * rows are sampled while sampled rows may still be stored.
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::table('domains', function (Blueprint $table): void {
            $table->unsignedSmallInteger('raw_log_sample_percent')->nullable();
            $table->timestampTz('raw_log_sample_ended_at')->nullable();
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement('ALTER TABLE domains ADD CONSTRAINT domains_raw_log_sample_percent_check CHECK (raw_log_sample_percent IS NULL OR raw_log_sample_percent IN (1, 2, 4, 5, 10, 20, 25, 50))');
        }
    }

    public function down(): void
    {
        Schema::table('domains', function (Blueprint $table): void {
            $table->dropColumn(['raw_log_sample_percent', 'raw_log_sample_ended_at']);
        });
    }
};
