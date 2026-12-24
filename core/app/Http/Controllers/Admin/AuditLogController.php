<?php

namespace App\Http\Controllers\Admin;

use App\Http\Controllers\Controller;
use App\Models\AuditLog;
use App\Support\Audit\AuditChain;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Resources\Json\AnonymousResourceCollection;
use Illuminate\Http\Resources\Json\JsonResource;

class AuditLogController extends Controller
{
    public function __invoke(): AnonymousResourceCollection
    {
        return JsonResource::collection(AuditLog::query()->latest('id')->cursorPaginate(50));
    }

    /** Where the audit chain stands: its head, the last full check, and the broken place when there is one. */
    public function chain(): JsonResponse
    {
        return response()->json(['data' => AuditChain::status()]);
    }
}
