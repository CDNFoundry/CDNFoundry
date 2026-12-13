<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Model;

class RateWindowReport extends Model
{
    use BindsIntegerRouteKeys;

    protected $guarded = [];

    public $timestamps = false;

    protected function casts(): array
    {
        return ['reported_at' => 'datetime'];
    }
}
