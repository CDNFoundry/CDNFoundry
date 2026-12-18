<?php

namespace App\Models;

use Illuminate\Database\Eloquent\Model;

/** One ordered entry of the change log: an object became this digest, or was removed (a tombstone). */
class ChangeLogEntry extends Model
{
    protected $table = 'change_log';

    protected $primaryKey = 'sequence';

    public $timestamps = false;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['tombstone' => 'boolean', 'created_at' => 'datetime'];
    }
}
