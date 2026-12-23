<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

/**
 * Trigram indexes for the panel searches on the tables that grow with the platform. A search for part of a name reads
 * the index instead of the whole table. Built concurrently, so writes go on; PostgreSQL only.
 */
return new class extends Migration
{
    public $withinTransaction = false;

    // The first form of each pair matches the table search of the panels, the raw column matches LIKE and ILIKE.
    private const INDEXES = [
        'domains_name_search_trgm' => ['domains', 'lower(name::text)'],
        'domains_name_trgm' => ['domains', 'name'],
        'users_name_search_trgm' => ['users', 'lower(name::text)'],
        'users_email_search_trgm' => ['users', 'lower(email::text)'],
        'operations_type_search_trgm' => ['operations', 'lower(type::text)'],
        'operations_id_search_trgm' => ['operations', 'lower(id::text)'],
        'operations_error_search_trgm' => ['operations', 'lower(error::text)'],
    ];

    public function up(): void
    {
        if (DB::getDriverName() !== 'pgsql') {
            return;
        }

        DB::statement('CREATE EXTENSION IF NOT EXISTS pg_trgm');

        foreach (self::INDEXES as $name => [$table, $expression]) {
            // An interrupted concurrent build leaves an invalid index that IF NOT EXISTS would keep.
            if (DB::selectOne('SELECT 1 FROM pg_index WHERE indexrelid = to_regclass(?) AND NOT indisvalid', [$name])) {
                DB::statement("DROP INDEX CONCURRENTLY IF EXISTS {$name}");
            }

            DB::statement("CREATE INDEX CONCURRENTLY IF NOT EXISTS {$name} ON {$table} USING gin (({$expression}) gin_trgm_ops)");
        }
    }

    public function down(): void
    {
        if (DB::getDriverName() !== 'pgsql') {
            return;
        }

        foreach (array_keys(self::INDEXES) as $name) {
            DB::statement("DROP INDEX CONCURRENTLY IF EXISTS {$name}");
        }
    }
};
