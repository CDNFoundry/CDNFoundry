<?php

namespace App\Http\Controllers\Admin;

use App\Actions\AssignCellToPool;
use App\Actions\CreatePoolEndpoint;
use App\Actions\UpdateEdgePool;
use App\Http\Controllers\Controller;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Models\AuditLog;
use App\Models\DomainEdgeCell;
use App\Models\DomainEdgePlacement;
use App\Models\Edge;
use App\Models\EdgeCell;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;
use App\Models\EmergencyMode;
use App\Support\CompressionPolicy;
use App\Support\EdgePoolEndpointData;
use App\Support\EdgePoolRoutingData;
use App\Support\ServingGuard;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Validation\Rule;

class EdgePoolController extends Controller
{
    public function index()
    {
        return response()->json(['data' => EdgePool::query()->orderBy('id')->cursorPaginate(100)]);
    }

    public function show(EdgePool $pool): JsonResponse
    {
        $pool->load(['endpoints.edge', 'endpoints.pool']);

        return response()->json(['data' => [...$pool->toArray(), 'routing_status' => $pool->routingStatus()]]);
    }

    public function storeEndpoint(Request $request, EdgePool $pool, Edge $edge): JsonResponse
    {
        $endpoint = app(CreatePoolEndpoint::class)->handle($pool, $edge, $request->all(), $request->user(), $request->ip());
        $operation = ReconcilePlatformDnsIdentity::dispatchForRoutingChange($request->user()->id);

        return response()->json(['data' => $endpoint->load(['edge', 'pool']), 'operation_id' => $operation?->id], 202);
    }

    public function updateEndpoint(Request $request, EdgePool $pool, EdgePoolEndpoint $endpoint): JsonResponse
    {
        abort_unless($endpoint->edge_pool_id === $pool->id, 404);
        abort_if($pool->isSimpleAnycast(), 409, 'Simple Anycast participation is managed by cell assignment.');
        $data = EdgePoolEndpointData::validate(array_merge($endpoint->only(['ipv4', 'ipv6', 'withdrawn']), $request->all()), $endpoint, $pool);
        $confirmation = $request->validate(['confirm_name' => ['nullable', 'string', 'max:253']])['confirm_name'] ?? null;
        $edge = Edge::query()->findOrFail($endpoint->edge_id);
        ServingGuard::apply(fn () => ServingGuard::impact(['endpoints' => [$endpoint->id => $data]]), $endpoint, $edge->name, $confirmation, $request->user(), $request->ip(), function () use ($request, $endpoint, $data): void {
            $endpoint->update([...$data, 'revision' => $endpoint->revision + 1, 'gateway_state' => 'pending', 'readiness_reason' => 'gateway_not_acknowledged']);
            AuditLog::record($request->user(), 'edge.pool_endpoint_updated', $endpoint, ['revision' => $endpoint->revision], $request->ip());
        });
        $operation = ReconcilePlatformDnsIdentity::dispatchForRoutingChange($request->user()->id);

        return response()->json(['data' => $endpoint->refresh()->load(['edge', 'pool']), 'operation_id' => $operation?->id], 202);
    }

    public function destroyEndpoint(Request $request, EdgePool $pool, EdgePoolEndpoint $endpoint): JsonResponse
    {
        abort_unless($endpoint->edge_pool_id === $pool->id, 404);
        abort_if($pool->isSimpleAnycast(), 409, 'Unassign the final Anycast cell on this edge to remove its participation.');
        abort_unless($endpoint->withdrawn, 409, 'Withdraw the endpoint before deleting it.');
        DB::transaction(function () use ($request, $endpoint): void {
            AuditLog::record($request->user(), 'edge.pool_endpoint_deleted', $endpoint, [], $request->ip());
            $endpoint->delete();
        });
        ReconcilePlatformDnsIdentity::dispatchForRoutingChange();

        return response()->json(null, 204);
    }

