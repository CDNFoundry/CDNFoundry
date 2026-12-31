<?php

namespace App\Jobs;

use App\Actions\AppendDomainChangeLogEntries;
use App\Actions\ChangeAutomaticSecurityState;
use App\Actions\CompileDomainSnapshot;
use App\Actions\PlanDomainEdgeCells;
use App\Actions\PromoteReadyEdgePlacements;
use App\Enums\DomainLifecycleState;
use App\Models\Domain;
use App\Models\DomainEdgeCell;
use App\Models\DomainEdgePlacement;
use App\Models\Edge;
use App\Models\EdgeArtifact;
use App\Models\EdgePool;
use App\Models\EdgeRevision;
use App\Models\Operation;
use App\Support\ArtifactSigner;
use App\Support\GeoVocabulary;
use App\Support\PlatformSettings;
use App\Support\SafeUploadData;
use App\Support\WildcardHosts;
use Illuminate\Contracts\Queue\ShouldBeUniqueUntilProcessing;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Facades\DB;
use Throwable;

class ReconcileEdgeDomain implements ShouldBeUniqueUntilProcessing, ShouldQueue
{
    use Queueable;

    public int $tries = 3;

    public int $uniqueFor = 300;

    /** Declared outside the constructor so jobs queued by the previous release still unserialize. */
    public bool $bulk = false;

    /** Fleet-wide and pool-wide work uses the bulk lane, so it never queues ahead of a customer's change. */
    public function __construct(public int $domainId, bool $bulk = false)
    {
        $this->bulk = $bulk;
        $this->onQueue('edge');
        if ($bulk) {
            $this->onQueue('bulk_maintenance');
        }
    }

    public function uniqueId(): string
    {
        // Each lane coalesces on its own: a queued bulk job must not swallow a customer's dispatch.
        return ($this->bulk ? 'bulk:' : '').$this->domainId;
    }

