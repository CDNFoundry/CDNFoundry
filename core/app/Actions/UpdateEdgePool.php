<?php

namespace App\Actions;

use App\Exceptions\SafeguardException;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Models\AuditLog;
use App\Models\EdgePool;
use App\Models\Operation;
use App\Models\User;
use App\Support\CompressionPolicy;
use App\Support\ServingGuard;
use Illuminate\Support\Arr;
use Illuminate\Support\Facades\DB;

/** Checks and saves a pool's configuration, the same way for an edit through the API and for a return to earlier values. */
final class UpdateEdgePool
{
    /**
     * @param  array<string, mixed>  $data  validated configuration fields without routing
     * @param  array<string, mixed>  $routing  fields that passed EdgePoolRoutingData
     * @return ?Operation the reconciliation of placed domains, when the change needs one
     */
    public static function run(EdgePool $pool, array $data, array $routing, ?User $actor, ?string $ip, ?string $confirmation = null): ?Operation
    {
        $data = [...$data, ...$routing];
        if (array_key_exists('routing_mode', $routing) && $routing['routing_mode'] !== $pool->routing_mode) {
            abort_if($pool->enabled || $pool->endpoints()->exists(), 409, 'Disable the pool and remove its endpoints before changing routing mode.');
        }
        abort_if(isset($data['replicas_per_edge']) && $data['replicas_per_edge'] > 1 && ! in_array($pool->kind, ['reserved', 'dedicated'], true), 422, 'Replicated placement is limited to reserved and dedicated pools.');
        abort_unless(CompressionPolicy::allowedForKind($data['compression_profile'] ?? $pool->compression_profile, $pool->kind), 422, 'Maximum-savings compression is limited to reserved and dedicated pools.');
        abort_if(isset($data['name']) && $data['name'] !== $pool->name && $pool->cells()->exists(), 409, 'Pool runtime names are immutable after cells have been provisioned.');
        abort_if(($data['waf_capable'] ?? $pool->waf_capable) && blank($data['waf_runtime_version'] ?? $pool->waf_runtime_version), 422, 'A pinned WAF runtime version is required for a WAF-capable pool.');
        $placementPolicyChanged = array_intersect(array_keys($data), ['minimum_ready_cells', 'replicas_per_edge', 'maximum_domains_per_cell', 'cache_profile', 'compression_profile', 'waf_capable', 'waf_runtime_version', 'upload_scan_capable']) !== [];
        if (($refusal = $pool->capabilityRefusal($data)) !== null) {
            throw new SafeguardException($refusal['code'], $refusal['message'], ['domains' => $refusal['domains']]);
        }
        // A Simple Anycast pool that loses an address loses that family on every edge; replacing the address does not.
        $impact = fn () => ServingGuard::impact(['pools' => [$pool->id => Arr::only($routing, ['anycast_ipv4', 'anycast_ipv6'])]]);
        $operation = ServingGuard::apply($impact, $pool, $pool->name, $confirmation, $actor, $ip, function () use ($pool, $data, $placementPolicyChanged, $actor, $ip): ?Operation {
            $pool->update([...$data, 'revision' => $pool->revision + 1]);
            if (array_intersect(array_keys($data), ['routing_mode', 'anycast_ipv4', 'anycast_ipv6']) !== []) {
                $pool->endpoints()->update(['revision' => DB::raw('revision + 1'), 'gateway_state' => 'pending', 'readiness_reason' => 'gateway_not_acknowledged']);
            }
            AuditLog::record($actor, 'edge.pool_updated', $pool, ['fields' => array_keys($data)], $ip);

            return $placementPolicyChanged ? Operation::query()->create([
                'actor_id' => $actor?->getKey(), 'type' => 'edge.global_reconcile', 'status' => 'pending',
                'input' => ['pool_id' => $pool->id, 'reason' => 'pool_policy_changed'],
            ]) : null;
        });
        ReconcilePlatformDnsIdentity::dispatchForRoutingChange();
        if ($operation !== null) {
            ReconcileAllEdgeDomains::dispatch($operation->id)->afterCommit();
        }

        return $operation;
    }
}
