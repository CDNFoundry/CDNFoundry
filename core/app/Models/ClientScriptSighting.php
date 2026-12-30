<?php

namespace App\Models;

use App\Models\Concerns\BindsIntegerRouteKeys;
use Illuminate\Database\Eloquent\Attributes\Fillable;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;

/** One script or connection a browser reported on one page of a domain. Rebuildable from telemetry apart from `approved_at`, the time it was acknowledged. */
#[Fillable(['domain_id', 'kind', 'page_path', 'resource', 'first_seen_at', 'last_seen_at', 'approved_at', 'source'])]
class ClientScriptSighting extends Model
{
    use BindsIntegerRouteKeys;

    protected function casts(): array
    {
        return ['first_seen_at' => 'datetime', 'last_seen_at' => 'datetime', 'approved_at' => 'datetime'];
    }

    public function domain(): BelongsTo
    {
        return $this->belongsTo(Domain::class);
    }

    /** @return array{id: int, kind: string, page: string, resource: string, first_seen_at: string, last_seen_at: string, status: string, review: string, acknowledged_at: ?string, approved_at: ?string} */
    public function toListing(): array
    {
        $acknowledged = $this->approved_at?->toIso8601String();

        // `status` and `approved_at` keep their earlier values for existing clients.
        return [
            'id' => $this->id, 'kind' => $this->kind, 'page' => $this->page_path, 'resource' => $this->resource,
            'first_seen_at' => $this->first_seen_at->toIso8601String(), 'last_seen_at' => $this->last_seen_at->toIso8601String(),
            'status' => $acknowledged === null ? 'new' : 'approved', 'approved_at' => $acknowledged,
            'review' => $acknowledged === null ? 'new' : 'acknowledged', 'acknowledged_at' => $acknowledged,
        ];
    }
}
