<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

/**
 * A DNS-only host runs an agent that pulls its zones, so it needs an identity and a heartbeat like a hub does. It is
 * one more `kind` of row in `edges`; every serving query keeps meaning PoPs only.
 */
return new class extends Migration
{
    public function up(): void
    {
        $this->kinds("'pop', 'hub', 'dns'");
    }

    public function down(): void
    {
        DB::table('edges')->where('kind', 'dns')->delete();
        $this->kinds("'pop', 'hub'");
    }

    private function kinds(string $allowed): void
    {
        if (DB::getDriverName() === 'pgsql') {
            DB::statement('ALTER TABLE edges DROP CONSTRAINT IF EXISTS edges_kind_known');
            DB::statement("ALTER TABLE edges ADD CONSTRAINT edges_kind_known CHECK (kind IN ({$allowed}))");
        }
    }
};
