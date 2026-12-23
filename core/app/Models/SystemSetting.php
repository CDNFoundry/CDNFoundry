<?php

namespace App\Models;

use Illuminate\Database\Eloquent\Model;

class SystemSetting extends Model
{
    protected $primaryKey = 'group';

    public $incrementing = false;

    protected $keyType = 'string';

    protected $guarded = [];

    protected static function booted(): void
    {
        static::updating(function (self $setting): void {
            if ($setting->isDirty('values')) {
                EarlierValue::keep('platform_settings', $setting->getKey(), ['values' => $setting->getOriginal('values')]);
            }
        });
    }

    protected function casts(): array
    {
        return ['values' => 'array', 'revision' => 'integer'];
    }
}
