<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Expand step. Every column is nullable or has a default and every new setting starts off, so a node still running the
 * previous release keeps working and an upgrade changes nothing until an administrator turns a capability on.
 */
return new class extends Migration
{
    private const SETTINGS = [
        'acme_authorities' => ['primary'],
        'acme_accounts_per_authority' => 1,
        'acme_ari_enabled' => false,
        'acme_renewal_window_days' => 0,
        'tls_shared_key_sealing' => false,
        'tls_key_epoch_rotation_days' => 30,
    ];

    public function up(): void
    {
        Schema::table('acme_accounts', function (Blueprint $table): void {
            $table->string('authority', 32)->default('primary');
            $table->unsignedSmallInteger('slot')->default(0);
            $table->unique(['directory_url', 'slot']);
        });
        Schema::table('tls_orders', function (Blueprint $table): void {
            $table->jsonb('attempted_authorities')->nullable();
        });
        Schema::create('tls_key_epochs', function (Blueprint $table): void {
            $table->id();
            $table->text('public_key');
            $table->text('private_key_ciphertext');
            $table->string('reason', 20);
            $table->timestamps();
        });
        Schema::table('tls_certificates', function (Blueprint $table): void {
            $table->timestamp('renew_at')->nullable()->index();
            $table->timestamp('renewal_window_start')->nullable();
            $table->timestamp('renewal_window_end')->nullable();
            $table->timestamp('renewal_info_checked_at')->nullable();
            $table->unsignedBigInteger('shared_key_epoch_id')->nullable();
            $table->jsonb('shared_sealed_key')->nullable();
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE tls_key_epochs ADD CONSTRAINT tls_key_epochs_reason_check CHECK (reason IN ('initial', 'scheduled', 'revocation'))");
        }
        $row = DB::table('system_settings')->where('group', 'certificates')->first();
        if ($row !== null) {
            $current = json_decode((string) $row->values, true, 32, JSON_THROW_ON_ERROR);
            DB::table('system_settings')->where('group', 'certificates')->update([
                'values' => json_encode($current + self::SETTINGS, JSON_THROW_ON_ERROR),
                'revision' => $row->revision + 1, 'updated_at' => now(),
            ]);
        }
    }

    public function down(): void
    {
        throw new RuntimeException('Expand-only migration: the columns and settings stay until a contract release removes them.');
    }
};
