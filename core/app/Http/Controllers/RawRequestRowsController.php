<?php

namespace App\Http\Controllers;

use App\Jobs\ReconcileEdgeDomain;
use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\Operation;
use App\Support\RawRequestRows;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Gate;
use Illuminate\Validation\Rule;

class RawRequestRowsController extends Controller
{
    public function show(Domain $domain): JsonResponse
    {
        Gate::authorize('view', $domain);

        return response()->json(['data' => RawRequestRows::forDomain($domain)]);
    }

    /** Administrators only, by the route and here for the panel action that calls it. */
    public function update(Request $request, Domain $domain): JsonResponse
    {
        abort_unless($request->user()?->isAdmin() === true, 403);
        $input = $request->validate([
            'mode' => ['required', Rule::in(['all', 'sampled'])],
            'sample_percent' => ['nullable', 'integer', Rule::in(RawRequestRows::PERCENTAGES)],
        ]);
        $percent = $input['mode'] === 'sampled' ? (int) ($input['sample_percent'] ?? RawRequestRows::DEFAULT_PERCENT) : null;
        $changed = DB::transaction(function () use ($request, $domain, $percent): bool {
            $locked = Domain::query()->lockForUpdate()->findOrFail($domain->id);
            if ($locked->raw_log_sample_percent === $percent) {
                return false;
            }
            $locked->update([
                'raw_log_sample_percent' => $percent,
                'raw_log_sample_ended_at' => $percent === null ? now() : null,
                'revision' => $locked->revision + 1,
            ]);
            AuditLog::record($request->user(), 'raw_request_rows.updated', $locked, ['sample_percent' => $percent, 'revision' => $locked->revision], $request->ip());

            return true;
        });
        if (! $changed) {
            return response()->json(['data' => RawRequestRows::forDomain($domain->refresh())]);
        }
        $operation = Operation::coalesceDomain('edge.domain_reconcile', $domain->id, $request->user()->id);
        ReconcileEdgeDomain::dispatch($domain->id)->afterCommit();

        return response()->json(['data' => [...RawRequestRows::forDomain($domain->refresh()), 'operation_id' => $operation->id, 'status' => $operation->status]], 202);
    }
}
