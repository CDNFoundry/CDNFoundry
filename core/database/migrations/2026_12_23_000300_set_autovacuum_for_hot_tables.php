<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

/**
 * Vacuum the tables that are updated or pruned all the time after a small share of dead rows, not after a fifth of the
 * table, so they do not bloat. Storage parameters only: no row is rewritten and reads and writes go on.
 */
return new class extends Migration
{
    // Tables that grow with the platform: a fifth of them would be millions of dead rows.
    private const LARGE = ['operations', 'audit_logs', 'domains', 'dns_records', 'change_log_heads', 'change_log_objects', 'failed_jobs'];

    // Small tables rewritten on every heartbeat, deployment, or request.
    private const BUSY = ['edges', 'edge_cells', 'edge_pool_endpoints', 'edge_probe_results', 'dns_deployments', 'idempotency_keys', 'personal_access_tokens'];

    public function up(): void
    {
        if (DB::getDriverName() !== 'pgsql') {
            return;
        }

        foreach (self::LARGE as $table) {
            DB::statement("ALTER TABLE {$table} SET (autovacuum_vacuum_scale_factor = 0.02,
                autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02)");
        }

        foreach (self::BUSY as $table) {
            DB::statement("ALTER TABLE {$table} SET (autovacuum_vacuum_scale_factor = 0.05,
                autovacuum_vacuum_threshold = 50, autovacuum_analyze_scale_factor = 0.05)");
        }
    }

    public function down(): void
    {
        if (DB::getDriverName() !== 'pgsql') {
            return;
        }

        foreach ([...self::LARGE, ...self::BUSY] as $table) {
            DB::statement("ALTER TABLE {$table} RESET (autovacuum_vacuum_scale_factor, autovacuum_vacuum_insert_scale_factor,
                autovacuum_vacuum_threshold, autovacuum_analyze_scale_factor)");
        }
    }
};
