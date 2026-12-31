<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/**
 * What one public route collection saw of a target, from `observed_at` until `last_seen_at`. A new row starts when it changed.
 *
 * @property int $id
 * @property int $network_target_id
 * @property string $source
 * @property string $resource
 * @property string $state
 * @property string|null $covering_prefix
 * @property list<int> $origins
 * @property list<array{asn: int, share: float}> $upstreams
 * @property list<string> $networks
 * @property list<string> $paths
 * @property int|null $seen
 * @property int|null $observers
 * @property string|null $rpki_state
 * @property list<array{origin: int, prefix: string, max_length: int}> $roas
 * @property CarbonImmutable $observed_at
 * @property CarbonImmutable $last_seen_at
 */
class NetworkRoute extends Model
{
    use BindsIntegerRouteKeys;

    public $timestamps = false;

    protected $guarded = [];

    /** @return BelongsTo<NetworkTarget, $this> */
    public function target(): BelongsTo
    {
        return $this->belongsTo(NetworkTarget::class, 'network_target_id');
    }

    protected function casts(): array
    {
        return ['origins' => 'array', 'upstreams' => 'array', 'networks' => 'array', 'paths' => 'array', 'roas' => 'array', 'seen' => 'integer', 'observers' => 'integer',
            'observed_at' => 'immutable_datetime', 'last_seen_at' => 'immutable_datetime'];
    }
}