    public function store(Request $request): JsonResponse
    {
        $data = $request->validate([
            'name' => ['required', 'string', 'max:100', 'unique:edge_pools'], 'kind' => ['required', 'in:shared,reserved,quarantine,dedicated'],
            'minimum_ready_cells' => ['sometimes', 'integer', 'between:1,32'], 'replicas_per_edge' => ['sometimes', 'integer', 'between:1,3'],
            'maximum_domains_per_cell' => ['sometimes', 'integer', 'between:1,100000'],
            'cache_profile' => ['sometimes', 'in:small,standard,large,streaming'],
            'compression_profile' => ['sometimes', 'in:off,standard,maximum_savings'],
            'waf_capable' => ['sometimes', 'boolean'], 'waf_runtime_version' => ['nullable', 'string', 'max:80'], 'upload_scan_capable' => ['sometimes', 'boolean'],
        ]);
        $data = [...$data, ...EdgePoolRoutingData::validate(array_merge(['routing_mode' => 'geo_unicast', 'anycast_ipv4' => null, 'anycast_ipv6' => null], $request->only(['routing_mode', 'anycast_ipv4', 'anycast_ipv6'])))];
        abort_if(($data['replicas_per_edge'] ?? 1) > 1 && ! in_array($data['kind'], ['reserved', 'dedicated'], true), 422, 'Replicated placement is limited to reserved and dedicated pools.');
        abort_unless(CompressionPolicy::allowedForKind($data['compression_profile'] ?? 'standard', $data['kind']), 422, 'Maximum-savings compression is limited to reserved and dedicated pools.');
        abort_if(($data['waf_capable'] ?? false) && blank($data['waf_runtime_version'] ?? null), 422, 'A pinned WAF runtime version is required for a WAF-capable pool.');
        abort_if(EdgePool::query()->count() >= 32, 409, 'The deployment has reached the bounded 32-pool limit.');
        $pool = DB::transaction(function () use ($data, $request): EdgePool {
            $pool = EdgePool::query()->create([...$data, 'enabled' => false]);
            AuditLog::record($request->user(), 'edge.pool_created', $pool, ['kind' => $pool->kind], $request->ip());

            return $pool;
        });

        return response()->json(['data' => $pool], 201);
    }

    public function update(Request $request, EdgePool $pool): JsonResponse
    {
        $data = $request->validate([
            'name' => ['sometimes', 'string', 'max:100', Rule::unique('edge_pools')->ignore($pool)],
            'minimum_ready_cells' => ['sometimes', 'integer', 'between:1,32'], 'replicas_per_edge' => ['sometimes', 'integer', 'between:1,3'],
            'maximum_domains_per_cell' => ['sometimes', 'integer', 'between:1,100000'],
            'cache_profile' => ['sometimes', 'in:small,standard,large,streaming'],
            'compression_profile' => ['sometimes', 'in:off,standard,maximum_savings'],
            'waf_capable' => ['sometimes', 'boolean'], 'waf_runtime_version' => ['nullable', 'string', 'max:80'],
            'upload_scan_capable' => ['sometimes', 'boolean'],
        ]);
        $routing = EdgePoolRoutingData::validate($request->only(['routing_mode', 'anycast_ipv4', 'anycast_ipv6']), $pool, true);
        $confirmation = $request->validate(['confirm_name' => ['nullable', 'string', 'max:253']])['confirm_name'] ?? null;
        $operation = UpdateEdgePool::run($pool, $data, $routing, $request->user(), $request->ip(), $confirmation);
        if ($operation !== null) {
            return response()->json(['data' => ['pool' => $pool->refresh(), 'operation_id' => $operation->id, 'status' => $operation->status]], 202);
        }

        return response()->json(['data' => $pool->refresh()]);
    }

    public function destroy(Request $request, EdgePool $pool): JsonResponse
    {
        abort_if($pool->enabled, 409, 'Disable the service pool before deleting it.');
        abort_if($pool->cells()->exists(), 409, 'Unassign every cell before deleting the service pool.');
        abort_if($pool->endpoints()->exists(), 409, 'Remove every Geo-Unicast endpoint before deleting the service pool.');
        abort_if(DomainEdgePlacement::query()->where('active_pool_id', $pool->id)->orWhere('target_pool_id', $pool->id)->exists(), 409, 'Move every domain away from the service pool before deleting it.');
        abort_if(EmergencyMode::query()->where('target_type', 'pool')->where('target_id', (string) $pool->id)->where('active', true)->exists(), 409, 'End maintenance before deleting the service pool.');
        DB::transaction(function () use ($request, $pool): void {
            AuditLog::record($request->user(), 'edge.pool_deleted', $pool, ['kind' => $pool->kind], $request->ip());
            $pool->delete();
        });

        return response()->json(null, 204);
    }

    public function assignCell(Request $request, EdgePool $pool, EdgeCell $cell): JsonResponse
    {
        $request->validate([
            'service_ipv4' => ['prohibited'],
            'service_ipv6' => ['prohibited'],
        ]);
        $operation = app(AssignCellToPool::class)->handle($pool, $cell, $request->user(), $request->ip());

        return response()->json(['data' => ['operation_id' => $operation->id, 'cell_id' => $cell->id, 'pool_id' => $pool->id]], 202);
    }

