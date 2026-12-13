<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Model;

class AcmeAccount extends Model
{
    use BindsIntegerRouteKeys;

    protected $guarded = [];

    protected $hidden = ['private_key_ciphertext'];

    protected function casts(): array
    {
        return ['private_key_ciphertext' => 'encrypted'];
    }
}
