<?php

namespace App\Http\Controllers\Admin;

use App\Http\Controllers\Controller;
use App\Models\PlatformFreeze;
use App\Support\Protection\Freeze;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;

class FreezeController extends Controller
{
    public function show(): JsonResponse
    {
        return $this->respond(Freeze::current());
    }

    public function store(Request $request): JsonResponse
    {
        $reason = $request->validate(['reason' => ['required', 'string', 'max:500']])['reason'];

        return $this->respond(Freeze::set($reason, 'api', $request->user(), $request->ip()), 201);
    }

    public function destroy(Request $request): JsonResponse
    {
        Freeze::lift('api', $request->user(), $request->ip());

        return $this->respond(null);
    }

    private function respond(?PlatformFreeze $freeze, int $status = 200): JsonResponse
    {
        return response()->json(['data' => [
            'frozen' => $freeze !== null, 'reason' => $freeze?->reason, 'source' => $freeze?->source, 'frozen_at' => $freeze?->frozen_at?->toIso8601String(),
        ]], $status);
    }
}
