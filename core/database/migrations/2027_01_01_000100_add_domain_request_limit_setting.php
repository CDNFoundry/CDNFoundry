<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

return new class extends Migration
{
    /** Expand step: the highest per-domain request rate custom limits may set starts at the value that was fixed in code. */
    public function up(): void
    {
        $row = DB::table('system_settings')->where('group', 'account_limits')->first();
        if ($row === null) {
            return;
        }
        $values = json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR);
        if (array_key_exists('domain_requests_per_second', $values)) {
            return;
        }
        $values['domain_requests_per_second'] = 1000;
        DB::table('system_settings')->where('group', 'account_limits')->update(['values' => json_encode($values), 'updated_at' => now()]);
    }

    public function down(): void
    {
        $row = DB::table('system_settings')->where('group', 'account_limits')->first();
        if ($row === null) {
            return;
        }
        $values = json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR);
        unset($values['domain_requests_per_second']);
        DB::table('system_settings')->where('group', 'account_limits')->update(['values' => json_encode($values), 'updated_at' => now()]);
    }
};
