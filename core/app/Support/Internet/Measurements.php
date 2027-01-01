<?php

namespace App\Support\Internet;

use App\Models\AuditLog;
use App\Models\Edge;
use App\Models\EdgeTask;
use App\Models\NetworkMeasurement;
use App\Models\NetworkTarget;
use App\Models\Operation;
use App\Models\User;
use App\Support\OriginData;
use App\Support\OriginProbePlanner;
use App\Support\PlatformSettings;
use Illuminate\Support\Collection;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Str;
use Illuminate\Validation\ValidationException;

/** Chooses the edges of a measurement and hands them one signed task each. An edge measures; the control plane only asks. */
final class Measurements
{
    public const OPERATION = 'internet.measure';

    /** The only ports a measurement may use on the platform's own service addresses. */
    private const VISITOR_PORTS = [80, 443];

    /** An edge has to take and finish a measurement within this time. */
    private const VALID_SECONDS = 150;

    /** Edges that can measure now, for the given address family or for any. */
    public static function capableEdges(?int $family = null): Collection
    {
        $fresh = now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'));

        return Edge::query()->where('enabled', true)->whereNull('identity_revoked_at')->whereNotNull('registered_at')->where('last_heartbeat_at', '>=', $fresh)->orderBy('id')->get()
            ->filter(fn (Edge $edge): bool => ($edge->capacity['network_measurements'] ?? false) === true
                && collect($family === null ? [4, 6] : [$family])->contains(fn (int $version): bool => OriginProbePlanner::supports($edge, $version, $fresh)))->values();
    }

    /** Why no edge can measure, and what to do about it; null while at least one can. */
    public static function obstacle(?int $family = null): ?string
    {
        if (self::capableEdges($family)->isNotEmpty()) {
            return null;
        }
        if ($family !== null && self::capableEdges()->isNotEmpty()) {
            return "This is an IPv{$family} address, and no edge that measures has an IPv{$family} connection.";
        }
        $fresh = now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'));

        return Edge::query()->where('enabled', true)->whereNull('identity_revoked_at')->where('last_heartbeat_at', '>=', $fresh)->exists()
            ? 'No edge runs the origin health-check worker, which makes the measurements. On the Fleet host, run cdnfoundry-fleet configure-origin-probe --mode enabled, then cdnfoundry-fleet reconcile-origin-probe. Without Fleet, start the origin-probe profile on an edge host. Edges report the worker within a minute.'
            : 'No edge is connected, so nothing can be measured. See Edges for the state of each one.';
    }

    /**
     * The edges for one target: one from each place first, in an order fixed by the target, so the same edges measure it again.
     *
     * @return Collection<int, Edge>
     */
    public static function choose(Collection $edges, string $seed, int $count): Collection
    {
        $ranked = $edges->sortBy(fn (Edge $edge): string => hash('sha256', "{$seed}|{$edge->id}"));
        $first = $ranked->unique(fn (Edge $edge): string => self::place($edge));

        return $first->concat($ranked->whereNotIn('id', $first->pluck('id')))->take($count)->values();
    }

    public static function place(Edge $edge): string
    {
        return filled($edge->probe_group) ? (string) $edge->probe_group : (filled($edge->region) ? (string) $edge->region : (string) $edge->country_code);
    }

    /**
     * Accepts a measurement an administrator asked for.
     *
     * @param  array{checks?: list<string>, port?: int, scheme?: string}  $options
     */
    public static function request(User $user, string $kind, string $value, array $options, ?NetworkTarget $target, ?string $ip): Operation
    {
        $operation = Operation::query()->create(['actor_id' => $user->id, 'type' => self::OPERATION, 'status' => 'pending', 'input' => [
            'user_id' => $user->id, 'kind' => $kind, 'value' => $value, 'target_id' => $target?->id,
            'checks' => TargetData::orderedChecks($options['checks'] ?? array_keys(TargetData::CHECKS)), 'port' => $options['port'] ?? 443, 'scheme' => $options['scheme'] ?? 'https',
        ]]);
        AuditLog::record($user, 'internet.measurement_requested', $target, ['value' => $value], $ip);

        return $operation;
    }

