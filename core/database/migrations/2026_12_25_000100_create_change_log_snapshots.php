<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step: a table for signed full snapshots of the change log, two settings that start off, and the indexes
 * that finding an unused object needs. A node on the previous release ignores all of them.
 */
return new class extends Migration
{
    private const SETTINGS = ['snapshots_enabled' => false, 'retention_enabled' => false];

    public function up(): void
    {
        Schema::create('change_log_snapshots', function (Blueprint $table): void {
            $table->id();
            // The last sequence of the published segment the snapshot stands for.
            $table->unsignedBigInteger('sequence')->unique();
            $table->char('segment_digest', 64);
            $table->unsignedBigInteger('entry_count');
            $table->char('digest', 64);
            $table->text('document');
            $table->char('signature', 128);
            $table->timestamp('created_at');
            $table->timestamp('published_at')->nullable()->index();
            // Set when the object store is written again from scratch: every object the snapshot names is uploaded with it.
            $table->boolean('write_objects')->default(false);
        });
        Schema::table('change_log', function (Blueprint $table): void {
            $table->index('digest', 'change_log_digest_index');
        });
        Schema::table('change_log_heads', function (Blueprint $table): void {
            $table->index('digest', 'change_log_heads_digest_index');
        });
        $row = DB::table('system_settings')->where('group', 'change_log')->first();
        if ($row !== null) {
            $current = json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR);
            DB::table('system_settings')->where('group', 'change_log')->update([
                'values' => json_encode($current + self::SETTINGS, JSON_THROW_ON_ERROR),
                'revision' => $row->revision + 1, 'updated_at' => now(),
            ]);
        }
    }

    public function down(): void
    {
        throw new RuntimeException('Expand-only migration: the table and settings stay until a contract release removes them.');
    }
};