    public function handle(): void
    {
        $domain = Domain::query()->with(['dnsRecords', 'activeTlsCertificate', 'tlsCertificates'])->findOrFail($this->domainId);
        $revision = $domain->revision;
        $retiring = $domain->lifecycle_state === DomainLifecycleState::Deprovisioning && $domain->deprovision_after?->isPast();
        $records = $retiring ? collect() : $domain->dnsRecords->where('mode', 'proxied')->sortBy('name')->values();
        $operation = Operation::query()->where('type', 'edge.domain_reconcile')->whereIn('status', ['pending', 'running'])
            ->where('input->domain_id', $domain->id)->latest()->first();
        $operation?->update(['status' => 'running', 'started_at' => now()]);
        $placement = null;
        $targetPool = null;
        if ($records->isEmpty()) {
            DomainEdgePlacement::query()->where('domain_id', $domain->id)->delete();
            DomainEdgeCell::query()->where('domain_id', $domain->id)->delete();
        } else {
            $requiresWaf = $domain->waf_profile !== 'off';
            $requiresScan = SafeUploadData::enabled($domain);
            $current = DomainEdgePlacement::query()->where('domain_id', $domain->id)->first();
            $currentPoolId = $current?->target_pool_id ?? $current?->active_pool_id;
            // Automatic placement uses shared pools only. A non-shared pool is kept only
            // when an administrator action already placed the domain there.
            $pools = EdgePool::query()->where('enabled', true)->where('withdrawn', false)
                ->when($requiresWaf, fn ($query) => $query->where('waf_capable', true))
                ->when($requiresScan, fn ($query) => $query->where('upload_scan_capable', true))
                ->where(fn ($query) => $query->where('kind', 'shared')->when($currentPoolId !== null, fn ($q) => $q->orWhere('id', $currentPoolId)))
                ->orderBy('id')->get();
            if ($pools->isEmpty()) {
                throw new \RuntimeException(match (true) {
                    $requiresWaf && $requiresScan => 'No enabled pool offers both managed WAF and upload scanning.',
                    $requiresWaf => 'No enabled WAF-capable pool exists.',
                    $requiresScan => 'No enabled pool with upload scanning exists.',
                    default => 'No enabled edge pool exists.',
                });
            }
            DomainEdgePlacement::query()->firstOrCreate(['domain_id' => $domain->id], ['desired_revision' => $revision]);
            $obsolete = false;
            $placement = DB::transaction(function () use ($domain, $pools, $revision, &$obsolete): DomainEdgePlacement {
                $placement = DomainEdgePlacement::query()->where('domain_id', $domain->id)->lockForUpdate()->firstOrFail();
                $currentDomain = Domain::query()->select(['revision', 'active_edge_revision'])->findOrFail($domain->id);
                if ($currentDomain->revision !== $revision || $placement->desired_revision > $revision) {
                    $obsolete = true;

                    return $placement;
                }
                $eligibleIds = $pools->pluck('id');
                $preferredId = $placement->target_pool_id ?? $placement->active_pool_id;
                $target = $preferredId !== null && $eligibleIds->contains($preferredId)
                    ? $pools->firstWhere('id', $preferredId)
                    : ($pools->where('kind', 'shared')->values()->isNotEmpty()
                        ? $pools->where('kind', 'shared')->values()[abs(crc32($domain->name)) % $pools->where('kind', 'shared')->count()]
                        : $pools[0]);
                $revisionIsActive = $placement->desired_revision === $revision && $currentDomain->active_edge_revision === $revision;
                $alreadyActive = $placement->state === 'active' && $placement->active_pool_id === $target->id && $revisionIsActive;
                $alreadyDraining = $placement->state === 'draining' && $placement->target_pool_id === $target->id && $revisionIsActive;
                if (! $alreadyActive && ! $alreadyDraining) {
                    $placement->update([
                        'target_pool_id' => $target->id,
                        'desired_revision' => $revision,
                        'state' => 'deploying',
                        'drain_after' => null,
                        'last_error' => null,
                    ]);
                }

                return $placement;
            });
            if ($obsolete) {
                $operation?->update(['status' => 'pending']);
                self::dispatch($domain->id, $this->bulk);

                return;
            }
        }

        $poolNames = $placement === null ? [] : EdgePool::query()
            ->whereIn('id', array_values(array_filter([$placement->active_pool_id, $placement->target_pool_id])))
            ->orderBy('name')->pluck('name')->all();

        if ($placement !== null) {
            $targetPool = EdgePool::query()->findOrFail($placement->target_pool_id ?? $placement->active_pool_id);
            PlanDomainEdgeCells::execute($domain, $placement, $targetPool);
        }

        $publicHeaders = app(PlatformSettings::class)->values('public_headers');
        $snapshot = CompileDomainSnapshot::execute($domain, $revision, $targetPool, $poolNames, $records);
        $canonical = ArtifactSigner::encode($snapshot);
        if (strlen($canonical) > app(PlatformSettings::class)->integer('edge_runtime', 'max_domain_artifact_bytes')) {
            throw new \RuntimeException('The domain edge artifact exceeds the configured per-domain byte limit.');
        }
        $checksum = hash('sha256', $canonical);
        $activeEdgesQuery = Edge::query()->where('enabled', true)->whereNull('identity_revoked_at');
        // Deliver only to assigned targets or prior recipients that need a
        // tombstone. An empty placement never authorizes a fleet-wide snapshot.
        $deliveryEdgeIds = DomainEdgeCell::query()->where('domain_id', $domain->id)
            ->where(fn ($query) => $query->whereNotNull('active_cell_id')->orWhereNotNull('target_cell_id'))->pluck('edge_id')
            ->merge(EdgeArtifact::query()->where('domain_id', $domain->id)->pluck('edge_id'))->unique();
        $activeEdgesQuery->whereIn('id', $deliveryEdgeIds);
        $activeEdges = $activeEdgesQuery->get();
        $published = DB::transaction(function () use ($activeEdges, $checksum, $domain, $operation, $publicHeaders, $records, $revision, $snapshot, $targetPool): bool {
            $currentDomain = Domain::query()->lockForUpdate()->findOrFail($domain->id);
            if ($currentDomain->revision !== $revision) {
                return false;
            }
            $existingRevision = EdgeRevision::query()->where('domain_id', $domain->id)->where('revision', $revision)->first();
            if ($existingRevision !== null && $existingRevision->checksum !== $checksum) {
                // Inherited policy changed without a customer edit. Preserve the
                // immutable prior snapshot and compile once more at a new revision.
                $currentDomain->update(['revision' => $revision + 1]);

                return false;
            }
            $candidates = [];
            foreach ($activeEdges as $edge) {
                $cellNames = DomainEdgeCell::query()->where('domain_id', $domain->id)->where('edge_id', $edge->id)
                    ->with(['activeCell:id,name', 'targetCell:id,name'])->get()
                    ->flatMap(fn (DomainEdgeCell $row) => [$row->activeCell?->name, $row->targetCell?->name])
                    ->filter()->unique()->sort()->values()->all();
                $tombstone = $records->isEmpty() || $cellNames === [];
                $payload = $tombstone ? ['domain' => $domain->name, 'revision' => $revision] : [
                    ...$snapshot,
                    'cells' => $cellNames,
                    'settings' => [...$snapshot['settings'], 'public_headers' => [
                        ...$snapshot['settings']['public_headers'],
                        'pop' => $publicHeaders['show_pop_location'] && GeoVocabulary::isCountry($edge->country_code) ? $edge->country_code : '',
                    ]],
                ];
                if (! $tombstone && ($edge->capacity['wildcard_hosts'] ?? null) === false) {
                    $payload['hostnames'] = WildcardHosts::withoutWildcards($payload['hostnames']);
                }
                $artifactChecksum = hash('sha256', ArtifactSigner::encode($payload));
                $kind = $tombstone ? 'tombstone' : 'domain';
                $latest = EdgeArtifact::query()->where('edge_id', $edge->id)->where('domain_id', $domain->id)->latest('sequence')->first();
                if ($latest !== null && $latest->revision === $revision
                    && ($latest->kind !== $kind || $latest->checksum !== $artifactChecksum)) {
                    // Placement-only changes also need a new durable revision;
                    // otherwise returning to a previous payload reuses an old sequence.
                    $currentDomain->update(['revision' => $revision + 1]);

                    return false;
                }
                $candidates[] = [
                    'edge_id' => $edge->id, 'domain_id' => $domain->id, 'revision' => $revision,
                    'kind' => $kind, 'checksum' => $artifactChecksum, 'payload' => $payload,
                ];
            }
            EdgeRevision::query()->firstOrCreate(['domain_id' => $domain->id, 'revision' => $revision], [
                'snapshot' => $snapshot, 'checksum' => $checksum, 'status' => 'validated', 'created_by' => $operation?->actor_id,
                'change_summary' => EdgeRevision::describeChange(
                    EdgeRevision::query()->where('domain_id', $domain->id)->where('revision', '<', $revision)->latest('revision')->value('snapshot'),
                    $snapshot,
                ),
            ]);
            foreach ($candidates as $candidate) {
                $payload = $candidate['payload'];
                unset($candidate['payload']);
                EdgeArtifact::query()->firstOrCreate($candidate, ['payload' => $payload, 'signature' => ArtifactSigner::sign($candidate['checksum'])]);
            }
            // Last, so the log's single writer lock is held only for the final statements of the transaction.
            AppendDomainChangeLogEntries::execute($currentDomain, $snapshot, $targetPool, $records->isEmpty());

            return true;
        });
        if (! $published) {
            $operation?->update(['status' => 'pending']);
            self::dispatch($domain->id, $this->bulk);

            return;
        }
        // Cut and publish what the transaction appended; one coalesced job covers every domain that changed meanwhile.
        PublishChangeLogSegments::dispatch();
        $operation?->update([
            'status' => $records->isEmpty() && $activeEdges->isEmpty() ? 'succeeded' : 'running',
            'result' => ['revision' => $revision, 'edges' => $activeEdges->count(), 'awaiting_acknowledgements' => true],
            'finished_at' => $records->isEmpty() && $activeEdges->isEmpty() ? now() : null,
        ]);
        PromoteReadyEdgePlacements::execute();
        // An edge that just received the domain must learn the state automation set, which the signed snapshot never carries.
        // A fresh row without its relations: refresh() would load the records and certificates of this domain a second time.
        $current = Domain::query()->find($domain->id);
        if ($current !== null && $current->automatic_security_state !== 'normal') {
            ChangeAutomaticSecurityState::dispatchOverlay($current);
        }
    }

    public static function defaults(): array
    {
        return CompileDomainSnapshot::defaults();
    }

    public function failed(Throwable $exception): void
    {
        Operation::query()->where('type', 'edge.domain_reconcile')->whereIn('status', ['pending', 'running'])
            ->where('input->domain_id', $this->domainId)->update([
                'status' => 'failed', 'error' => mb_substr($exception->getMessage(), 0, 4000), 'finished_at' => now(),
            ]);
    }
}
