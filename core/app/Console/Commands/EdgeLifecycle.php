<?php

namespace App\Console\Commands;

use App\Actions\EvaluateEndpointPublication;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Models\AuditLog;
use App\Models\ChangeLogSegment;
use App\Models\DnsCluster;
use App\Models\DomainEdgeCell;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;
use App\Models\Operation;
use App\Models\PlatformDnsDeployment;
use App\Models\PlatformDnsSetting;
use App\Support\PlatformSettings;
use Illuminate\Console\Command;
use Illuminate\Support\Facades\DB;

/**
 * The control plane half of a Fleet node change. Fleet runs it on a control node over SSH, reads the one JSON line it
 * prints, and decides from it when the next step may start. It changes only the routing state of one enrolled host:
 * it never touches domains, pools, DNS records, or certificates.
 */
class EdgeLifecycle extends Command
{
    protected $signature = 'cdnf:edges:lifecycle
        {action : status, release (publish the endpoints of a PoP enrolled withdrawn), drain, undrain, or retire (delete a drained or hub host)}
        {name : Edge or hub name}';

    protected $description = 'Show or change whether DNS publishes one PoP, for a Fleet node change, and print the result as one JSON line';

    public function handle(): int
    {
        $edge = Edge::withHubs()->where('name', (string) $this->argument('name'))->first();
        $action = (string) $this->argument('action');
        if (! in_array($action, ['status', 'release', 'drain', 'undrain', 'retire'], true)) {
            return $this->refuse('unknown_action', 'The action must be status, release, drain, undrain, or retire.');
        }
        if ($edge === null) {
            if ($action === 'retire') {
                // Retiring is repeatable: a host that is already gone has nothing left to delete.
                return $this->answer(['name' => $this->argument('name'), 'retired' => true, 'already_absent' => true]);
            }

            return $this->refuse('edge_not_found', 'No enrolled edge or hub has this name.');
        }

        return match ($action) {
            'status' => $this->answer($this->status($edge)),
            'release' => $this->release($edge),
            'drain' => $this->drain($edge),
            'undrain' => $this->undrain($edge),
            'retire' => $this->retire($edge),
        };
    }

    /** @return array<string, mixed> */
    private function status(Edge $edge): array
    {
        $edge->refresh();
        $fresh = $edge->controlLinkFresh();
        $cells = $edge->cells()->whereNotNull('edge_pool_id')->where('drained', false)->get(['status']);
        $endpoints = EdgePoolEndpoint::query()->with('pool')->where('edge_id', $edge->id)->orderBy('id')->get();
        $settings = PlatformDnsSetting::query()->find(1);
        $clusters = DnsCluster::query()->where('enabled', true)->where('last_health_status', 'healthy')->pluck('id');
        $deployed = $clusters->isEmpty() ? null : (int) PlatformDnsDeployment::query()->whereIn('dns_cluster_id', $clusters)->where('status', 'succeeded')->min('deployed_revision');
        $routingRevision = (int) ($settings->revision ?? 0);

        return [
            'id' => $edge->id,
            'name' => $edge->name,
            'kind' => $edge->kind,
            'enabled' => $edge->enabled,
            'drained' => $edge->drained,
            'registered' => $edge->registered_at !== null && $edge->identity_revoked_at === null,
            'heartbeat_fresh' => $fresh,
            'heartbeat_age_seconds' => $edge->last_heartbeat_at === null ? null : max(0, (int) $edge->last_heartbeat_at->diffInSeconds(now())),
            'listener_ready' => ($edge->capacity['listener_ready'] ?? false) === true,
            'cells_assigned' => $cells->count(),
            'cells_ready' => $cells->where('status', 'ready')->count(),
            // A domain whose configuration this host has not acknowledged yet would answer with an error if traffic came now.
            'domains_pending' => DomainEdgeCell::query()->where('edge_id', $edge->id)->whereIn('state', ['deploying', 'failed'])->count(),
            'domains_assigned' => DomainEdgeCell::query()->where('edge_id', $edge->id)->count(),
            'endpoints' => $endpoints->map(fn (EdgePoolEndpoint $endpoint): array => [
                'pool' => self::poolOf($endpoint)->name,
                'anycast' => self::poolOf($endpoint)->isSimpleAnycast(),
                'withdrawn' => $endpoint->withdrawn,
                'published' => $endpoint->dns_published,
                'reason' => $endpoint->withdrawn ? 'withdrawn' : $endpoint->readinessReason(),
                // The other PoPs DNS publishes for this pool: removing this one must leave at least one.
                'other_published' => EdgePoolEndpoint::query()->where('edge_pool_id', $endpoint->edge_pool_id)->where('edge_id', '!=', $edge->id)
                    ->where('withdrawn', false)->where('dns_published', true)->count(),
            ])->all(),
            'routing' => [
                'revision' => $routingRevision,
                'deployed_revision' => $deployed,
                'published' => $deployed !== null && $deployed >= $routingRevision
                    && ! Operation::query()->where('type', ReconcilePlatformDnsIdentity::ROUTING_OPERATION)->whereIn('status', ['pending', 'running'])->exists(),
                'ttl_seconds' => (int) ($settings->default_ttl ?? 300),
            ],
            'heartbeat_fresh_seconds' => app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'),
            'dns' => $edge->capacity['dns'] ?? null,
            'change_log' => [
                'verified_sequence' => $edge->change_log_verified_sequence === null ? null : (int) $edge->change_log_verified_sequence,
                'head_sequence' => (int) (ChangeLogSegment::query()->max('last_sequence') ?? 0),
            ],
        ];
    }

