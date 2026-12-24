<?php

namespace App\Console\Commands;

use App\Enums\DomainLifecycleState;
use App\Jobs\DeprovisionDnsZone;
use App\Jobs\ReconcileAllDnsZones;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Jobs\ReconcileAllPurges;
use App\Jobs\ReconcileAllTls;
use App\Jobs\ReconcileDnsZone;
use App\Jobs\ReconcileEdgeDomain;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\Operation;
use Illuminate\Console\Command;
use Illuminate\Support\Facades\Artisan;

/**
 * Queues the publication of desired state after the control database was returned to an earlier moment, or after one
 * domain was put back from a copy. The restore has already moved every revision past what edges and DNS hold.
 */
class RepublishControlState extends Command
{
    protected $signature = 'cdnf:control:republish {--domain= : Only this domain name}';

    protected $description = 'Publish the control database to DNS and the edges again after a restore';

    public function handle(): int
    {
        // Cached settings and counts belong to the database as it was before the restore.
        Artisan::call('cache:clear');
        $name = $this->option('domain');
        if ($name !== null) {
            $domain = Domain::query()->where('name', strtolower((string) $name))->where('lifecycle_state', '!=', DomainLifecycleState::Deprovisioning->value)->orderByDesc('id')->first();
            if ($domain === null) {
                $this->error("There is no domain {$name}.");

                return self::FAILURE;
            }
            // A removal asked for before the domain was put back must not read as still under way.
            Operation::query()->where('type', 'domain.deprovision')->whereIn('status', ['pending', 'running'])->where('input->domain_id', $domain->id)
                    ->update(['status' => 'failed', 'error' => 'The domain was put back from a copy of the database.', 'finished_at' => now()]);
            Operation::coalesceDomain('dns.zone_reconcile', $domain->id, null);
            ReconcileDnsZone::dispatch($domain->id);
            Operation::coalesceDomain('edge.domain_reconcile', $domain->id, null);
            ReconcileEdgeDomain::dispatch($domain->id);
            AuditLog::record(null, 'database.domain_restored', $domain, ['revision' => $domain->revision]);
            $this->info("Publication of {$domain->name} is queued.");

            return self::SUCCESS;
        }
        ReconcilePlatformDnsIdentity::dispatch();
        ReconcileAllDnsZones::dispatch($this->operation('dns.global_reconcile'));
        ReconcileAllEdgeDomains::dispatch($this->operation('edges.global_reconcile'));
        ReconcileAllTls::dispatch($this->operation('tls.global_reconcile'));
        ReconcileAllPurges::dispatch($this->operation('purges.global_reconcile'));
        // Domains created after the restored moment come back only to be removed from DNS and the edges.
        $removed = 0;
        Domain::query()->where('lifecycle_state', DomainLifecycleState::Deprovisioning->value)->where('deprovision_after', '<=', now())
            ->orderBy('id')->select('id')->chunkById(500, function ($domains) use (&$removed): void {
                foreach ($domains as $domain) {
                    DeprovisionDnsZone::dispatch($domain->id);
                    $removed++;
                }
            });
        AuditLog::record(null, 'database.restored_state_published', null, ['domains_removed' => $removed]);
        $this->info("Publication is queued; {$removed} domains are being removed.");

        return self::SUCCESS;
    }

    private function operation(string $type): string
    {
        return Operation::query()->create(['type' => $type, 'status' => 'pending', 'input' => []])->id;
    }
}