    /**
     * Resolves the name, checks every address, and writes one task for each edge and address family. Runs in a queue worker.
     *
     * @param  list<string>  $checks
     * @return int the number of tasks
     *
     * @throws ValidationException when the name does not resolve or an address is not allowed
     */
    public static function dispatch(string $kind, string $value, array $checks, int $port, string $scheme, ?NetworkTarget $target, ?Operation $operation): int
    {
        // The same rule as for an origin: internal and platform addresses are refused after resolution, each time. The public service
        // addresses are the exception, on the ports visitors use, so a domain on this CDN can be measured.
        $addresses = in_array($port, self::VISITOR_PORTS, true) ? OriginData::resolveForMeasurement($value) : OriginData::resolveAndValidate($value);
        if ($kind === 'host') {
            foreach ($addresses as $address) {
                TargetData::requireAllowed('address', $address, 'host', registered: $target !== null);
            }
        }
        $byFamily = [4 => collect($addresses)->filter(fn (string $address): bool => ! str_contains($address, ':'))->sort()->first(), 6 => collect($addresses)->filter(fn (string $address): bool => str_contains($address, ':'))->sort()->first()];
        $fresh = now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'));
        $edges = self::choose(self::capableEdges(), "{$kind}|{$value}", InternetIntelligence::setting('probes_per_target'));

        return DB::transaction(function () use ($edges, $byFamily, $fresh, $kind, $value, $checks, $port, $scheme, $target, $operation): int {
            $tasks = 0;
            foreach ($edges as $edge) {
                $nameAsked = false;
                foreach (array_filter($byFamily) as $family => $address) {
                    if (! OriginProbePlanner::supports($edge, $family, $fresh)) {
                        continue;
                    }
                    // One edge asks for the name once, not once for each address family.
                    $asked = array_values(array_filter($checks, fn (string $check): bool => $check !== 'dns' || ($kind === 'host' && ! $nameAsked)));
                    $nameAsked = true;
                    if ($asked === []) {
                        continue;
                    }
                    $task = EdgeTask::query()->create(['id' => (string) Str::uuid(), 'edge_id' => $edge->id, 'type' => MeasurementData::TASK, 'status' => 'pending', 'payload' => [
                        'measurement' => ['host' => $kind === 'host' ? $value : '', 'address' => $address, 'port' => $port, 'scheme' => $scheme, 'checks' => $asked],
                        'probe_expires_at' => now()->addSeconds(self::VALID_SECONDS)->timestamp,
                        'private_allowlist' => $target === null ? [] : app(PlatformSettings::class)->get('origin_safety', 'private_origin_allowlist'),
                        'blocked_networks' => app(PlatformSettings::class)->get('origin_safety', 'blocked_origin_networks'),
                    ]]);
                    NetworkMeasurement::query()->create(['network_target_id' => $target?->id, 'operation_id' => $operation?->id, 'edge_id' => $edge->id, 'edge_name' => mb_substr($edge->name, 0, 120), 'region' => mb_substr(self::place($edge), 0, 80),
                        'edge_task_id' => $task->id, 'host' => $kind === 'host' ? $value : null, 'address' => $address, 'family' => $family, 'status' => 'pending']);
                    $tasks++;
                }
            }

            return $tasks;
        });
    }

    /** Ends what no edge answered in time, so a silent edge reads as a missing measurement and never as an unreachable address. */
    public static function expire(int $limit = 200): int
    {
        $expired = 0;
        NetworkMeasurement::query()->where('status', 'pending')->where('created_at', '<', now()->subSeconds(self::VALID_SECONDS + 90))->orderBy('created_at')->limit($limit)->pluck('id')
            ->each(function (int $id) use (&$expired): void {
                DB::transaction(function () use ($id, &$expired): void {
                    $row = NetworkMeasurement::query()->find($id);
                    $task = EdgeTask::query()->lockForUpdate()->find($row?->edge_task_id);
                    if ($row === null || $row->refresh()->status !== 'pending') {
                        return;
                    }
                    $task?->update(['status' => 'failed', 'finished_at' => now(), 'available_at' => null, 'last_error' => 'worker_unavailable']);
                    $row->finish(false, [], 'worker_unavailable');
                    $expired++;
                });
            });

        return $expired;
    }
}
