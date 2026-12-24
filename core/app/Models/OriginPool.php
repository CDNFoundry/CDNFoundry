<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Attributes\Fillable;
use Illuminate\Database\Eloquent\Collection;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;
use Illuminate\Database\Eloquent\Relations\HasMany;

/**
 * @property int $id
 * @property int $domain_id
 * @property string $name
 * @property string $steering
 * @property array{path: string, interval_seconds: int, failure_threshold: int, recovery_threshold: int, hold_down_seconds: int}|null $health_check
 * @property-read Collection<int, OriginPoolOrigin> $origins
 */
#[Fillable(['domain_id', 'name', 'steering', 'health_check'])]
class OriginPool extends Model
{
    use BindsIntegerRouteKeys;

    public function domain(): BelongsTo
    {
        return $this->belongsTo(Domain::class);
    }

    /** @return HasMany<OriginPoolOrigin, $this> */
    public function origins(): HasMany
    {
        return $this->hasMany(OriginPoolOrigin::class)->orderBy('position');
    }

    protected function casts(): array
    {
        return ['health_check' => 'array'];
    }
}