    private function release(Edge $edge): int
    {
        if ($edge->isHub()) {
            return $this->refuse('hub_has_no_endpoint', 'A hub serves no traffic and has no endpoint to publish.');
        }
        $released = DB::transaction(function () use ($edge): int {
            $endpoints = EdgePoolEndpoint::query()->where('edge_id', $edge->id)->where('withdrawn', true)->lockForUpdate()->get();
            foreach ($endpoints as $endpoint) {
                // A new revision makes the gateway bind the addresses and acknowledge them before DNS publishes them.
                $endpoint->update(['withdrawn' => false, 'revision' => $endpoint->revision + 1, 'gateway_state' => 'pending', 'readiness_reason' => 'gateway_not_acknowledged']);
                AuditLog::record(null, 'edge.pool_endpoint_updated', $endpoint, ['revision' => $endpoint->revision, 'source' => 'fleet', 'change' => 'release']);
            }

            return $endpoints->count();
        });
        $this->publish();

        return $this->answer(['name' => $edge->name, 'released_endpoints' => $released] + ['status' => $this->status($edge)]);
    }

    private function drain(Edge $edge): int
    {
        if (! $edge->isHub()) {
            $sole = EdgePoolEndpoint::query()->with('pool')->where('edge_id', $edge->id)->where('withdrawn', false)->where('dns_published', true)->get()
                ->filter(fn (EdgePoolEndpoint $endpoint): bool => ! self::poolOf($endpoint)->isSimpleAnycast() && ! EdgePoolEndpoint::query()
                    ->where('edge_pool_id', $endpoint->edge_pool_id)->where('edge_id', '!=', $edge->id)->where('withdrawn', false)->where('dns_published', true)->exists());
            if (! $edge->drained && $sole->isNotEmpty()) {
                return $this->refuse('last_published_endpoint', 'DNS publishes no other PoP for the pool '.$sole->map(fn (EdgePoolEndpoint $endpoint): string => self::poolOf($endpoint)->name)->implode(', ').'. Add and release another PoP first.');
            }
        }
        $this->setDrained($edge, true);

        return $this->answer(['name' => $edge->name, 'drained' => true] + ['status' => $this->status($edge)]);
    }

    private function undrain(Edge $edge): int
    {
        $this->setDrained($edge, false);

        return $this->answer(['name' => $edge->name, 'drained' => false] + ['status' => $this->status($edge)]);
    }

    private function retire(Edge $edge): int
    {
        if (! $edge->isHub() && ! $edge->drained) {
            return $this->refuse('not_drained', 'Drain the PoP and wait for DNS to stop publishing it before it is retired.');
        }
        DB::transaction(function () use ($edge): void {
            AuditLog::record(null, 'edge.deleted', $edge, ['source' => 'fleet']);
            $edge->delete();
        });
        $this->publish();

        return $this->answer(['name' => $edge->name, 'retired' => true]);
    }

    private function setDrained(Edge $edge, bool $drained): void
    {
        if ($edge->drained !== $drained) {
            DB::transaction(function () use ($edge, $drained): void {
                $edge->update(['drained' => $drained]);
                AuditLog::record(null, $drained ? 'edge.drain' : 'edge.undrain', $edge, ['source' => 'fleet']);
            });
        }
        $this->publish();
    }

    /** Decide publication now instead of at the next heartbeat, and queue one coalesced render of the platform zone. */
    private function publish(): void
    {
        EvaluateEndpointPublication::execute();
        ReconcilePlatformDnsIdentity::dispatchForRoutingChange();
    }

    /** @param array<string, mixed> $payload */
    private function answer(array $payload): int
    {
        $this->line(json_encode(['ok' => true] + $payload, JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR));

        return self::SUCCESS;
    }

    private function refuse(string $code, string $message): int
    {
        $this->line(json_encode(['ok' => false, 'error' => $code, 'message' => $message], JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR));

        return self::FAILURE;
    }

    private static function poolOf(EdgePoolEndpoint $endpoint): EdgePool
    {
        /** @var EdgePool $pool */
        $pool = $endpoint->pool;

        return $pool;
    }
}
