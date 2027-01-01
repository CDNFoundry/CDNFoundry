<?php

namespace App\Http\Controllers;

use App\Models\DnsRecord;
use App\Models\Domain;
use App\Models\Operation;
use App\Models\OriginPool;
use App\Support\LoadBalancing;
use App\Support\OriginData;
use App\Support\OriginPoolData;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Gate;

/** Origin pools of a domain, and the pools a proxied record uses. */
class OriginPoolController extends Controller
{
    public function index(Domain $domain): JsonResponse
    {
        Gate::authorize('view', $domain);
        $page = $domain->originPools()->with('origins')->orderBy('id')->cursorPaginate(50);

        return response()->json([
            'data' => collect($page->items())->map(fn (OriginPool $pool): array => OriginPoolData::present($pool))->all(),
            'next_cursor' => $page->nextCursor()?->encode(),
            'available' => LoadBalancing::enabled(),
            'limits' => [
                'pools_per_domain' => OriginPoolData::MAX_POOLS_PER_DOMAIN, 'pools_per_record' => OriginPoolData::MAX_POOLS_PER_RECORD,
                'origins_per_pool' => OriginPoolData::MAX_ORIGINS_PER_POOL,
            ],
        ]);
    }

    public function show(Domain $domain, int $pool): JsonResponse
    {
        Gate::authorize('view', $domain);

        return response()->json(['data' => OriginPoolData::present($this->pool($domain, $pool)->load('origins'))]);
    }

    public function store(Request $request, Domain $domain): JsonResponse
    {
        Gate::authorize('update', $domain);
        [$pool, $operation] = LoadBalancing::savePool($domain, null, $request->all(), $request->user(), $request->ip());

        return $this->saved($request, $pool, $operation, 201);
    }

    public function update(Request $request, Domain $domain, int $pool): JsonResponse
    {
        Gate::authorize('update', $domain);
        [$saved, $operation] = LoadBalancing::savePool($domain, $this->pool($domain, $pool), $request->all(), $request->user(), $request->ip());

        return $this->saved($request, $saved, $operation, 200);
    }

    public function destroy(Request $request, Domain $domain, int $pool): JsonResponse
    {
        Gate::authorize('update', $domain);
        LoadBalancing::deletePool($domain, $this->pool($domain, $pool), $request->user(), $request->ip());

        return response()->json(null, 204);
    }

    public function assignment(Domain $domain, DnsRecord $record): JsonResponse
    {
        abort_unless($record->domain_id === $domain->id, 404);
        Gate::authorize('view', $domain);
        abort_unless($record->mode === 'proxied', 409, 'The DNS record is not proxied.');

        return response()->json(['data' => $record->load_balancing, 'available' => LoadBalancing::enabled()]);
    }

    public function assign(Request $request, Domain $domain, DnsRecord $record): JsonResponse
    {
        abort_unless($record->domain_id === $domain->id, 404);
        Gate::authorize('update', $domain);
        $operation = LoadBalancing::assign($domain, $record, $request->all(), $request->user(), $request->ip());

        return $this->assigned($record->refresh(), $operation);
    }

    public function unassign(Request $request, Domain $domain, DnsRecord $record): JsonResponse
    {
        abort_unless($record->domain_id === $domain->id, 404);
        Gate::authorize('update', $domain);
        $operation = LoadBalancing::assign($domain, $record, null, $request->user(), $request->ip());

        return $this->assigned($record->refresh(), $operation);
    }

    private function assigned(DnsRecord $record, ?Operation $operation): JsonResponse
    {
        return response()->json(['data' => $record->load_balancing, 'operation_id' => $operation?->id], $operation === null ? 200 : 202);
    }

    private function saved(Request $request, OriginPool $pool, ?Operation $operation, int $status): JsonResponse
    {
        $notice = OriginData::omissionNotice($pool->origins->values()->flatMap(fn ($origin, int $index): array => OriginData::unverifiedByOmission($request->input("origins.{$index}"), $origin->endpoint, "origins.{$index}"))->all());

        return response()->json(['data' => [...OriginPoolData::present($pool), 'operation_id' => $operation?->id], ...($notice === [] ? [] : ['meta' => $notice])], $operation === null ? $status : 202);
    }

    private function pool(Domain $domain, int $pool): OriginPool
    {
        return $domain->originPools()->findOrFail($pool);
    }
}
