<?php

namespace App\Actions;

use App\Enums\DomainLifecycleState;
use App\Jobs\ReconcileDnsZone;
use App\Models\AuditLog;
use App\Models\DnsCluster;
use App\Models\Domain;
use App\Models\DomainEdgeCell;
use App\Models\DomainEdgePlacement;
use App\Models\Edge;
use App\Models\EdgeArtifact;
use App\Models\EdgeRevision;
use App\Models\Operation;
use App\Support\ComputedPlacement;
use App\Support\PlatformSettings;
use Illuminate\Support\Facades\DB;

class PromoteReadyEdgePlacements
{
    /**
     * Promote deploying placements whose healthy participating PoPs have
     * acknowledged. The scan pages through every deploying placement, at
     * most $maxChunks pages of $chunk rows per call, so a backlog of stuck
     * placements cannot hide newer ones. Request paths use one page and the
     * scheduler walks the rest.
     */
    public static function execute(int $chunk = 100, int $maxChunks = 1): void
    {
        $edges = Edge::query()->readyForTraffic()->get();
        if ($edges->isEmpty()) {
            return;
        }
        $settings = app(PlatformSettings::class);
        $graceSeconds = $settings->integer('edge_runtime', 'promotion_grace_seconds');
        $quorumPercent = $settings->integer('edge_runtime', 'promotion_quorum_percent');
        $published = [];
        $pages = 0;
        DomainEdgePlacement::query()->where('state', 'deploying')->whereNotNull('target_pool_id')
            ->chunkById(max(1, min(1000, $chunk)), function ($placements) use ($edges, $graceSeconds, $quorumPercent, $maxChunks, &$published, &$pages): bool {
                $placements->each(function (DomainEdgePlacement $placement) use ($edges, $graceSeconds, $quorumPercent, &$published): void {
                    self::promoteWhenQuorumAcknowledged($placement, $edges, $graceSeconds, $quorumPercent, $published);
                });

                return ++$pages < max(1, $maxChunks);
            });
        foreach (array_unique($published) as $domainId) {
            $domain = Domain::query()->find($domainId);
            if ($domain?->lifecycle_state === DomainLifecycleState::Active && DnsCluster::query()->where('enabled', true)->exists()) {
                Operation::coalesceDomain('dns.zone_reconcile', $domain->id);
                ReconcileDnsZone::dispatch($domain->id)->afterCommit();
            }
        }
    }

    /**
     * The change log entry that carries the desired revision, and the domain it belongs to. Null where hosts are judged
     * by their artifacts: acknowledging by sequence is off, or the revision was written before placement was published.
     *
     * @return array{sequence: int, domain: string}|null
     */
    private static function logEntryOfRevision(DomainEdgePlacement $placement): ?array
    {
        if (! ComputedPlacement::acknowledgingBySequence()) {
            return null;
        }
        $sequence = EdgeRevision::query()->where('domain_id', $placement->domain_id)->where('revision', $placement->desired_revision)->value('change_log_sequence');
        $name = Domain::query()->whereKey($placement->domain_id)->value('name');

        return $sequence === null || $name === null ? null : ['sequence' => (int) $sequence, 'domain' => (string) $name];
    }

    /**
     * A host has the revision when the sequence its cells serve is at or past the entry that carries the revision, and it
     * withheld nothing that could affect the domain. A host that reports no served sequence is judged by its artifact.
     *
     * @param  array{sequence: int, domain: string}|null  $entry
     */
    private static function acknowledgedBySequence(Edge $edge, ?array $entry): bool
    {
        if ($entry === null || (int) $edge->change_log_served_sequence < $entry['sequence']) {
            return false;
        }
        $report = $edge->capacity['change_log_shadow'] ?? null;
        if (! is_array($report) || ! is_array($report['refused'] ?? null) || ($report['refused_more'] ?? true) !== false) {
            return false;
        }
        foreach ($report['refused'] as $refused) {
            // Only another domain's withheld record leaves this one alone; a shared object could affect it.
            if (! is_array($refused) || ($refused['key'] ?? null) === $entry['domain'] || ! in_array($refused['kind'] ?? null, ['domain', 'placement'], true)) {
                return false;
            }
        }

        return true;
    }

