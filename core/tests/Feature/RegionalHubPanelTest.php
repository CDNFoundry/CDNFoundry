<?php

namespace Tests\Feature;

use App\Filament\Admin\Resources\Edges\Pages\ListEdges;
use App\Filament\Admin\Resources\Edges\Pages\ViewEdge;
use App\Filament\Admin\Resources\Edges\RelationManagers\CellsRelationManager;
use App\Filament\Admin\Resources\Edges\RelationManagers\HubReadersRelationManager;
use App\Filament\Admin\Resources\Edges\Widgets\HubNeedsAttention;
use App\Models\ChangeLogSegment;
use App\Models\Edge;
use App\Models\User;
use App\Support\RegionalHubStatus;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Livewire\Livewire;
use Tests\TestCase;

/** Administrators see regional hubs next to the PoPs, and which PoPs read the change log from each hub. */
class RegionalHubPanelTest extends TestCase
{
    use RefreshDatabase;

    private function edge(string $name, string $kind, array $attributes = []): Edge
    {
        return Edge::withHubs()->create(['name' => $name, 'country_code' => 'DE', 'continent_code' => 'EU', 'kind' => $kind, 'enabled' => true, 'drained' => false, ...$attributes]);
    }

    private function asAdmin(): void
    {
        $this->actingAs(User::factory()->admin()->create());
        Filament::setCurrentPanel(Filament::getPanel('admin'));
    }

    private function segment(int $last, \DateTimeInterface $publishedAt): void
    {
        ChangeLogSegment::query()->create([
            'first_sequence' => $last, 'last_sequence' => $last, 'digest' => hash('sha256', (string) $last), 'previous_digest' => null,
            'entry_count' => 1, 'document' => '{}', 'signature' => str_repeat('a', 128), 'created_at' => $publishedAt, 'published_at' => $publishedAt,
        ]);
    }

    public function test_the_list_shows_hubs_with_a_kind_and_where_each_edge_reads_from(): void
    {
        $this->asAdmin();
        $hub = $this->edge('hub-eu-1', 'hub');
        $viaHub = $this->edge('pop-eu-1', 'pop', ['change_log_source' => $hub->id, 'change_log_source_reported_at' => now()]);
        $viaControl = $this->edge('pop-eu-2', 'pop', ['change_log_source' => 'control', 'change_log_source_reported_at' => now()]);
        $silent = $this->edge('pop-eu-3', 'pop');

        Livewire::test(ListEdges::class)
            ->assertCanSeeTableRecords([$hub, $viaHub, $viaControl, $silent])
            ->assertTableColumnStateSet('kind', 'hub', $hub)
            ->assertTableColumnStateSet('kind', 'pop', $viaHub)
            ->assertTableColumnFormattedStateSet('kind', 'Hub', $hub)
            ->assertTableColumnFormattedStateSet('kind', 'PoP', $viaHub)
            ->assertTableColumnStateSet('change_log_source', 'hub-eu-1', $viaHub)
            ->assertTableColumnStateSet('change_log_source', 'Control', $viaControl)
            ->assertTableColumnStateSet('change_log_source', 'Not reported', $silent)
            ->assertTableColumnStateSet('change_log_source', 'Not applicable', $hub);
    }

    public function test_the_kind_filter_separates_hubs_from_pops(): void
    {
        $this->asAdmin();
        $hub = $this->edge('hub-eu-1', 'hub');
        $pop = $this->edge('pop-eu-1', 'pop');

        Livewire::test(ListEdges::class)->filterTable('kind', 'hub')->assertCanSeeTableRecords([$hub])->assertCanNotSeeTableRecords([$pop])
            ->filterTable('kind', 'pop')->assertCanSeeTableRecords([$pop])->assertCanNotSeeTableRecords([$hub]);
    }

    public function test_an_unknown_source_is_labelled_unknown(): void
    {
        $edge = $this->edge('pop-eu-1', 'pop', ['change_log_source' => 'unknown']);

        $this->assertSame('Unknown', RegionalHubStatus::sourceLabel($edge));
    }

    public function test_only_administrators_can_open_a_hub(): void
    {
        $hub = $this->edge('hub-eu-1', 'hub');
        $this->actingAs(User::factory()->create());
        Filament::setCurrentPanel(Filament::getPanel('admin'));

        $this->get('/admin/edges/'.$hub->id)->assertForbidden();
    }

