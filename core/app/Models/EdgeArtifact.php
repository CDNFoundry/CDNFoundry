<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Model;

class EdgeArtifact extends Model
{
    use BindsIntegerRouteKeys;

    protected $primaryKey = 'sequence';

    protected $guarded = [];

    protected function casts(): array
    {
        return ['payload' => 'array'];
    }
}
