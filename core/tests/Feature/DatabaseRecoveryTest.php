<?php

namespace Tests\Feature;

use App\Jobs\DeprovisionDnsZone;
use App\Jobs\ReconcileAllDnsZones;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Jobs\ReconcileDnsZone;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use App\Support\ControlPlaneGauges;
use App\Support\SystemHealth;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Facades\Schema;
use Tests\TestCase;

class DatabaseRecoveryTest extends TestCase
{
    use RefreshDatabase;

    private function gauges(): string
    {
        $snapshot = app(ControlPlaneGauges::class)->refresh(app(SystemHealth::class));
        $this->assertNotNull($snapshot);

        return $snapshot['lines'];
    }

    private function domain(string $name, string $state = 'active'): Domain
    {
        return Domain::query()->create(['name' => $name, 'display_name' => $name, 'lifecycle_state' => $state, 'revision' => 3,
            'deprovision_after' => $state === 'deprovisioning' ? now()->subMinute() : null]);
    }

    public function test_there_is_no_recovery_metric_while_the_service_has_recorded_nothing(): void
    {
        $this->assertStringNotContainsString('cdnfoundry_database_', $this->gauges());
    }

    public function test_the_recorded_facts_are_exported_and_age_when_the_service_stops(): void
    {
        DB::table('database_recovery_status')->insert(['id' => 1, 'updated_at' => now(), 'data' => json_encode([
            'log_stored_at' => now()->subSeconds(30)->timestamp, 'newest_copy_at' => now()->subSeconds(120)->timestamp, 'copies' => 4,
            'waiting_log_bytes' => 16777216, 'trial_at' => now()->subSeconds(600)->timestamp, 'trial_ok' => false, 'trial_seconds' => 12.5,
        ])]);
        $text = $this->gauges();
        $this->assertStringContainsString("cdnfoundry_database_log_stored_age_seconds 30\n", $text);
        $this->assertStringContainsString("cdnfoundry_database_copy_age_seconds 120\n", $text);
        $this->assertStringContainsString('cdnfoundry_database_copies 4', $text);
        $this->assertStringContainsString('cdnfoundry_database_log_waiting_bytes 16777216', $text);
        $this->assertStringContainsString('cdnfoundry_database_trial_restore_success 0', $text);
        $this->assertStringContainsString('cdnfoundry_database_trial_restore_duration_seconds 12.5', $text);

        $this->travel(1)->hours();
        $this->assertStringContainsString('cdnfoundry_database_log_stored_age_seconds 3630', $this->gauges());
    }

    public function test_publishing_after_a_restore_reconciles_everything_and_removes_returned_domains(): void
    {
        Queue::fake();
        $this->domain('example.com');
        $gone = $this->domain('removed.example.com', 'deprovisioning');

        $this->artisan('cdnf:control:republish')->assertSuccessful();

        Queue::assertPushed(ReconcileAllDnsZones::class);
        Queue::assertPushed(ReconcileAllEdgeDomains::class);
        Queue::assertPushed(DeprovisionDnsZone::class, fn (DeprovisionDnsZone $job): bool => $job->domainId === $gone->id);
        $this->assertDatabaseHas('audit_logs', ['action' => 'database.restored_state_published']);
    }

    public function test_publishing_one_domain_queues_only_that_domain(): void
    {
        Queue::fake();
        $domain = $this->domain('example.com');

        $this->artisan('cdnf:control:republish', ['--domain' => 'example.com'])->assertSuccessful();

        Queue::assertPushed(ReconcileDnsZone::class, fn (ReconcileDnsZone $job): bool => $job->domainId === $domain->id);
        Queue::assertPushed(ReconcileEdgeDomain::class, fn (ReconcileEdgeDomain $job): bool => $job->domainId === $domain->id);
        Queue::assertNotPushed(ReconcileAllDnsZones::class);

        $this->artisan('cdnf:control:republish', ['--domain' => 'missing.example.com'])->assertFailed();
    }

    /**
     * A restore must move every number that edges or DNS have seen. A new revision, sequence, serial or epoch column needs
     * a decision: list it here, and as `delivered` in docker/control-db/database_recovery.py when a node compares it.
     */
    public function test_every_version_column_has_a_restore_decision(): void
    {
        $decided = [
            'delivered' => [
                'domains.revision', 'domains.cache_epoch', 'domains.security_overlay_sequence', 'edge_pools.revision',
                'edge_pool_endpoints.revision', 'edge_pool_endpoints.gateway_revision', 'emergency_modes.revision',
                'platform_dns_settings.revision', 'platform_dns_settings.soa_serial', 'system_settings.revision',
                'control_plane_state.epoch', 'purge_log_state.pruned_sequence', 'challenge_keys.revision', 'rate_mitigations.revision',
            ],
            // Copied from the replaced database, because they describe what was delivered or must not be rewound.
            'kept' => [
                'audit_chain_state.anchor_sequence', 'audit_chain_state.broken_sequence', 'audit_chain_state.exported_sequence',
                'audit_chain_state.head_sequence', 'audit_chain_state.verified_sequence', 'audit_logs.chain_sequence',
                'change_log.sequence', 'change_log_heads.sequence', 'change_log_segments.first_sequence',
                'change_log_segments.last_sequence', 'dns_deployments.deployed_revision', 'dns_deployments.desired_revision',
                'dns_zone_changes.serial', 'platform_dns_deployments.deployed_revision', 'platform_dns_deployments.desired_revision',
                'usage_counter_producers.highest_sequence', 'usage_counter_producers.last_contiguous_sequence',
                'edges.identity_certificate_serial', 'edges.pending_identity_certificate_serial',
            ],
            // Database sequences, records of one delivery, edge reports, and local bookkeeping.
            'not compared by a node' => [
                'assistant_settings.revision', 'assistant_turns.provider_revision', 'cache_purges.cache_epoch', 'cache_purges.sequence',
                'dns_clusters.last_reconciled_revision', 'domain_edge_cells.desired_revision', 'domain_edge_placements.desired_revision',
                'domains.active_edge_revision', 'domains.revision_changed_at', 'edge_artifacts.revision', 'edge_artifacts.sequence',
                'edge_revisions.change_log_sequence', 'edge_revisions.revision', 'edges.active_sequence',
                'edges.change_log_applied_sequence', 'edges.change_log_served_sequence', 'edges.change_log_verified_sequence',
                'edges.purge_log_applied_sequence', 'tls_certificates.shared_key_epoch_id', 'tls_orders.dns_revision',
            ],
        ];
        $found = [];
        foreach (Schema::getTableListing(schemaQualified: false) as $table) {
            foreach (Schema::getColumnListing($table) as $column) {
                if (preg_match('/revision|sequence|serial|epoch/', $column) === 1) {
                    $found[] = "{$table}.{$column}";
                }
            }
        }

        $this->assertEqualsCanonicalizing(array_merge(...array_values($decided)), $found);
    }
}
