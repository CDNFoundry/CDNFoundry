<?php

namespace App\Models;

use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\HasMany;

/** One batched recompile of every domain record into the change log, planned as chunks of domain ids. */
class ChangeLogRecompile extends Model
{
    protected $guarded = [];

    protected function casts(): array
    {
        return ['active' => 'boolean', 'started_at' => 'datetime', 'finished_at' => 'datetime'];
    }

    /** @return HasMany<ChangeLogRecompileChunk, $this> */
    public function chunks(): HasMany
    {
        return $this->hasMany(ChangeLogRecompileChunk::class, 'recompile_id');
    }
}
