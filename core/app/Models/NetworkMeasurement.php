<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use App\Support\Internet\MeasurementData;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/**
 * What one edge measured at one address, once.
 *
 * @property int $id
 * @property int|null $network_target_id
 * @property string|null $operation_id
 * @property string|null $edge_id
 * @property string $edge_name
 * @property string $region
 * @property string|null $edge_task_id
 * @property string|null $host
 * @property string $address
 * @property int $family
 * @property string $status
 * @property string|null $failure_reason
 * @property bool|null $reachable
 * @property float|null $latency_ms
 * @property float|null $loss_percent
 * @property array<string, array<string, mixed>>|null $result
 * @property CarbonImmutable $created_at
 * @property CarbonImmutable|null $finished_at
 */
class NetworkMeasurement extends Model
{
    use BindsIntegerRouteKeys;

    public const UPDATED_AT = null;

    protected $guarded = [];

    /** @return BelongsTo<NetworkTarget, $this> */
    public function target(): BelongsTo
    {
        return $this->belongsTo(NetworkTarget::class, 'network_target_id');
    }

    /** Store the answer of the edge, once. The caller holds the lock on the task. */
    public function finish(bool $completed, array $result, ?string $reason): void
    {
        if ($this->status !== 'pending') {
            return;
        }
        $clean = $completed ? MeasurementData::clean($result) : null;
        $this->update(['status' => $completed ? 'completed' : 'failed', 'failure_reason' => $completed ? null : ($reason ?? 'worker_unavailable'), 'result' => $clean,
            ...($clean === null ? [] : MeasurementData::summary($clean)), 'finished_at' => now()]);
        if ($this->operation_id === null) {
            return;
        }
        $operation = Operation::query()->lockForUpdate()->find($this->operation_id);
        $rows = self::query()->where('operation_id', $this->operation_id)->get(['id', 'status']);
        if ($operation === null || ! in_array($operation->status, ['pending', 'running'], true) || $rows->contains('status', 'pending')) {
            return;
        }
        $done = $rows->where('status', 'completed')->count();
        $operation->update(['status' => $done > 0 ? 'succeeded' : 'failed', 'finished_at' => now(), 'result' => ['measurements' => $rows->count(), 'completed' => $done],
            'error' => $done > 0 ? null : 'No edge could run the measurement.']);
    }

    protected function casts(): array
    {
        return ['result' => 'array', 'reachable' => 'boolean', 'latency_ms' => 'float', 'loss_percent' => 'float', 'family' => 'integer', 'created_at' => 'immutable_datetime', 'finished_at' => 'immutable_datetime'];
    }
}
