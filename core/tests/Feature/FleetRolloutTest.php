<?php

namespace Tests\Feature;

use App\Jobs\AdvanceFleetRollout;
use App\Models\Edge;
use App\Models\FleetRelease;
use App\Models\FleetRollout;
use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Str;
use Tests\TestCase;

class FleetRolloutTest extends TestCase
{
    use RefreshDatabase;

    public function test_only_admin_can_create_immutable_release(): void
    {
        $payload = $this->releasePayload('release-a');
        $this->actingAs(User::factory()->create())->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson('/api/admin/fleet/releases', $payload)->assertForbidden();
        $this->actingAs(User::factory()->admin()->create())->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson('/api/admin/fleet/releases', $payload)->assertCreated();
        $this->assertDatabaseHas('fleet_releases', ['name' => 'release-a']);
    }

    public function test_release_rejects_tags_and_invalid_compatibility(): void
    {
        $admin = User::factory()->admin()->create();
        $payload = $this->releasePayload('invalid');
        $payload['gateway_image'] = 'registry.test/gateway:latest';
        $this->actingAs($admin)->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson('/api/admin/fleet/releases', $payload)->assertUnprocessable()->assertJsonValidationErrors('versions.gateway');

        $payload = $this->releasePayload('invalid-range');
        $payload['minimum_compatible_version'] = '2.0.0';
        $payload['maximum_compatible_version'] = '1.0.0';
        $this->actingAs($admin)->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson('/api/admin/fleet/releases', $payload)->assertUnprocessable();
    }

    public function test_canary_is_dispatched_before_later_wave_with_bounded_parallelism(): void
    {
        Queue::fake();
        $admin = User::factory()->admin()->create();
        $release = FleetRelease::query()->create($this->releasePayload('target'));
        $canary = $this->edge('canary');
        $later = $this->edge('later');
        $response = $this->actingAs($admin)->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson('/api/admin/fleet/rollouts', [
                'fleet_release_id' => $release->id, 'canary_edge_ids' => [$canary->id],
                'edge_ids' => [$canary->id, $later->id], 'wave_size' => 1, 'maximum_parallel' => 1,
                'minimum_ready_percent' => 100, 'maximum_error_percent' => 5, 'mixed_version_window_minutes' => 60,
            ])->assertAccepted();
        $rollout = FleetRollout::query()->findOrFail($response->json('data.id'));

        (new AdvanceFleetRollout($rollout->id))->handle();

        $this->assertSame('dispatched', $rollout->edges()->where('edge_id', $canary->id)->value('status'));
        $this->assertSame('pending', $rollout->edges()->where('edge_id', $later->id)->value('status'));
        $this->assertDatabaseHas('edge_tasks', ['edge_id' => $canary->id, 'type' => 'runtime_upgrade', 'status' => 'pending']);
        $this->assertDatabaseMissing('edge_tasks', ['edge_id' => $later->id, 'type' => 'runtime_upgrade']);
    }

    public function test_unready_canary_pauses_without_dispatching_any_task(): void
    {
        Queue::fake();
        $admin = User::factory()->admin()->create();
        $release = FleetRelease::query()->create($this->releasePayload('target'));
        $edge = $this->edge('unready');
        $edge->update(['last_heartbeat_at' => now()->subMinute()]);
        $response = $this->actingAs($admin)->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson('/api/admin/fleet/rollouts', [
                'fleet_release_id' => $release->id, 'canary_edge_ids' => [$edge->id], 'edge_ids' => [$edge->id],
                'wave_size' => 1, 'maximum_parallel' => 1, 'minimum_ready_percent' => 100,
                'maximum_error_percent' => 5, 'mixed_version_window_minutes' => 60,
            ])->assertAccepted();

        (new AdvanceFleetRollout($response->json('data.id')))->handle();

        $this->assertDatabaseHas('fleet_rollouts', ['id' => $response->json('data.id'), 'status' => 'paused', 'pause_reason' => 'edge_not_ready']);
        $this->assertDatabaseCount('edge_tasks', 0);
    }

    public function test_a_failure_within_the_error_limit_lets_the_rollout_go_on_and_one_over_it_pauses(): void
    {
        Queue::fake();
        $rollout = $this->rollout(edges: 10, parallel: 10, ready: 50, error: 10);
        $rows = $rollout->edges()->orderBy('wave')->orderBy('id')->get();
        $rows->take(8)->each->update(['status' => 'succeeded']);
        $rows[8]->update(['status' => 'failed']);

        (new AdvanceFleetRollout($rollout->id))->handle();
        $this->assertSame('running', $rollout->refresh()->status);
        $this->assertSame('dispatched', $rows[9]->refresh()->status);

        $rows[9]->update(['status' => 'succeeded']);
        (new AdvanceFleetRollout($rollout->id))->handle();
        $this->assertSame('succeeded', $rollout->refresh()->status);
        $this->assertDatabaseHas('audit_logs', ['action' => 'fleet_rollout.succeeded', 'metadata->failed_edges' => 1]);

        $rollout->update(['status' => 'running', 'finished_at' => null]);
        $rows[9]->update(['status' => 'failed']);
        (new AdvanceFleetRollout($rollout->id))->handle();
        $this->assertSame(['paused', 'edge_upgrade_failed'], [$rollout->refresh()->status, $rollout->pause_reason]);
        $this->actingAs(User::factory()->admin()->create())->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson("/api/admin/fleet/rollouts/{$rollout->id}/resume")->assertConflict();
    }

