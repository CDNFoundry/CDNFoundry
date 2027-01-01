<?php

namespace App\Models;

use App\Actions\AppendEdgeLocationEntries;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Models\Scopes\ServingEdgesScope;
use App\Support\PlatformSettings;
use App\Support\Protection\ProtectedAction;
use App\Support\Protection\Protection;
use App\Support\SharedKeyEpochs;
use Carbon\CarbonImmutable;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Concerns\HasUuids;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\HasMany;

class Edge extends Model
{
    /** Production Compose runs exactly this many cells per PoP, so the API accepts no other count. */
    public const CELL_SLOT_COUNT = 8;

    use HasUuids;

    /** An unused bootstrap token stops working after this many hours. */
    public const BOOTSTRAP_TOKEN_HOURS = 24;

    /**
     * How long a PoP whose gateway is up may take to load a new configuration before its listener counts as not ready.
     * Until then it keeps serving the previous valid map, and its endpoints stay published.
     */
    public const LISTENER_CONVERGENCE_SECONDS = 120;

    protected $guarded = [];

    protected $hidden = ['bootstrap_token_hash', 'identity_hash', 'identity_csr_hash', 'identity_certificate', 'pending_identity_certificate', 'pending_identity_csr_hash', 'identity_addresses'];

    public const KIND_POP = 'pop';

    /** A regional hub: it relays the change log and holds no cells, so no serving query includes it. */
    public const KIND_HUB = 'hub';

    /**
     * A DNS-only host: its agent installs the transfer key and catalog zone and pulls changed zones. It holds no cells
     * and no serving query includes it.
     */
    public const KIND_DNS = 'dns';

    /** The country and continent of a DNS node enrolled without a location. */
    public const UNPLACED_CODE = 'ZZ';

    /** The value of `change_log_source` for an agent that reads the log from the control plane. */
    public const CHANGE_LOG_SOURCE_CONTROL = 'control';

    /** A Fleet region label: the same rule Fleet applies to its inventory. */
    public const REGION_PATTERN = '/^[A-Za-z0-9][A-Za-z0-9_. -]{0,63}$/';

    /** The value of `change_log_source` for a report that names no known hub. */
    public const CHANGE_LOG_SOURCE_UNKNOWN = 'unknown';

    protected static function booted(): void
    {
        static::addGlobalScope(new ServingEdgesScope);
        static::deleting(fn () => Protection::authorize(ProtectedAction::DeleteEdge));
        // A host that loses its identity or is removed must open no key sealed from now on: rotate the shared sealing key.
        static::updated(function (Edge $edge): void {
            if ($edge->wasChanged('identity_revoked_at') && $edge->identity_revoked_at !== null) {
                SharedKeyEpochs::rotateAfterHostLoss();
            }
        });
        static::deleted(fn () => SharedKeyEpochs::rotateAfterHostLoss());
        // Where a host serves from the change log: its country and whether it serves are log objects, one entry each.
        static::saved(function (Edge $edge): void {
            if ($edge->wasRecentlyCreated || $edge->wasChanged(['country_code', 'enabled', 'drained', 'identity_revoked_at'])) {
                AppendEdgeLocationEntries::changed($edge);
            }
        });
        static::deleted(fn (Edge $edge) => AppendEdgeLocationEntries::changed($edge, removed: true));
        static::updated(function (Edge $edge): void {
            if (! $edge->wasChanged('country_code')) {
                return;
            }
            $operation = Operation::query()->create([
                'type' => 'edges.global_reconcile', 'status' => 'pending',
                'input' => ['edge_id' => $edge->id],
            ]);
            ReconcileAllEdgeDomains::dispatch($operation->id)->afterCommit();
        });
    }

    /**
     * Every enrolled host of any kind, for the identity, relay and zone transfer endpoints and the host lists.
     *
     * @return Builder<Edge>
     */
    public static function withHubs(): Builder
    {
        return self::query()->withoutGlobalScope(ServingEdgesScope::class);
    }

    public function isHub(): bool
    {
        return $this->kind === self::KIND_HUB;
    }

    public function isDnsNode(): bool
    {
        return $this->kind === self::KIND_DNS;
    }

    /** A PoP: the only kind with cells, pool endpoints and traffic. A model built without a kind is one. */
    public function isServing(): bool
    {
        return ($this->kind ?? self::KIND_POP) === self::KIND_POP;
    }

    public function cells(): HasMany
    {
        return $this->hasMany(EdgeCell::class);
    }

    /** The PoPs whose agent last reported this host as its change log source. Meaningful for a hub only. */
    public function readers(): HasMany
    {
        return $this->hasMany(self::class, 'change_log_source');
    }

    public function poolEndpoints(): HasMany
    {
        return $this->hasMany(EdgePoolEndpoint::class);
    }

