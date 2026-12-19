<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

/**
 * The last change log sequence an agent applied to the runtime store its cells read. It stays empty for a host
 * whose store is not filled from the log, and it never exceeds `change_log_verified_sequence`.
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->unsignedBigInteger('change_log_applied_sequence')->nullable();
        });
    }

    public function down(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->dropColumn('change_log_applied_sequence');
        });
    }
};
