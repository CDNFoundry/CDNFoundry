<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/**
 * A problem concluded from several measurements or from both route collections. `facts` is what was measured, `inference` what
 * is concluded from it, and `evidence` names the rows.
 *
 * @property int $id
 * @property int $network_target_id
 * @property string $kind
 * @property string $status
 * @property string|null $open_key
 * @property string $confidence
 * @property string $title
 * @property list<string> $facts
 * @property string $inference
 * @property array{measurements: list<int>, routes: list<int>, events: list<int>} $evidence
 * @property CarbonImmutable $started_at
 * @property CarbonImmutable $last_seen_at
 * @property CarbonImmutable|null $recovered_at
 * @property-read NetworkTarget $target
 */
class NetworkIncident extends Model
{
    use BindsIntegerRouteKeys;

    public const LABELS = [
        'unreachable' => 'Unreachable', 'partly_unreachable' => 'Unreachable from some places', 'family' => 'One address family fails', 'dns' => 'Name does not resolve',
        'tls' => 'TLS fails', 'latency' => 'Slower than usual', 'not_routed' => 'Not announced', 'origin' => 'Unexpected origin AS', 'rpki' => 'RPKI invalid',
    ];

    public $timestamps = false;

    protected $guarded = [];

    /** @return BelongsTo<NetworkTarget, $this> */
    public function target(): BelongsTo
    {
        return $this->belongsTo(NetworkTarget::class, 'network_target_id');
    }

    protected function casts(): array
    {
        return ['facts' => 'array', 'evidence' => 'array', 'started_at' => 'immutable_datetime', 'last_seen_at' => 'immutable_datetime', 'recovered_at' => 'immutable_datetime'];
    }
}
