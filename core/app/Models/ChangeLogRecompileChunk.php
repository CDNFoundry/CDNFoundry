<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/** A range of domain ids of one recompile, compiled by one job. */
class ChangeLogRecompileChunk extends Model
{
    use BindsIntegerRouteKeys;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['finished_at' => 'datetime'];
    }

    /** @return BelongsTo<ChangeLogRecompile, $this> */
    public function recompile(): BelongsTo
    {
        return $this->belongsTo(ChangeLogRecompile::class, 'recompile_id');
    }
}
