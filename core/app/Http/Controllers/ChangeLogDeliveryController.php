<?php

namespace App\Http\Controllers;

use App\Jobs\PublishChangeLogSegments;
use App\Models\ChangeLogObject;
use App\Models\ChangeLogSegment;
use App\Models\ChangeLogSnapshot;
use App\Models\Edge;
use App\Support\ArtifactSigner;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Http\Response;
use Illuminate\Support\Facades\Storage;
use Throwable;

/**
 * Serves the signed change log to regional hubs, and to agents that fall back to the control region. Everything
 * served is immutable and already signed, so a reader verifies it and trusts nothing about this server. The routes
 * read PostgreSQL, or the optional object store when it is on, and nothing else: no request waits on a runtime change, and a long poll waits only for
 * the next published segment, at most the configured number of seconds.
 */
class ChangeLogDeliveryController extends Controller
{
    /** Published segments after a sequence, oldest first. A long poll answers 304 when nothing newer appears in time. */
    public function segments(Request $request): JsonResponse|Response
    {
        $data = $request->validate([
            'after' => ['sometimes', 'integer', 'min:0'],
            'wait' => ['sometimes', 'integer', 'min:0'],
            'limit' => ['sometimes', 'integer', 'min:1'],
        ]);
        $after = (int) ($data['after'] ?? 0);
        $wait = min((int) ($data['wait'] ?? 0), (int) config('change_log.delivery.wait_maximum_seconds'));
        $limit = min((int) ($data['limit'] ?? PHP_INT_MAX), (int) config('change_log.delivery.segments_per_response'));
        $deadline = microtime(true) + $wait;
        do {
            $segments = ChangeLogSegment::query()->whereNotNull('published_at')->where('first_sequence', '>', $after)
                ->orderBy('first_sequence')->limit($limit)->get(['first_sequence', 'last_sequence', 'digest', 'previous_digest']);
            if ($segments->isNotEmpty()) {
                break;
            }
            if (microtime(true) >= $deadline) {
                break;
            }
            usleep((int) config('change_log.delivery.poll_interval_milliseconds') * 1000);
        } while (true);
        $head = ChangeLogSegment::query()->whereNotNull('published_at')->orderByDesc('last_sequence')->first(['last_sequence', 'digest']);
        $tag = $head === null ? null : '"'.$head->digest.'"';
        if ($segments->isEmpty()) {
            return response('', 304)->header('ETag', $tag ?? '""');
        }

        return response()->json([
            'data' => $segments->map(fn (ChangeLogSegment $segment): array => [
                'first_sequence' => (int) $segment->first_sequence, 'last_sequence' => (int) $segment->last_sequence,
                'digest' => $segment->digest, 'previous_digest' => $segment->previous_digest,
            ])->all(),
            'head' => ['last_sequence' => (int) $head->last_sequence, 'digest' => $head->digest],
            'key_rotation' => ArtifactSigner::rotation(),
        ])->header('ETag', $tag);
    }

    /** One signed segment file, exactly the bytes the publisher wrote. */
    public function segment(Request $request, string $first): Response|JsonResponse
    {
        $segment = ChangeLogSegment::query()->whereNotNull('published_at')->where('first_sequence', (int) $first)->first();
        abort_if($segment === null, 404, 'The segment is not published.');

        return $this->immutable($request, $segment->digest, $segment->objectKey(), fn (): string => PublishChangeLogSegments::segmentFile($segment));
    }

    /** The newest published full snapshot, signed. 404 while the platform writes none. */
    public function snapshot(Request $request): Response|JsonResponse
    {
        $snapshot = ChangeLogSnapshot::query()->whereNotNull('published_at')->orderByDesc('sequence')->first();
        abort_if($snapshot === null, 404, 'No snapshot is published.');
        $tag = '"'.$snapshot->digest.'"';
        if ($request->header('If-None-Match') === $tag) {
            return response('', 304)->header('ETag', $tag);
        }

        return response($snapshot->file(), 200, ['Content-Type' => 'application/json', 'ETag' => $tag]);
    }

    /** One object, named by its digest. The reader checks the digest of what it receives. */
    public function object(Request $request, string $digest): Response|JsonResponse
    {
        return $this->immutable($request, $digest, 'objects/'.substr($digest, 0, 2).'/'.$digest, fn (): ?string => ChangeLogObject::query()->whereKey($digest)->value('body'));
    }

    /** A hub reports how far its verified cache reaches and how full it is. */
    public function hubHeartbeat(Request $request): JsonResponse
    {
        /** @var Edge $edge */
        $edge = $request->attributes->get('edge');
        abort_unless($edge->isHub(), 403, 'Only a hub reports a hub heartbeat.');
        $data = $request->validate([
            'agent_version' => ['required', 'string', 'max:40'],
            'verified_sequence' => ['required', 'integer', 'min:0'],
            'cache_bytes' => ['sometimes', 'integer', 'min:0'],
            'cache_segments' => ['sometimes', 'integer', 'min:0'],
            'cache_objects' => ['sometimes', 'integer', 'min:0'],
            'upstream_errors' => ['sometimes', 'integer', 'min:0'],
        ]);
        $edge->update([
            'last_heartbeat_at' => now(), 'agent_version' => $data['agent_version'],
            'change_log_verified_sequence' => $data['verified_sequence'],
            'bootstrap_token_hash' => null, 'bootstrap_consumed_at' => null,
            'capacity' => ['hub' => [...array_intersect_key($data, array_flip(['cache_bytes', 'cache_segments', 'cache_objects', 'upstream_errors'])), 'reported_at' => now()->toIso8601String()]],
        ]);

        return response()->json(['data' => ['head_sequence' => (int) ChangeLogSegment::query()->whereNotNull('published_at')->max('last_sequence')]]);
    }

    /**
     * Serves the object store's copy when the store is on, and PostgreSQL's otherwise. Both hold the same bytes.
     *
     * @param  \Closure(): ?string  $fromDatabase
     */
    private function immutable(Request $request, string $digest, string $key, \Closure $fromDatabase): Response|JsonResponse
    {
        $tag = '"'.$digest.'"';
        if ($request->header('If-None-Match') === $tag) {
            return response('', 304)->header('ETag', $tag);
        }
        try {
            if (config('change_log.store_enabled')) {
                $disk = Storage::disk((string) config('change_log.disk'));
                $body = $disk->exists($key) ? $disk->get($key) : null;
            } else {
                $body = $fromDatabase();
            }
        } catch (Throwable $exception) {
            report($exception);

            return $this->unavailable();
        }
        abort_if($body === null, 404, 'The change log object is not held.');

        return response($body, 200, ['Content-Type' => 'application/json', 'ETag' => $tag, 'Cache-Control' => 'private, immutable, max-age=31536000']);
    }

    /** The store is private to the control region: when it cannot be read, readers keep their last verified state. */
    private function unavailable(): JsonResponse
    {
        return response()->json(['error' => ['code' => 'change_log_unavailable', 'message' => 'The change log is not available.']], 503);
    }
}
