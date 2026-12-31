<?php

namespace App\Http\Controllers;

use App\Support\Investigate\Investigation;
use App\Support\Investigate\OutsideLookup;
use App\Support\Investigate\Subject;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Validation\Rule;

/** The Investigate report over the API. The same report, scope, masking and limits as the panel page. */
class InvestigateController extends Controller
{
    public function show(Request $request, Investigation $investigation): JsonResponse
    {
        Investigation::requireEnabled();
        $data = $request->validate(['q' => ['required', 'string', 'max:'.Subject::MAXIMUM_INPUT], 'window' => ['sometimes', Rule::in(array_keys(Investigation::WINDOWS))]]);

        return response()->json(['data' => $investigation->report($request->user(), Subject::parse($data['q']), $data['window'] ?? null, $request->ip())]);
    }

    public function lookup(Request $request, OutsideLookup $lookup): JsonResponse
    {
        OutsideLookup::requireEnabled();
        $data = $request->validate(['q' => ['required', 'string', 'max:'.Subject::MAXIMUM_INPUT]]);
        $operation = $lookup->request($request->user(), Subject::parse($data['q']), $request->ip());

        return response()->json(['data' => ['operation_id' => $operation->id, 'status' => $operation->status]], 202);
    }
}
