<?php

namespace App\Http\Controllers;

use App\Models\Edge;
use App\Support\ArtifactSigner;
use App\Support\PlatformSettings;
use App\Support\PurgeLog;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Http\Response;

/**
 * Serves the purge log to the edges that follow it. A request reads PostgreSQL and the cache hint and nothing else,
 * and a long poll waits only for the next purge, at most the configured number of seconds. A response is signed, so
 * an agent verifies it and trusts nothing about this server.
 */
class PurgeLogController extends Controller
{
    public function entries(Request $request): JsonResponse|Response
    {
        if (! PurgeLog::enabled()) {
            return response()->json(['error' => ['code' => 'purge_log_disabled', 'message' => 'The purge log is turned off.']], 404);
        }
        $data = $request->validate([
            'after' => ['sometimes', 'integer', 'min:0'],
            'wait' => ['sometimes', 'integer', 'min:0'],
            'limit' => ['sometimes', 'integer', 'min:1'],
        ]);
        /** @var Edge $edge */
        $edge = $request->attributes->get('edge');
        $this->noteFollower($edge, (int) ($data['after'] ?? 0));
        $after = (int) ($data['after'] ?? 0);
        $wait = min((int) ($data['wait'] ?? 0), (int) config('change_log.purge_log.wait_maximum_seconds'));
        $limit = min((int) ($data['limit'] ?? PHP_INT_MAX), app(PlatformSettings::class)->integer('purge_log', 'entries_per_response'));
        $deadline = microtime(true) + $wait;
        while (PurgeLog::head() <= $after && microtime(true) < $deadline) {
            usleep((int) config('change_log.purge_log.poll_interval_milliseconds') * 1000);
        }
        $batch = PurgeLog::batch($after, $limit);
        if ($batch === null) {
            return response('', 304);
        }

        return response()->json(['data' => $batch, 'key_rotation' => ArtifactSigner::rotation()]);
    }

    /** An edge reports the last purge it wrote to its store, which is what settles a purge. */
    public function applied(Request $request): JsonResponse
    {
        $data = $request->validate(['sequence' => ['required', 'integer', 'min:0']]);
        /** @var Edge $edge */
        $edge = $request->attributes->get('edge');
        $sequence = min((int) $data['sequence'], max(PurgeLog::databaseHead(), 0));
        if ($edge->purge_log_applied_sequence === null || $sequence > (int) $edge->purge_log_applied_sequence) {
            $edge->forceFill(['purge_log_applied_sequence' => $sequence, 'purge_log_polled_at' => now()])->save();
        }
        $settled = PurgeLog::settle();

        return response()->json(['data' => ['applied_sequence' => (int) $edge->purge_log_applied_sequence, 'settled' => $settled]]);
    }

    /** Asking for the log is what enrols a host, so a host that never asks keeps receiving tasks. Writes are rare per host. */
    private function noteFollower(Edge $edge, int $after): void
    {
        $stale = $edge->purge_log_polled_at === null || $edge->purge_log_polled_at->lt(now()->subSeconds(30)->toImmutable());
        if ($stale || $edge->purge_log_applied_sequence === null) {
            $edge->forceFill(['purge_log_polled_at' => now(), 'purge_log_applied_sequence' => $edge->purge_log_applied_sequence ?? $after])->save();
        }
    }
}
