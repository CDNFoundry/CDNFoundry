<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

/**
 * The Fleet region of an edge or hub, the same label Fleet uses to offer each PoP the hubs of its region. Empty for an
 * edge enrolled before Fleet sent it; the panel then falls back to the continent.
 */
return new class extends Migration
{
    public function up(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->string('region', 64)->nullable();
            $table->index('region');
        });
    }

    public function down(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->dropIndex(['region']);
            $table->dropColumn('region');
        });
    }
};