    /**
     * Healthy participants must acknowledge, but a participant that has not
     * done so within the grace window is lagging: it is left to catch up from
     * its own cursor and stops counting, so one slow PoP never blocks a pool.
     * At least one acknowledgement is always required.
     */
    private static function promoteWhenQuorumAcknowledged(DomainEdgePlacement $placement, $edges, int $graceSeconds, int $quorumPercent, array &$published): void
    {
        $targetPool = $placement->targetPool()->first();
        if ($targetPool === null || ! $targetPool->isReady()) {
            return;
        }
        $participants = $edges->filter(fn (Edge $edge): bool => DomainEdgeCell::query()
            ->where('domain_id', $placement->domain_id)->where('edge_id', $edge->id)->whereNotNull('target_cell_id')->exists());
        if ($participants->isEmpty()) {
            return;
        }
        $entry = self::logEntryOfRevision($placement);
        $acknowledged = $participants->filter(function (Edge $edge) use ($entry, $placement, $targetPool): bool {
            $cellsReady = DomainEdgeCell::query()->where('domain_id', $placement->domain_id)->where('edge_id', $edge->id)
                ->where('desired_revision', $placement->desired_revision)->whereNotNull('target_cell_id')
                ->whereHas('targetCell', fn ($query) => $query->where('status', 'ready')->where('drained', false))->count();
            if ($cellsReady < $targetPool->replicas_per_edge) {
                return false;
            }
            if (self::acknowledgedBySequence($edge, $entry)) {
                return true;
            }
            $artifact = EdgeArtifact::query()->where('edge_id', $edge->id)->where('domain_id', $placement->domain_id)
                ->where('revision', $placement->desired_revision)->latest('sequence')->first();

            return $artifact !== null && $edge->active_sequence >= $artifact->sequence;
        });
        if ($acknowledged->isEmpty()) {
            return;
        }
        $lagging = $placement->updated_at !== null && $placement->updated_at->lte(now()->subSeconds($graceSeconds));
        $counted = $lagging ? $acknowledged->count() : $participants->count();
        $required = max(1, (int) ceil($counted * $quorumPercent / 100));
        if ($acknowledged->count() < $required) {
            return;
        }
        DB::transaction(function () use ($placement, &$published): void {
            Domain::query()->lockForUpdate()->findOrFail($placement->domain_id);
            $locked = DomainEdgePlacement::query()->lockForUpdate()->find($placement->id);
            if ($locked === null || $locked->state !== 'deploying' || $locked->target_pool_id !== $placement->target_pool_id
                || $locked->desired_revision !== $placement->desired_revision) {
                return;
            }
            $previousPool = $locked->active_pool_id;
            $targetPool = $locked->target_pool_id;
            $moving = $previousPool !== null && $previousPool !== $targetPool;
            $locked->update($moving ? [
                'state' => 'draining', 'drain_after' => null,
            ] : [
                'active_pool_id' => $targetPool, 'target_pool_id' => null, 'state' => 'active', 'drain_after' => null,
            ]);
            DomainEdgeCell::query()->where('domain_id', $locked->domain_id)->where('desired_revision', $locked->desired_revision)
                ->get()->each(function (DomainEdgeCell $row): void {
                    $movingCell = $row->active_cell_id !== null && $row->active_cell_id !== $row->target_cell_id;
                    $row->update($movingCell ? ['state' => 'draining'] : [
                        'active_cell_id' => $row->target_cell_id, 'target_cell_id' => null, 'state' => 'active', 'drain_after' => null,
                    ]);
                });
            Domain::query()->whereKey($locked->domain_id)->update(['active_edge_revision' => $locked->desired_revision]);
            Operation::query()->where('type', 'edge.domain_reconcile')->whereIn('status', ['pending', 'running'])
                ->where('input->domain_id', $locked->domain_id)->update([
                    'status' => $moving ? 'running' : 'succeeded',
                    'result' => [
                        'revision' => $locked->desired_revision,
                        'placement_state' => $locked->state,
                        'awaiting_dns_drain' => $moving,
                    ],
                    'error' => null, 'finished_at' => $moving ? null : now(),
                ]);
            AuditLog::record(null, 'edge.placement_target_ready', $locked, [
                'active_pool_id' => $previousPool, 'target_pool_id' => $targetPool, 'state' => $locked->state,
            ]);
            $published[] = $locked->domain_id;
        });
    }
}
