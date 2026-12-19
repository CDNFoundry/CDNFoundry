<?php

namespace App\Models;

use Illuminate\Database\Eloquent\Model;

/** One shared sealing key. Certificate keys are sealed to its public half; hosts open it with the private half. */
class TlsKeyEpoch extends Model
{
    protected $guarded = [];

    protected $hidden = ['private_key_ciphertext'];

    protected function casts(): array
    {
        return ['private_key_ciphertext' => 'encrypted'];
    }
}
