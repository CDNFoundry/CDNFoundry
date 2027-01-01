<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

return new class extends Migration
{
    public function up(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->string('identity_authorities_checksum', 64)->nullable();
        });
    }

    public function down(): void
    {
        Schema::table('edges', function (Blueprint $table): void {
            $table->dropColumn('identity_authorities_checksum');
        });
    }
};
