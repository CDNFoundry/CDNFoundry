<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;

/**
 * One security patch install that Fleet reported. Only the latest runs are kept.
 *
 * @property int $id
 * @property string $release
 * @property string $result
 * @property string $mode
 * @property ?string $detail
 * @property CarbonImmutable $ran_at
 */
class SecurityPatchRun extends Model
{
    use BindsIntegerRouteKeys;

    public const RESULTS = ['installed' => 'Installed', 'rolled-back' => 'Rolled back', 'not-installed' => 'Not installed', 'refused' => 'Refused'];

    public const MODES = ['automatic' => 'Automatic', 'manual' => 'Manual'];

    public const KEPT = 50;

    public $timestamps = false;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['ran_at' => 'immutable_datetime'];
    }
}
