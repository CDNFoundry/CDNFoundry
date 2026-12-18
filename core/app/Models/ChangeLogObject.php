<?php

namespace App\Models;

use Illuminate\Database\Eloquent\Model;

/** An immutable object named by the SHA-256 of its canonical body. */
class ChangeLogObject extends Model
{
    protected $primaryKey = 'digest';

    protected $keyType = 'string';

    public $incrementing = false;

    public $timestamps = false;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['created_at' => 'datetime'];
    }
}
