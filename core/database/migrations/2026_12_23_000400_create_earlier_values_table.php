<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/** What platform settings, the DNS identity, pools and platform rulesets held before each change, so one can return to it. */
return new class extends Migration
{
    public function up(): void
    {
        Schema::create('earlier_values', function (Blueprint $table): void {
            $table->id();
            $table->string('subject', 32);
            $table->string('subject_id', 64);
            $table->jsonb('values');
            $table->foreignId('actor_id')->nullable()->constrained('users')->nullOnDelete();
            $table->timestampTz('created_at');
            $table->index(['subject', 'subject_id', 'id']);
            $table->index('created_at');
        });
        if (DB::getDriverName() === 'pgsql') {
            DB::statement("ALTER TABLE earlier_values ADD CONSTRAINT earlier_values_subject_known CHECK (subject IN ('platform_settings', 'dns_identity', 'pool', 'platform_ruleset'))");
        }
    }

    public function down(): void
    {
        Schema::dropIfExists('earlier_values');
    }
};
