<?php

namespace Tests\Feature;

use App\Filament\Admin\Resources\EdgePools\Pages\EditEdgePool;
use App\Filament\Admin\Resources\EdgePools\Pages\ListEdgePools;
use App\Filament\Admin\Resources\Edges\Pages\ListEdges;
use App\Filament\Admin\Resources\Edges\Pages\ViewEdge;
use App\Filament\Admin\Resources\Edges\RelationManagers\CellsRelationManager;
use App\Models\User;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Tests\Support\BuildsServingEdges;
use Tests\TestCase;

/** The confirmations of the panel: what a change reaches, and the typed name for the last serving path. */
class ServingGuardPanelTest extends TestCase
{
    use BuildsServingEdges, RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->actingAs(User::factory()->admin()->create());
        $this->pool = $this->sharedPool();
        Filament::setCurrentPanel(Filament::getPanel('admin'));
    }

    public function test_the_panel_shows_the_impact_and_asks_for_the_name_of_the_last_edge(): void
    {
        $only = $this->pop('pop-1', 1);
        $this->domain('example.com');

        Livewire::test(ListEdges::class)->callTableAction('drain', $only->edge)->assertHasTableActionErrors(['confirm_name' => 'required']);
        Livewire::test(ListEdges::class)->callTableAction('drain', $only->edge, ['confirm_name' => 'pop-2'])->assertHasTableActionErrors(['confirm_name']);
        $this->assertFalse($only->edge->fresh()->drained);
        Livewire::test(ListEdges::class)->callTableAction('drain', $only->edge, ['confirm_name' => 'pop-1'])->assertHasNoTableActionErrors();
        $this->assertTrue($only->edge->fresh()->drained);
    }

    public function test_a_change_that_leaves_something_serving_needs_no_name(): void
    {
        [$sick] = [$this->pop('pop-1', 1), $this->pop('pop-2', 2)];
        $this->domain('example.com');

        Livewire::test(ListEdges::class)->callTableAction('drain', $sick->edge)->assertHasNoTableActionErrors();
        $this->assertTrue($sick->edge->fresh()->drained);
    }

    public function test_withdrawing_the_last_serving_pool_asks_for_its_name(): void
    {
        $this->pop('pop-1', 1);
        $this->domain('example.com');

        Livewire::test(ListEdgePools::class)->callTableAction('withdraw', $this->pool)->assertHasTableActionErrors(['confirm_name' => 'required']);
        $this->assertFalse($this->pool->fresh()->withdrawn);
        Livewire::test(ListEdgePools::class)->callTableAction('withdraw', $this->pool, ['confirm_name' => $this->pool->name])->assertHasNoTableActionErrors();
        $this->assertTrue($this->pool->fresh()->withdrawn);
    }

    public function test_the_pool_page_asks_for_the_name_before_an_anycast_family_goes(): void
    {
        $this->pool->update(['routing_mode' => 'simple_anycast', 'anycast_ipv4' => '8.8.4.80', 'anycast_ipv6' => '2001:4860:4860::80']);
        $this->pop('pop-1', 1);
        $this->domain('example.com');
        $page = fn () => Livewire::test(EditEdgePool::class, ['record' => $this->pool->id]);

        $page()->fillForm(['anycast_ipv6' => '2001:4860:4860::81'])->assertFormFieldHidden('confirm_name')->call('save')->assertHasNoFormErrors();
        $page()->fillForm(['anycast_ipv6' => null])->assertFormFieldVisible('confirm_name')->call('save')->assertHasFormErrors(['confirm_name' => 'required']);
        $this->assertSame('2001:4860:4860::81', $this->pool->fresh()->anycast_ipv6);
        $page()->fillForm(['anycast_ipv6' => null, 'confirm_name' => $this->pool->name])->call('save')->assertHasNoFormErrors();
        $this->assertNull($this->pool->fresh()->anycast_ipv6);
    }

    public function test_the_cell_table_asks_for_the_cell_name_before_the_last_cell_leaves_its_pool(): void
    {
        $only = $this->pop('pop-1', 1);
        $this->pop('pop-2', 2, ipv6: false);
        $only->edge->cells()->create(['slot' => 2, 'name' => 'cell-02', 'edge_pool_id' => $this->pool->id, 'status' => 'ready', 'drained' => true]);
        $this->domain('example.com');
        $cell = $only->edge->cells()->where('slot', 1)->firstOrFail();
        $table = fn () => Livewire::test(CellsRelationManager::class, ['ownerRecord' => $only->edge, 'pageClass' => ViewEdge::class]);

        $table()->callTableAction('unassignPool', $cell)->assertHasTableActionErrors(['confirm_name' => 'required']);
        $this->assertSame($this->pool->id, $cell->fresh()->edge_pool_id);
        $table()->callTableAction('unassignPool', $cell, ['confirm_name' => 'cell-01'])->assertHasNoTableActionErrors();
        $this->assertNull($cell->fresh()->edge_pool_id);
    }
}
