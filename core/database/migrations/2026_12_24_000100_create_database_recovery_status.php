<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

/**
 * One row in which the optional database recovery service records what it saw: the newest stored log and backup, and the
 * last trial restore. It is observation only, and empty while the feature is off.
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::create('database_recovery_status', function (Blueprint $table): void {
            $table->unsignedTinyInteger('id')->primary();
            $table->json('data');
            $table->timestampTz('updated_at');
        });
    }

    public function down(): void
    {
        Schema::dropIfExists('database_recovery_status');
    }
};
