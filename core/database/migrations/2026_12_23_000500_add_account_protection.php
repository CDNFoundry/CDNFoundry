<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step for account protection: the settings (all off), the freeze, the audit chain columns and the two token
 * fields. Existing audit entries get their chain position from the sealer, and existing tokens keep working.
 */
return new class extends Migration
{
    public function up(): void
    {
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'protection', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode([
                'require_two_factor' => false, 'confirm_dangerous_actions' => false, 'confirmation_minutes' => 10,
                'tokens_run_dangerous_actions' => true, 'backup_protection_days' => 0, 'export_audit_entries' => false,
            ], JSON_THROW_ON_ERROR),
        ]);

        Schema::create('platform_freezes', function (Blueprint $table): void {
            $table->id();
            $table->string('reason', 500);
            $table->string('source', 8);
            $table->foreignId('frozen_by')->nullable()->constrained('users')->nullOnDelete();
            $table->timestampTz('frozen_at');
            $table->foreignId('lifted_by')->nullable()->constrained('users')->nullOnDelete();
            $table->timestampTz('lifted_at')->nullable();
            $table->index('lifted_at');
        });

        Schema::table('audit_logs', function (Blueprint $table): void {
            $table->unsignedBigInteger('chain_sequence')->nullable()->unique();
            // The actor as it was when the entry was sealed; deleting a user clears actor_id and must not break the chain.
            $table->unsignedBigInteger('chain_actor_id')->nullable();
            $table->char('chain_hash', 64)->nullable();
        });
        Schema::create('audit_chain_state', function (Blueprint $table): void {
            $table->unsignedTinyInteger('id')->primary();
            $table->unsignedBigInteger('head_sequence');
            $table->char('head_hash', 64);
            $table->unsignedBigInteger('anchor_sequence');
            $table->char('anchor_hash', 64);
            $table->char('mac', 64);
            $table->unsignedBigInteger('exported_sequence');
            $table->unsignedBigInteger('verified_sequence');
            $table->timestampTz('verified_at')->nullable();
            $table->unsignedBigInteger('broken_sequence')->nullable();
            $table->string('broken_reason', 200)->nullable();
            $table->timestampTz('broken_at')->nullable();
        });

        Schema::table('personal_access_tokens', function (Blueprint $table): void {
            $table->json('allowed_networks')->nullable();
            $table->timestampTz('confirmed_at')->nullable();
        });

        if (DB::getDriverName() === 'pgsql') {
            DB::statement('CREATE UNIQUE INDEX platform_freezes_one_active ON platform_freezes ((true)) WHERE lifted_at IS NULL');
            DB::statement("ALTER TABLE platform_freezes ADD CONSTRAINT platform_freezes_source_known CHECK (source IN ('panel', 'api', 'host'))");
            // New entries only: the sealer's query for unsealed rows stays small whatever the table holds.
            DB::statement('CREATE INDEX audit_logs_unsealed ON audit_logs (id) WHERE chain_sequence IS NULL');
            // An application node or a rolled back release that does not know the chain still prunes by age. Its delete is
            // refused here, so it cannot leave a gap that reads as tampering. Retention announces itself in its transaction.
            DB::statement(<<<'SQL'
                CREATE FUNCTION cdnf_keep_chained_audit_entries() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF OLD.chain_sequence IS NOT NULL AND current_setting('cdnf.audit_retention', true) IS DISTINCT FROM 'on' THEN
                        RAISE EXCEPTION 'chained audit entries are deleted by the retention of this release only';
                    END IF;
                    RETURN OLD;
                END $$
                SQL);
            DB::statement('CREATE TRIGGER audit_logs_keep_chained BEFORE DELETE ON audit_logs FOR EACH ROW EXECUTE FUNCTION cdnf_keep_chained_audit_entries()');
        }
    }

    public function down(): void
    {
        Schema::table('personal_access_tokens', fn (Blueprint $table) => $table->dropColumn(['allowed_networks', 'confirmed_at']));
        Schema::dropIfExists('audit_chain_state');
        if (DB::getDriverName() === 'pgsql') {
            DB::statement('DROP TRIGGER IF EXISTS audit_logs_keep_chained ON audit_logs');
            DB::statement('DROP FUNCTION IF EXISTS cdnf_keep_chained_audit_entries()');
        }
        Schema::table('audit_logs', function (Blueprint $table): void {
            $table->dropUnique(['chain_sequence']);
            $table->dropColumn(['chain_sequence', 'chain_actor_id', 'chain_hash']);
        });
        Schema::dropIfExists('platform_freezes');
        DB::table('system_settings')->where('group', 'protection')->delete();
    }
};
