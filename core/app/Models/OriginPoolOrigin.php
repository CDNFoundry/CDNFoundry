<?php

namespace App\Models;

use Illuminate\Database\Eloquent\Attributes\Fillable;
use Illuminate\Database\Eloquent\Model;

/**
 * @property int $origin_pool_id
 * @property int $position
 * @property int $weight
 * @property bool $enabled
 * @property array<string, mixed> $endpoint
 */
#[Fillable(['origin_pool_id', 'position', 'weight', 'enabled', 'endpoint'])]
class OriginPoolOrigin extends Model
{
    public $timestamps = false;

    protected function casts(): array
    {
        return ['endpoint' => 'array', 'enabled' => 'boolean', 'weight' => 'integer', 'position' => 'integer'];
    }
}
