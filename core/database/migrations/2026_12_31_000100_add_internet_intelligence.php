<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Schema;

/**
 * Internet Intelligence: watched targets, what the edges measured, what public route collectors saw, what changed, and the
 * incidents concluded from both. Nothing here is read while serving, so every row can be deleted without an effect on traffic.
 */
return new class extends Migration
{
    public function up(): void
    {
        DB::table('system_settings')->insertOrIgnore([
            'group' => 'internet', 'revision' => 1, 'created_at' => now(), 'updated_at' => now(),
            'values' => json_encode(['enabled' => false, 'public_sources' => false, 'probes_per_target' => 3, 'requests_per_minute' => 10,
                'public_questions_per_day' => 500, 'confirm_rounds' => 2, 'retention_days' => 30], JSON_THROW_ON_ERROR),
        ]);
        $json = DB::getDriverName() === 'pgsql' ? 'jsonb' : 'json';

        Schema::create('network_targets', function (Blueprint $table) use ($json): void {
            $table->id();
            $table->string('kind', 10);
            $table->string('value', 253);
            $table->string('label', 80)->nullable();
            $table->boolean('enabled')->default(true);
            $table->{$json}('checks');
            $table->string('scheme', 5)->default('https');
            $table->unsignedInteger('port')->default(443);
            $table->unsignedSmallInteger('interval_minutes')->default(30);
            $table->{$json}('expected_origins');
            $table->boolean('notify')->default(true);
            $table->{$json}('sources')->nullable();
            $table->timestampTz('next_measurement_at')->nullable();
            $table->timestampTz('next_routing_at')->nullable();
            $table->foreignId('created_by')->nullable()->constrained('users')->nullOnDelete();
            $table->timestampsTz();
            $table->unique(['kind', 'value', 'port']);
        });
        Schema::create('network_measurements', function (Blueprint $table) use ($json): void {
            $table->id();
            $table->foreignId('network_target_id')->nullable()->constrained()->cascadeOnDelete();
            $table->foreignUuid('operation_id')->nullable()->constrained()->cascadeOnDelete();
            $table->uuid('edge_id')->nullable();
            // The name and the region stay with the result after an edge is renamed or removed.
            $table->string('edge_name', 120);
            $table->string('region', 80);
            $table->uuid('edge_task_id')->nullable()->unique();
            $table->string('host', 253)->nullable();
            $table->string('address', 45);
            $table->unsignedSmallInteger('family');
            $table->string('status', 10)->default('pending');
            $table->string('failure_reason', 40)->nullable();
            $table->boolean('reachable')->nullable();
            $table->float('latency_ms')->nullable();
            $table->float('loss_percent')->nullable();
            $table->{$json}('result')->nullable();
            $table->timestampTz('created_at');
            $table->timestampTz('finished_at')->nullable();
            $table->index(['network_target_id', 'created_at']);
            $table->index('operation_id');
            $table->index(['status', 'created_at']);
            $table->index('created_at');
        });
        Schema::create('network_routes', function (Blueprint $table) use ($json): void {
            $table->id();
            $table->foreignId('network_target_id')->constrained()->cascadeOnDelete();
            $table->string('source', 12);
            $table->string('resource', 49);
            $table->string('state', 14);
            $table->string('covering_prefix', 49)->nullable();
            $table->{$json}('origins');
            $table->{$json}('upstreams');
            $table->{$json}('networks');
            $table->{$json}('paths');
            $table->unsignedInteger('seen')->nullable();
            $table->unsignedInteger('observers')->nullable();
            $table->string('rpki_state', 10)->nullable();
            $table->{$json}('roas');
            $table->timestampTz('observed_at');
            $table->timestampTz('last_seen_at');
            $table->index(['network_target_id', 'source', 'observed_at']);
        });
        Schema::create('network_events', function (Blueprint $table) use ($json): void {
            $table->id();
            $table->foreignId('network_target_id')->constrained()->cascadeOnDelete();
            $table->string('source', 12);
            $table->string('kind', 24);
            $table->string('resource', 49);
            $table->{$json}('detail');
            $table->timestampTz('occurred_at');
            $table->index(['network_target_id', 'occurred_at']);
            $table->index('occurred_at');
        });
        Schema::create('network_incidents', function (Blueprint $table) use ($json): void {
            $table->id();
            $table->foreignId('network_target_id')->constrained()->cascadeOnDelete();
            $table->string('kind', 24);
            $table->string('status', 10)->default('open');
            // Set while the incident is open, so a target has at most one open incident of a kind.
            $table->string('open_key', 60)->nullable()->unique();
            $table->string('confidence', 6);
            $table->string('title', 200);
            $table->{$json}('facts');
            $table->string('inference', 500);
            $table->{$json}('evidence');
            $table->timestampTz('started_at');
            $table->timestampTz('last_seen_at');
            $table->timestampTz('recovered_at')->nullable();
            $table->index(['status', 'started_at']);
            $table->index(['network_target_id', 'started_at']);
        });
        if (DB::getDriverName() === 'pgsql') {
            foreach ([
                'network_targets' => [
                    'kind' => "kind IN ('host', 'address', 'prefix', 'asn')", 'port' => 'port BETWEEN 1 AND 65535', 'scheme' => "scheme IN ('http', 'https')",
                    'interval' => 'interval_minutes IN (15, 30, 60, 360, 1440)', 'lists' => "jsonb_typeof(checks) = 'array' AND jsonb_typeof(expected_origins) = 'array'",
                ],
                'network_measurements' => ['status' => "status IN ('pending', 'completed', 'failed')", 'family' => 'family IN (4, 6)', 'loss' => 'loss_percent IS NULL OR loss_percent BETWEEN 0 AND 100',
                    'finished' => "(status = 'pending') = (finished_at IS NULL)"],
                'network_routes' => ['source' => "source IN ('ris', 'routeviews')", 'state' => "state IN ('announced', 'not_announced')", 'rpki' => "rpki_state IS NULL OR rpki_state IN ('valid', 'invalid', 'unknown')"],
                'network_events' => ['source' => "source IN ('ris', 'routeviews')"],
                'network_incidents' => ['status' => "(status = 'open' AND open_key IS NOT NULL AND recovered_at IS NULL) OR (status = 'recovered' AND open_key IS NULL AND recovered_at IS NOT NULL)",
                    'confidence' => "confidence IN ('low', 'medium', 'high')"],
            ] as $table => $checks) {
                foreach ($checks as $name => $check) {
                    DB::statement("ALTER TABLE {$table} ADD CONSTRAINT {$table}_{$name}_check CHECK ({$check})");
                }
            }
        }
    }

    public function down(): void
    {
        foreach (['network_incidents', 'network_events', 'network_routes', 'network_measurements', 'network_targets'] as $table) {
            Schema::dropIfExists($table);
        }
        DB::table('system_settings')->where('group', 'internet')->delete();
    }
};
