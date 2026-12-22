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
 * Serves the purge log to hubs and to the edges that follow it. A request reads PostgreSQL and the cache hint and nothing else,
 * and a long poll waits only for the next purge, at most the configured number of seconds. A response is signed, so
 * an agent verifies it and trusts nothing about this server.
 */
class PurgeLogController extends Controller
{
    /**
     * Also answers while the setting is off: purges already written stay readable, so turning the setting off loses
     * none, and an agent can always learn that nothing is left to read.
     */
    public function entries(Request $request): JsonResponse|Response
    {
        $data = $request->validate([
            'after' => ['sometimes', 'integer', 'min:0'],
            'wait' => ['sometimes', 'integer', 'min:0'],
            'limit' => ['sometimes', 'integer', 'min:1'],
        ]);
        $after = (int) ($data['after'] ?? 0);
        $wait = min((int) ($data['wait'] ?? 0), (int) config('change_log.purge_log.wait_maximum_seconds'));
        $limit = min((int) ($data['limit'] ?? PHP_INT_MAX), app(PlatformSettings::class)->integer('purge_log', 'entries_per_response'));
        $deadline = microtime(true) + $wait;
        $generation = PurgeLog::generation();
        if ($wait > 0 && ! PurgeLog::hasNewer($after)) {
            for ($round = 1; microtime(true) < $deadline; $round++) {
                usleep((int) config('change_log.purge_log.poll_interval_milliseconds') * 1000);
                $current = PurgeLog::generation();
                // The counter is only a hint, so the database is also asked about once a second.
                if (($current !== $generation || $round % 10 === 0) && PurgeLog::hasNewer($after)) {
                    break;
                }
                $generation = $current;
            }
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
        PurgeLog::note($edge, (int) $data['sequence']);
        $settled = PurgeLog::settle();

        return response()->json(['data' => ['applied_sequence' => (int) $edge->purge_log_applied_sequence, 'settled' => $settled]]);
    }
}
