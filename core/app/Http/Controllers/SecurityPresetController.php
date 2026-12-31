<?php

namespace App\Http\Controllers;

use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use App\Models\Operation;
use App\Support\SecurityPresets;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Gate;

class SecurityPresetController extends Controller
{
    public function show(Domain $domain): JsonResponse
    {
        Gate::authorize('view', $domain);

        return response()->json(['data' => [
            'user_agent' => SecurityPresets::current($domain, SecurityPresets::USER_AGENT),
            'hotlink' => SecurityPresets::current($domain, SecurityPresets::HOTLINK),
            ...collect(SecurityPresets::COMMON)->map(fn (array $definition, string $preset): ?array => SecurityPresets::current($domain, $preset))->all(),
        ]]);
    }

    public function updateUserAgent(Request $request, Domain $domain): JsonResponse
    {
        Gate::authorize('update', $domain);
        SecurityPresets::replace($domain, SecurityPresets::USER_AGENT, SecurityPresets::userAgentRules($request->all()), $request->user(), $request->ip());

        return $this->queue($request, $domain);
    }

    public function destroyUserAgent(Request $request, Domain $domain): JsonResponse
    {
        Gate::authorize('update', $domain);
        SecurityPresets::replace($domain, SecurityPresets::USER_AGENT, null, $request->user(), $request->ip());

        return $this->queue($request, $domain);
    }

    public function updateHotlink(Request $request, Domain $domain): JsonResponse
    {
        Gate::authorize('update', $domain);
        SecurityPresets::replace($domain, SecurityPresets::HOTLINK, SecurityPresets::hotlinkRules($domain, $request->all()), $request->user(), $request->ip());

        return $this->queue($request, $domain);
    }

    public function destroyHotlink(Request $request, Domain $domain): JsonResponse
    {
        Gate::authorize('update', $domain);
        SecurityPresets::replace($domain, SecurityPresets::HOTLINK, null, $request->user(), $request->ip());

        return $this->queue($request, $domain);
    }

    public function savePreset(Request $request, Domain $domain, string $preset): JsonResponse
    {
        Gate::authorize('update', $domain);
        $name = $this->common($preset);
        SecurityPresets::replace($domain, $name, SecurityPresets::commonRules($name, $request->all()), $request->user(), $request->ip());

        return $this->queue($request, $domain);
    }

    public function destroyPreset(Request $request, Domain $domain, string $preset): JsonResponse
    {
        Gate::authorize('update', $domain);
        SecurityPresets::replace($domain, $this->common($preset), null, $request->user(), $request->ip());

        return $this->queue($request, $domain);
    }

    private function common(string $slug): string
    {
        $name = collect(SecurityPresets::COMMON)->search(fn (array $definition): bool => $definition['slug'] === $slug);
        abort_unless(is_string($name), 404);

        return $name;
    }

    private function queue(Request $request, Domain $domain): JsonResponse
    {
        $operation = Operation::coalesceDomain('edge.domain_reconcile', $domain->id, $request->user()->id);
        ReconcileEdgeDomain::dispatch($domain->id)->afterCommit();

        return response()->json(['data' => ['operation_id' => $operation->id, 'status' => $operation->status]], 202);
    }
}
