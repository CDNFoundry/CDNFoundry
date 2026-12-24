<?php

namespace App\Models;

use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;

/**
 * The last valid address list of one crawler. It is derived from the operator's file and can be downloaded again.
 *
 * @property string $crawler
 * @property ?list<string> $prefixes canonical CIDR strings
 * @property int $prefix_count
 * @property ?CarbonImmutable $fetched_at the last successful read
 * @property ?CarbonImmutable $changed_at
 * @property ?CarbonImmutable $attempted_at
 * @property ?string $failure why the last attempt was refused
 */
class CrawlerRange extends Model
{
    public $timestamps = false;

    public $incrementing = false;

    protected $primaryKey = 'crawler';

    protected $keyType = 'string';

    protected $guarded = [];

    protected function casts(): array
    {
        return ['prefixes' => 'array', 'fetched_at' => 'immutable_datetime', 'changed_at' => 'immutable_datetime', 'attempted_at' => 'immutable_datetime'];
    }
}