    public function test_a_failed_canary_or_rollback_edge_pauses_whatever_the_error_limit_is(): void
    {
        Queue::fake();
        $rollout = $this->rollout(edges: 10, parallel: 1, ready: 50, error: 25);
        $canary = $rollout->edges()->where('wave', 1)->firstOrFail();
        $canary->update(['status' => 'failed']);
        (new AdvanceFleetRollout($rollout->id))->handle();
        $this->assertSame('edge_upgrade_failed', $rollout->refresh()->pause_reason);

        $canary->update(['status' => 'succeeded']);
        $rollout->edges()->where('wave', 2)->firstOrFail()->update(['status' => 'failed']);
        $rollout->update(['status' => 'rolling_back', 'pause_reason' => null]);
        (new AdvanceFleetRollout($rollout->id))->handle();
        $this->assertSame(['paused', 'edge_upgrade_failed'], [$rollout->refresh()->status, $rollout->pause_reason]);
        $this->assertDatabaseCount('edge_tasks', 0);
    }

    public function test_too_few_ready_edges_wait_for_a_running_upgrade_and_pause_without_one(): void
    {
        Queue::fake();
        $rollout = $this->rollout(edges: 4, parallel: 2, ready: 75, error: 0);
        $rows = $rollout->edges()->orderBy('wave')->orderBy('id')->get();
        $rows[0]->update(['status' => 'succeeded']);
        $rows[1]->update(['status' => 'dispatched']);
        $rows[1]->edge->update(['last_heartbeat_at' => now()->subMinute()]);
        $rows[0]->edge->update(['drained' => true]);

        (new AdvanceFleetRollout($rollout->id))->handle();
        $this->assertSame('running', $rollout->refresh()->status);
        $this->assertDatabaseCount('edge_tasks', 0);

        $rows[1]->update(['status' => 'succeeded']);
        (new AdvanceFleetRollout($rollout->id))->handle();
        $this->assertSame(['paused', 'too_few_ready_edges'], [$rollout->refresh()->status, $rollout->pause_reason]);
        $this->assertDatabaseCount('edge_tasks', 0);

        $rows[1]->edge->update(['last_heartbeat_at' => now()]);
        $rollout->update(['status' => 'running', 'pause_reason' => null]);
        (new AdvanceFleetRollout($rollout->id))->handle();
        $this->assertDatabaseCount('edge_tasks', 2);
    }

    /** A running rollout: one canary in wave 1 and every other edge in wave 2. */
    private function rollout(int $edges, int $parallel, int $ready, int $error): FleetRollout
    {
        $release = FleetRelease::query()->create($this->releasePayload('target'));
        $rollout = FleetRollout::query()->create([
            'fleet_release_id' => $release->id, 'status' => 'running', 'started_at' => now(), 'maximum_parallel' => $parallel,
            'minimum_ready_percent' => $ready, 'maximum_error_percent' => $error, 'mixed_version_window_minutes' => 60,
        ]);
        foreach (range(1, $edges) as $number) {
            $rollout->edges()->create([
                'edge_id' => $this->edge("edge-{$number}")->id, 'wave' => $number === 1 ? 1 : 2, 'desired_versions' => $release->versions(),
            ]);
        }

        return $rollout;
    }

    private function edge(string $name): Edge
    {
        return Edge::query()->create([
            'name' => $name, 'country_code' => 'SG', 'continent_code' => 'AS',
            'enabled' => true, 'drained' => false, 'registered_at' => now(), 'last_heartbeat_at' => now(),
            'capacity' => ['listener_ready' => true, 'gateway' => ['ready' => true, 'active_revision' => 1]],
            'cell_slot_count' => 1,
        ]);
    }

    private function releasePayload(string $name): array
    {
        $digest = str_repeat('a', 64);

        return [
            'name' => $name, 'gateway_image' => "registry.test/gateway@sha256:$digest",
            'agent_image' => "registry.test/agent@sha256:$digest",
            'normal_cell_image' => "registry.test/cell@sha256:$digest",
            'waf_cell_image' => "registry.test/waf-cell@sha256:$digest",
            'minimum_compatible_version' => '1.0.0', 'maximum_compatible_version' => '1.99.0',
        ];
    }
}
