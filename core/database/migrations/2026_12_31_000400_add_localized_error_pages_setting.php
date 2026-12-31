<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

return new class extends Migration
{
    /** Expand step: the platform default for error pages in the visitor's language, off so every page stays in English. */
    public function up(): void
    {
        $row = DB::table('system_settings')->where('group', 'proxy_defaults')->first();
        if ($row === null) {
            return;
        }
        $values = json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR);
        if (array_key_exists('localized_error_pages', $values)) {
            return;
        }
        $values['localized_error_pages'] = false;
        DB::table('system_settings')->where('group', 'proxy_defaults')->update(['values' => json_encode($values), 'updated_at' => now()]);
    }

    public function down(): void
    {
        $row = DB::table('system_settings')->where('group', 'proxy_defaults')->first();
        if ($row === null) {
            return;
        }
        $values = json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR);
        unset($values['localized_error_pages']);
        DB::table('system_settings')->where('group', 'proxy_defaults')->update(['values' => json_encode($values), 'updated_at' => now()]);
    }
};