    public function test_the_hub_page_shows_its_report_and_only_the_hub_tabs(): void
    {
        $this->asAdmin();
        $this->segment(120, now()->subHour());
        $hub = $this->edge('hub-eu-1', 'hub', [
            'change_log_verified_sequence' => 120, 'last_heartbeat_at' => now(),
            'capacity' => ['hub' => ['cache_bytes' => 5 * 1024 * 1024, 'cache_segments' => 4, 'cache_objects' => 90, 'upstream_errors' => 2, 'reported_at' => now()->toIso8601String()]],
        ]);

        Livewire::test(ViewEdge::class, ['record' => $hub->getKey()])
            ->assertSuccessful()
            ->assertSee('Hub report')->assertSee('Verified sequence')->assertSee('120')->assertSee('5.00 MiB')->assertSee('Upstream errors')
            ->assertDontSee('Live edge status');

        $this->assertTrue(HubReadersRelationManager::canViewForRecord($hub, ViewEdge::class));
        $this->assertFalse(CellsRelationManager::canViewForRecord($hub, ViewEdge::class));
        $this->assertFalse(HubReadersRelationManager::canViewForRecord($this->edge('pop-eu-1', 'pop'), ViewEdge::class));
    }

    public function test_the_readers_tab_lists_only_fresh_readers_of_this_hub_with_a_cursor(): void
    {
        $this->asAdmin();
        $hub = $this->edge('hub-eu-1', 'hub');
        $other = $this->edge('hub-eu-2', 'hub');
        $readers = collect(range(1, 3))->map(fn (int $n): Edge => $this->edge("pop-eu-{$n}", 'pop', ['change_log_source' => $hub->id, 'change_log_source_reported_at' => now()]));
        $stale = $this->edge('pop-stale', 'pop', ['change_log_source' => $hub->id, 'change_log_source_reported_at' => now()->subDay()]);
        $elsewhere = $this->edge('pop-elsewhere', 'pop', ['change_log_source' => $other->id, 'change_log_source_reported_at' => now()]);

        Livewire::test(HubReadersRelationManager::class, ['ownerRecord' => $hub, 'pageClass' => ViewEdge::class])
            ->assertCanSeeTableRecords($readers)
            ->assertCanNotSeeTableRecords([$stale, $elsewhere, $hub, $other]);
        $this->assertSame('3', HubReadersRelationManager::getBadge($hub, ViewEdge::class));
    }

    public function test_a_hub_behind_the_newest_segment_needs_attention_after_the_grace_period(): void
    {
        $hub = $this->edge('hub-eu-1', 'hub', ['change_log_verified_sequence' => 50]);
        $this->edge('pop-eu-1', 'pop', ['change_log_source' => $hub->id, 'change_log_source_reported_at' => now()]);
        $this->segment(80, now()->subSeconds(60));

        $this->assertSame([], RegionalHubStatus::problems($hub), 'a segment published a minute ago is within the grace period');

        $this->segment(100, now()->subHour());
        $problems = RegionalHubStatus::problems($hub);
        $this->assertCount(1, $problems);
        $this->assertSame('Hub is behind the change log', $problems[0]['text']);

        $hub->update(['change_log_verified_sequence' => 100]);
        $this->assertSame([], RegionalHubStatus::problems($hub->refresh()));
    }

    public function test_a_hub_with_no_reader_needs_attention_only_while_its_region_has_pops(): void
    {
        $hub = $this->edge('hub-eu-1', 'hub');

        $this->assertSame([], RegionalHubStatus::problems($hub), 'a region without PoPs has nobody to read');

        $this->edge('pop-as-1', 'pop', ['continent_code' => 'AS']);
        $this->assertSame([], RegionalHubStatus::problems($hub), 'a PoP in another region does not count');

        $pop = $this->edge('pop-eu-1', 'pop');
        $this->assertSame(['No edge reads from this hub'], array_column(RegionalHubStatus::problems($hub), 'text'));

        $pop->update(['change_log_source' => $hub->id, 'change_log_source_reported_at' => now()]);
        $this->assertSame([], RegionalHubStatus::problems($hub));
    }

    public function test_a_hub_with_a_fleet_region_counts_the_pops_of_that_region_not_its_continent(): void
    {
        $hub = $this->edge('hub-eu-west', 'hub', ['region' => 'eu-west']);
        $this->edge('pop-eu-east', 'pop', ['region' => 'eu-east']);

        $this->assertSame([], RegionalHubStatus::problems($hub), 'a PoP of the same continent but another Fleet region is not its reader');

        $this->edge('pop-eu-west', 'pop', ['region' => 'eu-west']);
        $this->assertSame(['No edge reads from this hub'], array_column(RegionalHubStatus::problems($hub), 'text'));
    }

    public function test_the_hub_page_renders_needs_attention_and_hides_it_when_clear(): void
    {
        $this->asAdmin();
        $hub = $this->edge('hub-eu-1', 'hub');
        $pop = $this->edge('pop-eu-1', 'pop');

        Livewire::test(HubNeedsAttention::class, ['record' => $hub])->assertSee('hub-attention', false)->assertSee('No edge reads from this hub');

        $pop->update(['change_log_source' => $hub->id, 'change_log_source_reported_at' => now()]);
        Livewire::test(HubNeedsAttention::class, ['record' => $hub])->assertDontSee('hub-attention', false);
    }
}
