<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

return new class extends Migration
{
    public function up(): void
    {
        // What Fleet reported about installing security patches. A report only; Fleet keeps its own history in the vault.
        Schema::create('security_patch_runs', function (Blueprint $table): void {
            $table->id();
            $table->string('release', 20);
            $table->string('result', 16);
            $table->string('mode', 10);
            $table->string('detail', 500)->nullable();
            $table->timestamp('ran_at')->index();
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE security_patch_runs ADD CONSTRAINT security_patch_runs_result CHECK (result IN ('installed', 'rolled-back', 'not-installed', 'refused'))");
            DB::statement("ALTER TABLE security_patch_runs ADD CONSTRAINT security_patch_runs_mode CHECK (mode IN ('automatic', 'manual'))");
        }
    }

    public function down(): void
    {
        Schema::dropIfExists('security_patch_runs');
    }
};