    public function unassignCell(Request $request, EdgePool $pool, EdgeCell $cell): JsonResponse
    {
        abort_unless($cell->edge_pool_id === $pool->id, 404);
        abort_if(DomainEdgeCell::query()->where(fn ($query) => $query->where('active_cell_id', $cell->id)->orWhere('target_cell_id', $cell->id))->exists(), 409, 'Move all domain placements away from the cell before unassigning it.');
        abort_if($pool->enabled && $pool->cells()->where('edge_id', $cell->edge_id)->where('id', '!=', $cell->id)->count() < $pool->minimum_ready_cells, 409, 'Disable the pool before removing a cell required by its minimum-ready policy.');
        $confirmation = $request->validate(['confirm_name' => ['nullable', 'string', 'max:253']])['confirm_name'] ?? null;
        // Taking a cell out of its pool ends its participation just as draining it does.
        $impact = fn () => ServingGuard::impact(['cells' => [$cell->id => ['drained' => true]]]);
        ServingGuard::apply($impact, $cell, $cell->name, $confirmation, $request->user(), $request->ip(), function () use ($request, $pool, $cell): void {
            $pool = EdgePool::query()->lockForUpdate()->findOrFail($pool->id);
            $cell = EdgeCell::query()->lockForUpdate()->findOrFail($cell->id);
            abort_unless($cell->edge_pool_id === $pool->id, 404);
            $cell->update(['edge_pool_id' => null, 'status' => 'unassigned']);
            if ($pool->isSimpleAnycast() && ! $pool->cells()->where('edge_id', $cell->edge_id)->exists()) {
                $endpoint = $pool->endpoints()->where('edge_id', $cell->edge_id)->first();
                if ($endpoint !== null) {
                    AuditLog::record($request->user(), 'edge.pool_endpoint_deleted', $endpoint, ['source' => 'last_cell_unassigned'], $request->ip());
                    $endpoint->delete();
                }
            }
            $pool->update(['revision' => $pool->revision + 1]);
            AuditLog::record($request->user(), 'edge.pool_cell_unassigned', $cell, ['pool_id' => $pool->id], $request->ip());
        });
        ReconcilePlatformDnsIdentity::dispatchForRoutingChange();

        return response()->json(null, 204);
    }

    public function state(Request $request, EdgePool $pool, string $state): JsonResponse
    {
        if ($state === 'enable') {
            $endpoints = $pool->endpoints()->get();
            abort_if($endpoints->isEmpty(), 409, 'At least one participating edge endpoint is required before the pool can be enabled.');
            $incomplete = $endpoints->contains(fn (EdgePoolEndpoint $endpoint): bool => (! $pool->isSimpleAnycast() && ! filled($endpoint->ipv4) && ! filled($endpoint->ipv6))
                || $endpoint->edge->cells()->where('edge_pool_id', $pool->id)->count() < $pool->minimum_ready_cells);
            abort_if($incomplete, 409, 'Every participating edge requires a valid service endpoint and enough participating cells before the pool can be enabled.');
        } else {
            abort_if(DomainEdgePlacement::query()->where('active_pool_id', $pool->id)->orWhere('target_pool_id', $pool->id)->exists(), 409, 'A pool with active or target placements cannot be disabled.');
        }
        $confirmation = $request->validate(['confirm_name' => ['nullable', 'string', 'max:253']])['confirm_name'] ?? null;
        $impact = fn () => ServingGuard::impact($state === 'enable' ? [] : ['pools' => [$pool->id => ['enabled' => false]]]);
        ServingGuard::apply($impact, $pool, $pool->name, $confirmation, $request->user(), $request->ip(), function () use ($request, $pool, $state): void {
            $pool->update(['enabled' => $state === 'enable', 'revision' => $pool->revision + 1]);
            AuditLog::record($request->user(), 'edge.pool_'.$state.'d', $pool, ['revision' => $pool->revision], $request->ip());
        });
        ReconcilePlatformDnsIdentity::dispatchForRoutingChange();

        return response()->json(['data' => $pool]);
    }

    public function enable(Request $request, EdgePool $pool): JsonResponse
    {
        return $this->state($request, $pool, 'enable');
    }

    public function disable(Request $request, EdgePool $pool): JsonResponse
    {
        return $this->state($request, $pool, 'disable');
    }
}
