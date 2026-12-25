<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Carbon\CarbonInterface;
use Illuminate\Database\Eloquent\Model;

/**
 * A signed list of every object of the change log at one segment boundary.
 *
 * @property CarbonInterface $created_at
 */
class ChangeLogSnapshot extends Model
{
    use BindsIntegerRouteKeys;

    public $timestamps = false;

    protected $guarded = [];

    protected function casts(): array
    {
        return ['created_at' => 'datetime', 'published_at' => 'datetime', 'write_objects' => 'boolean'];
    }

    /** The kind of the objects that hold the parts of a snapshot. No log entry ever names one. */
    public const PART_KIND = 'snapshot_part';

    /** @return list<string> the digests of the parts */
    public function partDigests(): array
    {
        return array_column(json_decode($this->document, true, 16, JSON_THROW_ON_ERROR)['parts'], 'digest');
    }

    /** The signed file a reader verifies. */
    public function file(): string
    {
        return '{"digest":"'.$this->digest.'","signature":"'.$this->signature.'","document":'.$this->document.'}';
    }
}
