<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Model;

/** A signed cut of the log. `published_at` is set only after the segment and its objects are in the object store. */
class ChangeLogSegment extends Model
{
    use BindsIntegerRouteKeys;

    public $timestamps = false;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['created_at' => 'datetime', 'published_at' => 'datetime'];
    }

    public function objectKey(): string
    {
        return sprintf('segments/%016d-%016d.json', $this->first_sequence, $this->last_sequence);
    }
}
