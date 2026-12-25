<?php

namespace App\Jobs;

use App\Models\AuditLog;
use App\Models\EdgeTask;
use App\Models\FleetRollout;
use App\Models\FleetRolloutEdge;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Facades\DB;

class AdvanceFleetRollout implements ShouldQueue
{
    use Queueable;

    public int $tries = 5;

    public function __construct(public string $rolloutId)
    {
        $this->onQueue('edge');
    }

    public function handle(): void
    {
        DB::transaction(function (): void {
            $rollout = FleetRollout::query()->with(['release', 'previousRelease'])->lockForUpdate()->find($this->rolloutId);
            if ($rollout === null || in_array($rollout->status, ['paused', 'succeeded', 'failed', 'rolled_back', 'cancelled'], true)) {
                return;
            }
            $rows = $rollout->edges()->with('edge')->orderBy('wave')->orderBy('id')->get();
            if ($rollout->started_at !== null && $rows->contains(fn (FleetRolloutEdge $row): bool => $row->status !== 'succeeded')
                && $rollout->started_at->lt(now()->subMinutes($rollout->mixed_version_window_minutes))) {
                $rollout->update(['status' => 'paused', 'pause_reason' => 'mixed_version_window_exceeded']);
                AuditLog::record(null, 'fleet_rollout.paused', $rollout, ['reason' => 'mixed_version_window_exceeded']);

                return;
            }
            $failed = $rows->where('status', 'failed');
            if ($failed->isNotEmpty() && ! $rollout->toleratesFailures($rows)) {
                $this->pause($rollout, 'edge_upgrade_failed', ['failed_edges' => $failed->count()]);

                return;
            }
            if ($rows->isNotEmpty() && $rows->every(fn (FleetRolloutEdge $row): bool => in_array($row->status, ['succeeded', 'failed'], true))) {
                $rolledBack = $rollout->status === 'rolling_back';
                $rollout->update(['status' => $rolledBack ? 'rolled_back' : 'succeeded', 'finished_at' => now(), 'pause_reason' => null]);
                AuditLog::record(null, $rolledBack ? 'fleet_rollout.rolled_back' : 'fleet_rollout.succeeded', $rollout, $failed->isEmpty() ? [] : ['failed_edges' => $failed->count()]);

                return;
            }
            $wave = (int) $rows->whereIn('status', ['pending', 'dispatched'])->min('wave');
            if ($wave > 0 && $rows->where('wave', '<', $wave)->contains(fn (FleetRolloutEdge $row): bool => ! in_array($row->status, ['succeeded', 'failed'], true))) {
                return;
            }
            $active = $rows->where('status', 'dispatched')->count();
            $available = max(0, $rollout->maximum_parallel - $active);
            $next = $rows->where('wave', $wave)->where('status', 'pending')->take($available);
            $unready = $next->first(fn (FleetRolloutEdge $row): bool => ! $this->ready($row));
            if ($unready !== null) {
                $this->pause($rollout, 'edge_not_ready', ['edge_id' => $unready->edge_id]);

                return;
            }
            $readyPercent = 100 * $rows->filter(fn (FleetRolloutEdge $row): bool => $this->ready($row))->count() / max(1, $rows->count());
            if ($next->isNotEmpty() && $readyPercent < $rollout->minimum_ready_percent) {
                // An edge that is being upgraded may restart: wait for its report before the fleet counts as unready.
                if ($active === 0) {
                    $this->pause($rollout, 'too_few_ready_edges', ['ready_percent' => (int) floor($readyPercent)]);
                }

                return;
            }
            $next->each(function (FleetRolloutEdge $row) use ($rollout): void {
                $edge = $row->edge;
                $task = EdgeTask::query()->create([
                    'edge_id' => $edge->id, 'type' => 'runtime_upgrade', 'status' => 'pending',
                    'payload' => ['rollout_id' => $rollout->id, 'rollout_edge_id' => $row->id, 'versions' => $row->desired_versions],
                ]);
                $edge->update(['desired_runtime_versions' => $row->desired_versions]);
                $row->update(['status' => 'dispatched', 'started_at' => now()]);
                AuditLog::record(null, 'fleet_rollout.edge_dispatched', $rollout, ['edge_id' => $edge->id, 'wave' => $row->wave, 'task_id' => $task->id]);
            });
            if ($rollout->status === 'pending') {
                $rollout->update(['status' => 'running', 'current_wave' => $wave, 'started_at' => now()]);
            } elseif (in_array($rollout->status, ['running', 'rolling_back'], true)) {
                $rollout->update(['current_wave' => $wave]);
            }
        });
    }

    private function ready(FleetRolloutEdge $row): bool
    {
        $edge = $row->edge;

        return $edge->last_heartbeat_at?->gte(now()->subSeconds(30))
            && ($edge->capacity['listener_ready'] ?? false)
            && ! $edge->drained;
    }

    /** @param  array<string, mixed>  $details */
    private function pause(FleetRollout $rollout, string $reason, array $details): void
    {
        $rollout->update(['status' => 'paused', 'pause_reason' => $reason]);
        AuditLog::record(null, 'fleet_rollout.paused', $rollout, ['reason' => $reason, ...$details]);
    }
}
