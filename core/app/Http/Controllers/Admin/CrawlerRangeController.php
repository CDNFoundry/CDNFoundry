<?php

namespace App\Http\Controllers\Admin;

use App\Http\Controllers\Controller;
use App\Jobs\RefreshCrawlerRanges;
use App\Models\AuditLog;
use App\Models\SystemSetting;
use App\Support\Crawlers\CrawlerRanges;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Validation\Rule;

/** The address lists behind verified crawlers: their state, and a download on request. */
class CrawlerRangeController extends Controller
{
    public function index(CrawlerRanges $ranges): JsonResponse
    {
        return response()->json(['data' => ['enabled' => $ranges->enabled(), 'crawlers' => $ranges->status()]]);
    }

    public function refresh(Request $request, CrawlerRanges $ranges): JsonResponse
    {
        $data = $request->validate([
            'accept_size_change' => ['sometimes', 'array', 'max:32'],
            'accept_size_change.*' => ['required', 'string', 'distinct', Rule::in(array_keys(config('crawlers.crawlers')))],
        ]);
        if (! $ranges->enabled()) {
            return response()->json(['message' => 'Verified crawlers are turned off.', 'code' => 'crawlers_unavailable'], 409);
        }
        $accept = array_values($data['accept_size_change'] ?? []);
        AuditLog::record($request->user(), 'crawler_ranges.refresh_requested', SystemSetting::query()->findOrFail('crawlers'), ['accept_size_change' => $accept], $request->ip());
        $operation = RefreshCrawlerRanges::request($accept, $request->user()->id);

        return response()->json(['data' => ['status' => 'queued', 'operation_id' => $operation->id]], 202);
    }
}
