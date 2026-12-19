<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * The durable plan of a batched recompile of every domain record into the change log: one run, and one row for each
 * chunk of domain ids. A run is resumable (a chunk that did not finish is dispatched again) and idempotent (a chunk
 * that is run twice appends nothing the second time). New tables only; nothing existing changes.
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::create('change_log_recompiles', function (Blueprint $table): void {
            $table->id();
            // The record format this run writes; a run is needed again only when the format is raised.
            $table->unsignedSmallInteger('record_format');
            $table->string('status', 16)->default('running');
            // True while the run is in flight and null after, so the unique index allows one run at a time.
            $table->boolean('active')->nullable()->unique();
            $table->unsignedSmallInteger('chunk_domains');
            $table->unsignedBigInteger('domains_total')->default(0);
            $table->unsignedBigInteger('domains_compiled')->default(0);
            $table->unsignedBigInteger('entries_appended')->default(0);
            $table->unsignedBigInteger('domains_skipped')->default(0);
            $table->unsignedBigInteger('domains_rejected')->default(0);
            $table->string('last_error', 500)->nullable();
            $table->timestamp('started_at');
            $table->timestamp('finished_at')->nullable();
            $table->timestamps();
            $table->index(['record_format', 'status']);
        });

        Schema::create('change_log_recompile_chunks', function (Blueprint $table): void {
            $table->id();
            $table->foreignId('recompile_id')->constrained('change_log_recompiles')->cascadeOnDelete();
            $table->unsignedBigInteger('first_domain_id');
            $table->unsignedBigInteger('last_domain_id');
            $table->string('status', 16)->default('pending');
            $table->unsignedSmallInteger('attempts')->default(0);
            $table->unsignedInteger('domains_compiled')->default(0);
            $table->unsignedInteger('entries_appended')->default(0);
            $table->unsignedInteger('domains_skipped')->default(0);
            $table->unsignedInteger('domains_rejected')->default(0);
            // Where the chunk's time went: compiling its domains, and appending them (which includes waiting for the log's single writer).
            $table->unsignedInteger('compile_milliseconds')->default(0);
            $table->unsignedInteger('append_milliseconds')->default(0);
            // How long the log's single writer lock was held for the chunk, commit included.
            $table->unsignedInteger('lock_milliseconds')->default(0);
            $table->string('last_error', 500)->nullable();
            $table->timestamp('finished_at')->nullable();
            $table->timestamps();
            $table->unique(['recompile_id', 'first_domain_id']);
            $table->index(['recompile_id', 'status']);
        });

        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE change_log_recompiles ADD CONSTRAINT change_log_recompiles_status CHECK (status IN ('running', 'completed', 'failed'))");
            DB::statement("ALTER TABLE change_log_recompiles ADD CONSTRAINT change_log_recompiles_active_means_running CHECK ((active IS TRUE) = (status = 'running'))");
            DB::statement('ALTER TABLE change_log_recompiles ADD CONSTRAINT change_log_recompiles_chunk_domains CHECK (chunk_domains BETWEEN 1 AND 5000)');
            DB::statement("ALTER TABLE change_log_recompile_chunks ADD CONSTRAINT change_log_recompile_chunks_status CHECK (status IN ('pending', 'running', 'completed', 'failed'))");
            DB::statement('ALTER TABLE change_log_recompile_chunks ADD CONSTRAINT change_log_recompile_chunks_range CHECK (first_domain_id <= last_domain_id)');
        }
    }

    public function down(): void
    {
        Schema::dropIfExists('change_log_recompile_chunks');
        Schema::dropIfExists('change_log_recompiles');
    }
};
