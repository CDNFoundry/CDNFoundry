<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step. The column is nullable and both settings start off, so a node still running the previous release keeps
 * working and an upgrade changes nothing until an administrator turns a capability on.
 */
return new class extends Migration
{
    private const SETTINGS = ['publish_placement' => false, 'acknowledge_by_sequence' => false];

    public function up(): void
    {
        Schema::table('edge_revisions', function (Blueprint $table): void {
            // The change log sequence of the entry that carries this revision, when placement is published to the log.
            $table->unsignedBigInteger('change_log_sequence')->nullable();
        });
        Schema::table('edges', function (Blueprint $table): void {
            // The change log sequence the host's cells serve: the applied sequence at its last activation.
            $table->unsignedBigInteger('change_log_served_sequence')->nullable();
        });
        $row = DB::table('system_settings')->where('group', 'edge_runtime')->first();
        if ($row !== null) {
            $current = json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR);
            DB::table('system_settings')->where('group', 'edge_runtime')->update([
                'values' => json_encode($current + self::SETTINGS, JSON_THROW_ON_ERROR),
                'revision' => $row->revision + 1, 'updated_at' => now(),
            ]);
        }
    }

    public function down(): void
    {
        throw new RuntimeException('Expand-only migration: the column and settings stay until a contract release removes them.');
    }
};
