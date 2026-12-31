<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use App\Support\Internet\TargetData;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\HasMany;

/**
 * A host, address, network or AS number that Internet Intelligence watches.
 *
 * @property int $id
 * @property string $kind
 * @property string $value
 * @property string|null $label
 * @property bool $enabled
 * @property list<string> $checks
 * @property string $scheme
 * @property int $port
 * @property int $interval_minutes
 * @property list<int> $expected_origins
 * @property bool $notify
 * @property array<string, array<string, mixed>>|null $sources
 * @property CarbonImmutable|null $next_measurement_at
 * @property CarbonImmutable|null $next_routing_at
 */
class NetworkTarget extends Model
{
    use BindsIntegerRouteKeys;

    protected $guarded = [];

    /** @return HasMany<NetworkMeasurement, $this> */
    public function measurements(): HasMany
    {
        return $this->hasMany(NetworkMeasurement::class);
    }

    /** @return HasMany<NetworkRoute, $this> */
    public function routes(): HasMany
    {
        return $this->hasMany(NetworkRoute::class);
    }

    /** @return HasMany<NetworkEvent, $this> */
    public function events(): HasMany
    {
        return $this->hasMany(NetworkEvent::class);
    }

    /** @return HasMany<NetworkIncident, $this> */
    public function incidents(): HasMany
    {
        return $this->hasMany(NetworkIncident::class);
    }

    public function isMeasured(): bool
    {
        return in_array($this->kind, TargetData::MEASURED, true);
    }

    public function name(): string
    {
        return $this->label ?? $this->value;
    }

    /** @param array<string, mixed> $state */
    public function noteSource(string $source, array $state): void
    {
        $this->sources = [...($this->sources ?? []), $source => [...($this->sources[$source] ?? []), ...$state, 'checked_at' => now()->toIso8601String()]];
        $this->save();
    }

    protected function casts(): array
    {
        return ['enabled' => 'boolean', 'notify' => 'boolean', 'checks' => 'array', 'expected_origins' => 'array', 'sources' => 'array', 'port' => 'integer', 'interval_minutes' => 'integer',
            'next_measurement_at' => 'immutable_datetime', 'next_routing_at' => 'immutable_datetime'];
    }
}
