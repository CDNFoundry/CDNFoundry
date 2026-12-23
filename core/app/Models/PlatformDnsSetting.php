<?php

namespace App\Models;

use App\Http\Requests\Admin\PlatformDnsSettingsRequest;
use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Model;

class PlatformDnsSetting extends Model
{
    use BindsIntegerRouteKeys;

    protected $guarded = [];

    public $incrementing = false;

    protected static function booted(): void
    {
        // The stored pool defaults to the platform nameservers taken two at a time; it is data, not a runtime fallback.
        static::creating(function (self $settings): void {
            if ($settings->customer_nameserver_pairs === null) {
                $settings->customer_nameserver_pairs = array_values(array_filter(array_chunk($settings->nameservers ?? [], 2), fn (array $pair): bool => count($pair) === 2));
            }
        });
        static::updating(function (self $settings): void {
            $changed = array_diff(array_keys($settings->getDirty()), ['revision', 'updated_at']);
            if ($changed !== []) {
                EarlierValue::keep('dns_identity', $settings->getKey(), collect(array_keys(PlatformDnsSettingsRequest::ruleSet()))
                    ->filter(fn (string $key): bool => array_key_exists($key, $settings->getAttributes()))
                    ->mapWithKeys(fn (string $key): array => [$key => $settings->getOriginal($key)])->all());
            }
        });
    }

    protected function casts(): array
    {
        return ['nameservers' => 'array', 'customer_nameserver_pairs' => 'array', 'revision' => 'integer'];
    }
}
