<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * The ordered change log: immutable content-addressed objects, one ordered entry per changed object,
 * the latest entry of each object, and the signed segments that cut the log for delivery.
 * New tables only; nothing existing changes, and the per-edge artifacts keep working beside it.
 */
return new class extends Migration
{
    public function up(): void
    {
        $postgres = DB::getDriverName() === 'pgsql';

        Schema::create('change_log_objects', function (Blueprint $table): void {
            $table->char('digest', 64)->primary();
            $table->string('kind', 32);
            $table->text('body');
            $table->unsignedInteger('size_bytes');
            $table->timestamp('created_at');
        });

        if ($postgres) {
            DB::statement('CREATE SEQUENCE change_log_sequence AS bigint');
        }
        Schema::create('change_log', function (Blueprint $table) use ($postgres): void {
            if ($postgres) {
                $table->bigInteger('sequence')->primary()->default(DB::raw("nextval('change_log_sequence')"));
            } else {
                $table->id('sequence');
            }
            $table->string('kind', 32);
            $table->string('key', 255);
            $table->char('digest', 64)->nullable();
            $table->char('previous_digest', 64)->nullable();
            $table->boolean('tombstone')->default(false);
            $table->timestamp('created_at');
            $table->foreign('digest')->references('digest')->on('change_log_objects')->restrictOnDelete();
            $table->index(['kind', 'key', 'sequence']);
        });

        Schema::create('change_log_heads', function (Blueprint $table): void {
            $table->string('kind', 32);
            $table->string('key', 255);
            $table->char('digest', 64)->nullable();
            $table->unsignedBigInteger('sequence');
            $table->primary(['kind', 'key']);
            $table->foreign('digest')->references('digest')->on('change_log_objects')->restrictOnDelete();
        });

        Schema::create('change_log_segments', function (Blueprint $table): void {
            $table->id();
            $table->unsignedBigInteger('first_sequence')->unique();
            $table->unsignedBigInteger('last_sequence')->unique();
            $table->unsignedInteger('entry_count');
            $table->char('digest', 64)->unique();
            $table->char('previous_digest', 64)->nullable();
            $table->text('document');
            $table->char('signature', 128);
            $table->timestamp('created_at');
            $table->timestamp('published_at')->nullable()->index();
            $table->unsignedSmallInteger('failed_attempts')->default(0);
            $table->string('last_error', 500)->nullable();
        });

        if ($postgres) {
            DB::statement("ALTER TABLE change_log_objects ADD CONSTRAINT change_log_objects_digest_hex CHECK (digest ~ '^[0-9a-f]{64}$')");
            DB::statement("ALTER TABLE change_log_objects ADD CONSTRAINT change_log_objects_kind CHECK (kind ~ '^[a-z][a-z_]{0,31}$')");
            DB::statement('ALTER TABLE change_log ADD CONSTRAINT change_log_tombstone_has_no_digest CHECK ((tombstone AND digest IS NULL) OR (NOT tombstone AND digest IS NOT NULL))');
            DB::statement("ALTER TABLE change_log ADD CONSTRAINT change_log_previous_digest_hex CHECK (previous_digest IS NULL OR previous_digest ~ '^[0-9a-f]{64}$')");
            DB::statement('ALTER TABLE change_log_segments ADD CONSTRAINT change_log_segments_range CHECK (first_sequence <= last_sequence AND entry_count > 0)');
            DB::statement("ALTER TABLE change_log_segments ADD CONSTRAINT change_log_segments_previous_hex CHECK (previous_digest IS NULL OR previous_digest ~ '^[0-9a-f]{64}$')");
            // Objects and entries are immutable: a row is never updated.
            DB::statement("CREATE FUNCTION change_log_refuse_update() RETURNS trigger LANGUAGE plpgsql AS \$\$ BEGIN RAISE EXCEPTION 'change log rows are immutable'; END \$\$");
            DB::statement('CREATE TRIGGER change_log_objects_immutable BEFORE UPDATE ON change_log_objects FOR EACH ROW EXECUTE FUNCTION change_log_refuse_update()');
            DB::statement('CREATE TRIGGER change_log_entries_immutable BEFORE UPDATE ON change_log FOR EACH ROW EXECUTE FUNCTION change_log_refuse_update()');
        }
    }

    public function down(): void
    {
        Schema::dropIfExists('change_log_segments');
        Schema::dropIfExists('change_log_heads');
        Schema::dropIfExists('change_log');
        Schema::dropIfExists('change_log_objects');
        if (DB::getDriverName() === 'pgsql') {
            DB::statement('DROP SEQUENCE IF EXISTS change_log_sequence');
            DB::statement('DROP FUNCTION IF EXISTS change_log_refuse_update()');
        }
    }
};
