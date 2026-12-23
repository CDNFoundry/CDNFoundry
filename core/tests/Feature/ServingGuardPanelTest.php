<?php

namespace Tests\Feature;

use App\Filament\Admin\Resources\EdgePools\Pages\ListEdgePools;
use App\Filament\Admin\Resources\Edges\Pages\ListEdges;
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
}
