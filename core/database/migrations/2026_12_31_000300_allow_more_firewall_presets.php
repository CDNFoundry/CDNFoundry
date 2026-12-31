<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

return new class extends Migration
{
    /** Expand step: more presets write firewall rules. Rules that exist keep their preset. */
    public function up(): void
    {
        $this->allow(['user_agent', 'hotlink', 'probe_paths', 'private_paths', 'countries', 'sign_in_limit', 'request_limit']);
    }

    /** The rules of the added presets stay, as ordinary rules. */
    public function down(): void
    {
        DB::table('security_rules')->whereNotNull('preset')->whereNotIn('preset', ['user_agent', 'hotlink'])->update(['preset' => null]);
        $this->allow(['user_agent', 'hotlink']);
    }

    private function allow(array $presets): void
    {
        if (DB::getDriverName() !== 'pgsql') {
            return;
        }
        DB::statement('ALTER TABLE security_rules DROP CONSTRAINT IF EXISTS security_rules_preset_known');
        DB::statement("ALTER TABLE security_rules ADD CONSTRAINT security_rules_preset_known CHECK (preset IS NULL OR preset IN ('".implode("', '", $presets)."'))");
    }
};
