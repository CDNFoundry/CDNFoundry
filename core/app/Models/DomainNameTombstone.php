<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Model;

class DomainNameTombstone extends Model
{
    use BindsIntegerRouteKeys;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['deprovisioned_at' => 'immutable_datetime', 'reclaim_after' => 'immutable_datetime'];
    }
}
