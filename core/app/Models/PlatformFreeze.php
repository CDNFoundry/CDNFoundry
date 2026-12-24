<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/**
 * @property string $reason
 * @property string $source
 * @property CarbonImmutable $frozen_at
 * @property CarbonImmutable|null $lifted_at
 */
class PlatformFreeze extends Model
{
    use BindsIntegerRouteKeys;

    public $timestamps = false;

    protected $guarded = [];

    public function frozenBy(): BelongsTo
    {
        return $this->belongsTo(User::class, 'frozen_by');
    }

    protected function casts(): array
    {
        return ['frozen_at' => 'immutable_datetime', 'lifted_at' => 'immutable_datetime'];
    }
}
