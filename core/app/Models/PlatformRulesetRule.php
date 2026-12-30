<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Carbon\CarbonInterface;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/**
 * @property bool $enabled
 * @property string $action
 * @property string $mode
 * @property ?CarbonInterface $expires_at
 */
class PlatformRulesetRule extends Model
{
    use BindsIntegerRouteKeys;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['enabled' => 'boolean', 'conditions' => 'array', 'rate_limit' => 'array', 'expires_at' => 'datetime'];
    }

    public function ruleset(): BelongsTo
    {
        return $this->belongsTo(PlatformRuleset::class, 'platform_ruleset_id');
    }
}