    public function artifacts(): HasMany
    {
        return $this->hasMany(EdgeArtifact::class);
    }

    public function domainCells(): HasMany
    {
        return $this->hasMany(DomainEdgeCell::class);
    }

    public function tasks(): HasMany
    {
        return $this->hasMany(EdgeTask::class);
    }

    public function rolloutEdges(): HasMany
    {
        return $this->hasMany(FleetRolloutEdge::class);
    }

    public function probeResults(): HasMany
    {
        return $this->hasMany(EdgeProbeResult::class, 'target_edge_id');
    }

    /** Whether the control plane has heard from this edge recently. Says nothing about whether it serves traffic. */
    public function controlLinkFresh(): bool
    {
        return $this->last_heartbeat_at?->gte(now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'))) ?? false;
    }

    /**
     * Whether other PoPs can reach this edge's listeners, from their recent probes: true when most succeed, false when
     * most fail, null when too few vantage points have reported to say. Independent of the heartbeat.
     */
    public function servingByProbes(): ?bool
    {
        $settings = app(PlatformSettings::class);
        $results = $this->probeResults()
            ->where('checked_at', '>=', now()->subSeconds($settings->integer('edge_runtime', 'probe_result_max_age_seconds')))
            ->whereHas('observer', fn ($query) => $query->where('enabled', true)->whereNull('identity_revoked_at'))
            ->get(['ok']);
        if ($results->count() < $settings->integer('edge_runtime', 'probe_min_vantage_points')) {
            return null;
        }

        return $results->where('ok', true)->count() * 2 > $results->count();
    }

    /**
     * The traffic listener as the heartbeat reports it: ready, updating (the gateway is up and still loading a change
     * for less than LISTENER_CONVERGENCE_SECONDS), not_ready, or unknown before the first heartbeat.
     */
    public function listenerState(): string
    {
        $capacity = $this->capacity ?? [];
        if (! array_key_exists('listener_ready', $capacity)) {
            return 'unknown';
        }
        if ($capacity['listener_ready'] === true) {
            return 'ready';
        }
        $since = $capacity['listener_not_ready_since'] ?? null;
        $gatewayUp = ($capacity['gateway']['ready'] ?? false) === true;
        if ($gatewayUp && is_string($since) && CarbonImmutable::parse($since)->gt(now()->subSeconds(self::LISTENER_CONVERGENCE_SECONDS))) {
            return 'updating';
        }

        return 'not_ready';
    }

    public function servingLabel(): string
    {
        return match ($this->servingByProbes()) {
            true => 'Serving',
            false => 'Not serving',
            null => 'Unknown',
        };
    }

    /** A pool on this edge promises upload scanning, so the host must run a working scanner. */
    public function expectsUploadScanner(): bool
    {
        return $this->cells()->whereHas('pool', fn (Builder $pool) => $pool->where('upload_scan_capable', true))->exists();
    }

    public function uploadScannerLabel(): string
    {
        return match ($this->capacity['upload_scanner']['ready'] ?? null) {
            true => 'Ready',
            false => 'Unavailable',
            default => 'Not reported',
        };
    }

    public function uploadScannerSignaturesAt(): ?CarbonImmutable
    {
        $time = $this->capacity['upload_scanner']['signatures_at'] ?? null;

        return is_numeric($time) ? CarbonImmutable::createFromTimestamp((int) $time) : null;
    }

    public function scopeReadyForTraffic(Builder $query): Builder
    {
        return $query->where('enabled', true)->where('drained', false)
            ->whereNull('identity_revoked_at')->whereNotNull('registered_at')
            ->where('last_heartbeat_at', '>=', now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds')))
            ->where('capacity->listener_ready', true);
    }

    protected function casts(): array
    {
        return ['enabled' => 'boolean', 'drained' => 'boolean', 'capacity' => 'array', 'origin_probe_worker_ready' => 'boolean', 'origin_probe_ipv4' => 'boolean', 'origin_probe_ipv6' => 'boolean', 'origin_probe_reported_at' => 'immutable_datetime', 'runtime_versions' => 'array', 'desired_runtime_versions' => 'array', 'runtime_versions_reported_at' => 'immutable_datetime', 'cell_slot_count' => 'integer', 'bootstrap_consumed_at' => 'immutable_datetime', 'bootstrap_expires_at' => 'immutable_datetime', 'identity_revoked_at' => 'immutable_datetime', 'identity_certificate_expires_at' => 'immutable_datetime', 'pending_identity_certificate_expires_at' => 'immutable_datetime', 'reported_identity_expires_at' => 'immutable_datetime', 'registered_at' => 'immutable_datetime', 'identity_addresses' => 'array', 'last_heartbeat_at' => 'immutable_datetime', 'change_log_source_reported_at' => 'immutable_datetime', 'purge_log_polled_at' => 'immutable_datetime'];
    }
}
