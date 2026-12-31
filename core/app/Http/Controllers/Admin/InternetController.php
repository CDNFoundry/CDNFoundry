<?php

namespace App\Http\Controllers\Admin;

use App\Http\Controllers\Controller;
use App\Jobs\LookupInternetResource;
use App\Jobs\MeasureNetwork;
use App\Jobs\ReadTargetRouting;
use App\Models\AuditLog;
use App\Models\NetworkEvent;
use App\Models\NetworkIncident;
use App\Models\NetworkMeasurement;
use App\Models\NetworkRoute;
use App\Models\NetworkTarget;
use App\Models\Operation;
use App\Models\SystemSetting;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\InternetLookup;
use App\Support\Internet\Measurements;
use App\Support\Internet\PublicSource;
use App\Support\Internet\TargetData;
use App\Support\Investigate\Subject;
use Illuminate\Database\Eloquent\Builder;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Validation\Rule;
use Illuminate\Validation\ValidationException;

/** Internet Intelligence over the API. The panel pages use the same rules, limits and stored rows. */
class InternetController extends Controller
{
    public function index(): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        $page = NetworkTarget::query()->orderBy('id')->cursorPaginate(50);

        return response()->json(['data' => collect($page->items())->map(self::target(...))->all(), 'next_cursor' => $page->nextCursor()?->encode(),
            'limits' => ['targets' => InternetIntelligence::MAX_TARGETS, 'public_questions_per_day' => InternetIntelligence::setting('public_questions_per_day'), 'public_questions_today' => PublicSource::asked()],
            'public_sources' => InternetIntelligence::publicSources()]);
    }

    public function show(NetworkTarget $target): JsonResponse
    {
        InternetIntelligence::requireEnabled();

        return response()->json(['data' => self::target($target)]);
    }

    public function store(Request $request): JsonResponse
    {
        InternetIntelligence::requireEnabled();

        return response()->json(['data' => self::target(self::save($request->all(), null, $request))], 201);
    }

    public function update(Request $request, NetworkTarget $target): JsonResponse
    {
        InternetIntelligence::requireEnabled();

        return response()->json(['data' => self::target(self::save($request->all(), $target, $request))]);
    }

    public function destroy(Request $request, NetworkTarget $target): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        self::remove($target, $request);

        return response()->json(null, 204);
    }

    public static function remove(NetworkTarget $target, Request $request): bool
    {
        AuditLog::record($request->user(), 'internet.target_deleted', $target, ['value' => $target->value], $request->ip());

        return (bool) $target->delete();
    }

    public function measureTarget(Request $request, NetworkTarget $target): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        InternetIntelligence::throttle($request->user());
        $operation = self::readNow($request, $target);

        return response()->json(['data' => ['operation_id' => $operation?->id, 'status' => $operation->status ?? 'queued']], 202);
    }

    /** Measures a target and reads its routing now. The operation is null when no edge can measure this kind of target. */
    public static function readNow(Request $request, NetworkTarget $target): ?Operation
    {
        $operation = null;
        if ($target->isMeasured()) {
            $operation = Measurements::request($request->user(), $target->kind, $target->value, ['checks' => $target->checks, 'port' => $target->port, 'scheme' => $target->scheme], $target, $request->ip());
            MeasureNetwork::dispatch($target->id, $operation->id)->afterCommit();
        }
        if (InternetIntelligence::publicSources()) {
            ReadTargetRouting::dispatch($target->id)->afterCommit();
        }

        return $operation;
    }

    public function lookup(Request $request): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        abort_unless(InternetIntelligence::publicSources(), 403, 'Public routing and registry data is turned off.');
        $data = $request->validate(['q' => ['required', 'string', 'max:'.Subject::MAXIMUM_INPUT]]);
        InternetIntelligence::throttle($request->user());
        $operation = self::startLookup($request, $data['q']);

        return response()->json(['data' => ['operation_id' => $operation->id, 'status' => $operation->status]], 202);
    }

    public static function startLookup(Request $request, string $question): Operation
    {
        $operation = InternetLookup::request($request->user(), TargetData::subject($question), $request->ip());
        LookupInternetResource::dispatch($operation->id)->afterCommit();

        return $operation;
    }

    public function diagnose(Request $request): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        $data = $request->validate(['q' => ['required', 'string', 'max:'.Subject::MAXIMUM_INPUT],
            'checks' => ['sometimes', 'array', 'min:1', 'max:6'], 'checks.*' => ['required', 'string', 'distinct', Rule::in(array_keys(TargetData::CHECKS))],
            'port' => ['sometimes', 'integer', 'between:1,65535'], 'scheme' => ['sometimes', Rule::in(['http', 'https'])]]);
        InternetIntelligence::throttle($request->user());
        $operation = self::startDiagnosis($request, $data);

        return response()->json(['data' => ['operation_id' => $operation->id, 'status' => $operation->status]], 202);
    }

    /** @param array<string, mixed> $data the validated question */
    public static function startDiagnosis(Request $request, array $data): Operation
    {
        [$kind, $value] = InternetLookup::public(TargetData::subject($data['q']));
        if (! in_array($kind, TargetData::MEASURED, true)) {
            throw ValidationException::withMessages(['q' => 'Only an address or a host name can be measured.']);
        }
        $operation = Measurements::request($request->user(), $kind, $value, $data, null, $request->ip());
        MeasureNetwork::dispatch(null, $operation->id)->afterCommit();

        return $operation;
    }

    public function measurements(Request $request): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        $data = $request->validate(['target_id' => ['sometimes', 'integer'], 'operation_id' => ['sometimes', 'uuid'], 'edge_id' => ['sometimes', 'uuid'], 'family' => ['sometimes', Rule::in(['4', '6'])]]);
        $query = NetworkMeasurement::query()->when($data['target_id'] ?? null, fn (Builder $rows, $id) => $rows->where('network_target_id', $id))->when($data['operation_id'] ?? null, fn (Builder $rows, $id) => $rows->where('operation_id', $id))
            ->when($data['edge_id'] ?? null, fn (Builder $rows, $id) => $rows->where('edge_id', $id))->when($data['family'] ?? null, fn (Builder $rows, $family) => $rows->where('family', $family));

        return self::page($query, fn (NetworkMeasurement $row): array => $row->only(['id', 'network_target_id', 'operation_id', 'edge_id', 'edge_name', 'region', 'host', 'address', 'family', 'status', 'failure_reason', 'reachable', 'latency_ms', 'loss_percent', 'result'])
            + ['method' => 'edge probe', 'created_at' => $row->created_at->toIso8601String(), 'finished_at' => $row->finished_at?->toIso8601String()]);
    }

    public function routes(Request $request): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        $filters = $request->validate(['target_id' => ['sometimes', 'integer'], 'source' => ['sometimes', Rule::in(['ris', 'routeviews'])]]);

        return self::page(self::filtered(NetworkRoute::query(), $filters), fn (NetworkRoute $row): array => $row->only(['id', 'network_target_id', 'source', 'resource', 'state', 'covering_prefix', 'origins', 'upstreams', 'networks', 'paths', 'seen', 'observers', 'rpki_state', 'roas'])
            + ['observed_at' => $row->observed_at->toIso8601String(), 'last_seen_at' => $row->last_seen_at->toIso8601String()]);
    }

    public function events(Request $request): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        $filters = $request->validate(['target_id' => ['sometimes', 'integer'], 'source' => ['sometimes', Rule::in(['ris', 'routeviews'])], 'kind' => ['sometimes', Rule::in(array_keys(NetworkEvent::LABELS))]]);

        return self::page(self::filtered(NetworkEvent::query(), $filters), fn (NetworkEvent $row): array => $row->only(['id', 'network_target_id', 'source', 'kind', 'resource', 'detail']) + ['occurred_at' => $row->occurred_at->toIso8601String()]);
    }

    public function incidents(Request $request): JsonResponse
    {
        InternetIntelligence::requireEnabled();
        $filters = $request->validate(['target_id' => ['sometimes', 'integer'], 'status' => ['sometimes', Rule::in(['open', 'recovered'])]]);

        return self::page(self::filtered(NetworkIncident::query(), $filters), fn (NetworkIncident $row): array => $row->only(['id', 'network_target_id', 'kind', 'status', 'confidence', 'title', 'facts', 'inference', 'evidence'])
            + ['started_at' => $row->started_at->toIso8601String(), 'last_seen_at' => $row->last_seen_at->toIso8601String(), 'recovered_at' => $row->recovered_at?->toIso8601String()]);
    }

    /** @param array<string, mixed> $input */
    public static function save(array $input, ?NetworkTarget $target, Request $request): NetworkTarget
    {
        $data = TargetData::validate($input, $target);

        return DB::transaction(function () use ($data, $target, $request): NetworkTarget {
            if ($target === null) {
                // Serializes additions, so two at once cannot pass the limit together.
                SystemSetting::query()->lockForUpdate()->find('internet');
                if (NetworkTarget::query()->count() >= InternetIntelligence::MAX_TARGETS) {
                    throw ValidationException::withMessages(['value' => 'At most '.InternetIntelligence::MAX_TARGETS.' targets can be watched.']);
                }
                if (NetworkTarget::query()->where('kind', $data['kind'])->where('value', $data['value'])->where('port', $data['port'] ?? 443)->exists()) {
                    throw ValidationException::withMessages(['value' => 'This target is already watched.']);
                }
                $target = NetworkTarget::query()->create([...$data, 'created_by' => $request->user()->id])->refresh();
                AuditLog::record($request->user(), 'internet.target_created', $target, ['value' => $target->value, 'kind' => $target->kind], $request->ip());

                return $target;
            }
            if (isset($data['port']) && NetworkTarget::query()->whereKeyNot($target->id)->where('kind', $target->kind)->where('value', $target->value)->where('port', $data['port'])->exists()) {
                throw ValidationException::withMessages(['port' => 'This target is already watched on that port.']);
            }
            // A changed interval or list of checks applies at once instead of after the old interval.
            $target->update([...$data, 'next_measurement_at' => null]);
            AuditLog::record($request->user(), 'internet.target_updated', $target, ['value' => $target->value, 'fields' => array_keys($data)], $request->ip());

            return $target;
        });
    }

    /** @return array<string, mixed> */
    private static function target(NetworkTarget $target): array
    {
        return $target->only(['id', 'kind', 'value', 'label', 'enabled', 'checks', 'scheme', 'port', 'interval_minutes', 'expected_origins', 'notify', 'sources'])
            + ['next_measurement_at' => $target->next_measurement_at?->toIso8601String(), 'next_routing_at' => $target->next_routing_at?->toIso8601String()];
    }

    /** @param array<string, mixed> $filters the validated filters */
    private static function filtered(Builder $query, array $filters): Builder
    {
        foreach ($filters as $field => $value) {
            $query->where($field === 'target_id' ? 'network_target_id' : $field, $value);
        }

        return $query;
    }

    /** Newest first, 50 a page. */
    private static function page(Builder $query, callable $present): JsonResponse
    {
        $page = $query->orderByDesc('id')->cursorPaginate(50);

        return response()->json(['data' => collect($page->items())->map(fn (Model $row): array => $present($row))->all(), 'next_cursor' => $page->nextCursor()?->encode()]);
    }
}
