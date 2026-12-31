<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/**
 * One change in how a target is routed, as one public route collection saw it.
 *
 * @property int $id
 * @property int $network_target_id
 * @property string $source
 * @property string $kind
 * @property string $resource
 * @property array<string, mixed> $detail
 * @property CarbonImmutable $occurred_at
 */
class NetworkEvent extends Model
{
    use BindsIntegerRouteKeys;

    public const LABELS = [
        'announced' => 'Announced', 'withdrawn' => 'Withdrawn', 'origin_changed' => 'Origin AS changed', 'path_changed' => 'Upstreams changed',
        'network_added' => 'More specific network announced', 'network_removed' => 'More specific network withdrawn', 'rpki_changed' => 'RPKI state changed', 'flapping' => 'Unstable route',
    ];

    public $timestamps = false;

    protected $guarded = [];

    /** @return BelongsTo<NetworkTarget, $this> */
    public function target(): BelongsTo
    {
        return $this->belongsTo(NetworkTarget::class, 'network_target_id');
    }

    protected function casts(): array
    {
        return ['detail' => 'array', 'occurred_at' => 'immutable_datetime'];
    }
}
