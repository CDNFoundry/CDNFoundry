<?php

namespace Tests\Feature;

use App\Actions\AppendDomainChangeLogEntries;
use App\Actions\AssignCellToPool;
use App\Actions\PromoteReadyEdgePlacements;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\ChangeLogEntry;
use App\Models\ChangeLogObject;
use App\Models\Domain;
use App\Models\DomainEdgeCell;
use App\Models\DomainEdgePlacement;
use App\Models\Edge;
use App\Models\EdgeArtifact;
use App\Models\EdgePool;
use App\Models\EdgeRevision;
use App\Models\Operation;
use App\Support\ComputedPlacement;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Str;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

/** Placement as change log objects, and a host acknowledging a revision by the sequence it serves. Both are off by default. */
class ComputedPlacementTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
    }

    /** The same vectors are in edge-agent/change_log_placement_test.go: a host and the control plane must agree. */
    public function test_the_ranking_matches_the_agent(): void
    {
        foreach ([
            'one.test' => [4, 3, 1, 5, 2], 'example.test' => [1, 5, 3, 4, 2], 'only.test' => [3, 2, 4, 5, 1],
            'moved.test' => [5, 1, 4, 2, 3], 'both.test' => [1, 4, 3, 2, 5],
        ] as $domain => $order) {
            $this->assertSame(array_map(fn (int $slot): string => "cell-0{$slot}", $order), ComputedPlacement::rank($domain, ['cell-01', 'cell-02', 'cell-03', 'cell-04', 'cell-05']));
        }
    }

    public function test_both_settings_are_off_and_nothing_about_placement_is_logged(): void
    {
        [$edge, $domain] = $this->placedDomain();

        $this->assertFalse(ComputedPlacement::publishing());
        $this->assertFalse(ComputedPlacement::acknowledgingBySequence());
        $this->assertSame(1, AppendDomainChangeLogEntries::currentFormat());
        $this->assertFalse(ChangeLogEntry::query()->whereIn('kind', ['placement', 'edge_location'])->exists());
        $this->assertNull(EdgeRevision::query()->where('domain_id', $domain->id)->value('change_log_sequence'));
        $edge->update(['drained' => true]);
        $this->assertFalse(ChangeLogEntry::query()->where('kind', 'edge_location')->exists());
    }

    public function test_a_compiled_domain_logs_its_placement_after_its_record_and_the_revision_keeps_the_sequence(): void
    {
        $this->publish();
        [$edge, $domain, $pool] = $this->placedDomain();

        $entries = ChangeLogEntry::query()->orderBy('sequence')->get();
        $placement = $entries->where('kind', 'placement')->sole();
        $this->assertGreaterThan($entries->where('kind', 'domain')->sole()->sequence, $placement->sequence);
        $this->assertSame((int) $placement->sequence, (int) EdgeRevision::query()->where('domain_id', $domain->id)->value('change_log_sequence'));
        $body = $this->latest('placement', $domain->name);
        $this->assertSame([$domain->name, 1, [$pool->name], []], [$body['domain'], $body['revision'], $body['pools'], $body['overrides']], 'a new domain is placed where the host computes it, so it needs no override');
        $cells = $this->latest('edge_location', $edge->id)['cells'][$pool->name];
        $this->assertSame(['cell-01', 'cell-02', 'cell-03'], $cells);
        $this->assertSame(ComputedPlacement::rank($domain->name, $cells)[0], DomainEdgeCell::query()->where('domain_id', $domain->id)->sole()->targetCell->name);
        $this->assertSame(1, $this->latest('pool', $pool->name)['replicas_per_edge']);
    }

    public function test_a_placement_the_host_would_compute_differently_is_an_explicit_override(): void
    {
        [$edge, $domain, $pool] = $this->placedDomain();
        $row = DomainEdgeCell::query()->where('domain_id', $domain->id)->sole();
        $other = $edge->cells()->where('edge_pool_id', $pool->id)->where('name', ComputedPlacement::rank($domain->name, ['cell-01', 'cell-02', 'cell-03'])[2])->sole();
        $row->update(['target_cell_id' => $other->id]);
        EdgeArtifact::query()->delete();
        $this->publish();

        (new ReconcileEdgeDomain($domain->id))->handle();

        $this->assertSame([$edge->id => [$other->name]], $this->latest('placement', $domain->name)['overrides']);
    }

    public function test_a_host_change_is_one_entry_and_a_removed_host_is_a_tombstone(): void
    {
        $this->publish();
        [$edge, , $pool] = $this->placedDomain();
        $before = ChangeLogEntry::query()->count();

        $edge->update(['last_heartbeat_at' => now()]);
        $this->assertSame($before, ChangeLogEntry::query()->count(), 'a heartbeat is not a location change');
        $edge->update(['drained' => true]);
        $this->assertSame($before + 1, ChangeLogEntry::query()->count());
        $this->assertFalse($this->latest('edge_location', $edge->id)['serving']);
        $edge->update(['drained' => false]);

        $cell = $edge->cells()->whereNull('edge_pool_id')->orderBy('slot')->firstOrFail();
        app(AssignCellToPool::class)->handle($pool, $cell, null, null);
        $this->assertContains($cell->name, $this->latest('edge_location', $edge->id)['cells'][$pool->name]);

        $spare = Edge::query()->create(['name' => 'spare', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true]);
        $spare->delete();
        $this->assertTrue((bool) ChangeLogEntry::query()->where('kind', 'edge_location')->where('key', $spare->id)->orderByDesc('sequence')->first()->tombstone);
    }

    public function test_a_global_reconcile_writes_every_host_before_the_first_domain(): void
    {
        [$edge] = $this->placedDomain();
        $this->publish();
        $operation = Operation::query()->create(['type' => 'edge.global_reconcile', 'status' => 'pending', 'input' => []]);

        (new ReconcileAllEdgeDomains($operation->id))->handle();

        $this->assertTrue($this->latest('edge_location', $edge->id)['serving']);
        Queue::assertPushed(ReconcileEdgeDomain::class);
    }

    public function test_a_retired_domain_drops_its_placement(): void
    {
        $this->publish();
        [, $domain] = $this->placedDomain();
        $domain->dnsRecords()->delete();
        $domain->increment('revision');

        (new ReconcileEdgeDomain($domain->id))->handle();

        $this->assertTrue((bool) ChangeLogEntry::query()->where('kind', 'placement')->orderByDesc('sequence')->first()->tombstone);
    }

    /** @return iterable<string, array{bool, int, array<string, mixed>|null, bool}> */
    public static function reports(): iterable
    {
        $clean = ['refused' => [], 'refused_more' => false];
        yield 'the sequence is served' => [true, 0, $clean, true];
        yield 'the setting is off' => [false, 0, $clean, false];
        yield 'the host is one entry behind' => [true, -1, $clean, false];
        yield 'the agent does not say what it withheld' => [true, 0, null, false];
        yield 'more was withheld than it lists' => [true, 0, ['refused' => [], 'refused_more' => true], false];
        yield 'this domain was withheld' => [true, 0, ['refused' => [['sequence' => 1, 'kind' => 'domain', 'key' => 'placed.example']], 'refused_more' => false], false];
        yield 'a shared object was refused' => [true, 0, ['refused' => [['sequence' => 1, 'kind' => 'pool', 'key' => 'any']], 'refused_more' => false], false];
        yield 'another domain was withheld' => [true, 0, ['refused' => [['sequence' => 1, 'kind' => 'placement', 'key' => 'other.example']], 'refused_more' => false], true];
    }

    /** @param array<string, mixed>|null $report */
    #[DataProvider('reports')]
    public function test_a_revision_is_deployed_by_sequence_only_when_the_host_serves_it(bool $enabled, int $offset, ?array $report, bool $deployed): void
    {
        $this->publish($enabled);
        [$edge, $domain] = $this->placedDomain();
        $sequence = (int) EdgeRevision::query()->where('domain_id', $domain->id)->value('change_log_sequence');
        // The artifact is never acknowledged, so only the served sequence can deploy the revision.
        $edge->update(['active_sequence' => 0, 'change_log_served_sequence' => $sequence + $offset, 'capacity' => [...$edge->capacity, ...($report === null ? [] : ['change_log_shadow' => $report])]]);

        PromoteReadyEdgePlacements::execute();

        $this->assertSame($deployed ? 'active' : 'deploying', DomainEdgePlacement::query()->where('domain_id', $domain->id)->value('state'));
    }

    public function test_a_host_without_the_log_is_still_acknowledged_by_its_artifact(): void
    {
        $this->publish(true);
        [$edge, $domain] = $this->placedDomain();
        $edge->update(['active_sequence' => EdgeArtifact::query()->max('sequence')]);

        PromoteReadyEdgePlacements::execute();

        $this->assertSame('active', DomainEdgePlacement::query()->where('domain_id', $domain->id)->value('state'));
    }

    private function publish(bool $acknowledge = false): void
    {
        app(PlatformSettings::class)->update('edge_runtime', ['publish_placement' => true, 'acknowledge_by_sequence' => $acknowledge]);
    }

    /** @return array<string, mixed> */
    private function latest(string $kind, string $key): array
    {
        $digest = ChangeLogEntry::query()->where('kind', $kind)->where('key', $key)->orderByDesc('sequence')->firstOrFail()->digest;

        return json_decode(ChangeLogObject::query()->findOrFail($digest)->body, true, 32, JSON_THROW_ON_ERROR);
    }

    /** @return array{Edge, Domain, EdgePool} */
    private function placedDomain(): array
    {
        $edge = Edge::query()->create([
            'name' => 'edge', 'enabled' => true, 'registered_at' => now(), 'last_heartbeat_at' => now(),
            'capacity' => ['listener_ready' => true], 'country_code' => 'SG', 'continent_code' => 'AS',
        ]);
        $pool = EdgePool::query()->create(['name' => 'placement-pool', 'kind' => 'shared', 'enabled' => true, 'withdrawn' => false, 'revision' => 1, 'minimum_ready_cells' => 1, 'replicas_per_edge' => 1]);
        EdgePool::query()->whereKeyNot($pool->id)->update(['enabled' => false]);
        $edge->poolEndpoints()->create(['edge_pool_id' => $pool->id, 'ipv4' => '192.0.2.10', 'revision' => 1]);
        for ($slot = 1; $slot <= 4; $slot++) {
            $edge->cells()->create(['slot' => $slot, 'edge_pool_id' => $slot <= 3 ? $pool->id : null, 'status' => 'ready']);
        }
        if (ComputedPlacement::publishing()) {
            $operation = Operation::query()->create(['type' => 'edge.global_reconcile', 'status' => 'pending', 'input' => []]);
            (new ReconcileAllEdgeDomains($operation->id))->handle();
        }
        $domain = Domain::query()->create(['name' => 'placed.example', 'display_name' => 'Placed', 'revision' => 1, 'lifecycle_state' => 'active', 'waf_profile' => 'off']);
        $domain->dnsRecords()->create([
            'id' => (string) Str::uuid(), 'name' => 'www.placed.example', 'type' => 'A', 'content' => '192.0.2.20', 'content_hash' => hash('sha256', 'www'), 'mode' => 'proxied', 'ttl' => 60,
            'origin' => ['host' => 'origin.example', 'port' => 443, 'scheme' => 'https', 'host_header' => 'www.placed.example', 'sni' => 'origin.example', 'verify_tls' => true, 'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => null],
        ]);
        (new ReconcileEdgeDomain($domain->id))->handle();

        return [$edge->refresh(), $domain->refresh(), $pool->refresh()];
    }
}
