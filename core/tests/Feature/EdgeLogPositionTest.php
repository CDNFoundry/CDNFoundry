<?php

namespace Tests\Feature;

use App\Filament\Admin\Resources\Edges\Pages\ViewEdge;
use App\Models\ChangeLogEntry;
use App\Models\ChangeLogSegment;
use App\Models\Edge;
use App\Models\User;
use App\Support\EdgeLogPosition;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Livewire\Livewire;
use Tests\TestCase;

/** An edge's page and its API say which change log sequence the edge serves, and how far behind that is. */
class EdgeLogPositionTest extends TestCase
{
    use RefreshDatabase;

    private function edge(?int $served): Edge
    {
        return Edge::query()->create([
            'name' => 'pop-'.($served ?? 'none'), 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true, 'drained' => false,
            'change_log_served_sequence' => $served,
        ]);
    }

    private function log(int $entries, int $published): void
    {
        $rows = [];
        for ($sequence = 1; $sequence <= $entries; $sequence++) {
            $rows[] = ['sequence' => $sequence, 'kind' => 'domain', 'key' => "d{$sequence}.test", 'digest' => null, 'previous_digest' => null, 'tombstone' => true, 'created_at' => now()];
        }
        foreach (array_chunk($rows, 100) as $chunk) {
            ChangeLogEntry::query()->insert($chunk);
        }
        ChangeLogSegment::query()->create([
            'first_sequence' => 1, 'last_sequence' => $published, 'digest' => hash('sha256', 'seg'), 'previous_digest' => null,
            'entry_count' => $published, 'document' => '{}', 'signature' => str_repeat('a', 128), 'created_at' => now(), 'published_at' => now(),
        ]);
    }

    public function test_entries_behind_are_counted_up_to_what_is_published(): void
    {
        $this->log(12, 10);

        $this->assertSame(['served_sequence' => 7, 'published_sequence' => 10, 'entries_behind' => 3, 'more_behind' => false], EdgeLogPosition::of($this->edge(7)));
        $this->assertSame('Up to date', EdgeLogPosition::behindLabel($this->edge(10)));
        $this->assertSame('Not reported', EdgeLogPosition::servedLabel($this->edge(null)));
        $this->assertSame('Not serving from the log', EdgeLogPosition::servedLabel($this->edge(0)));
        $this->assertSame('Not applicable', EdgeLogPosition::behindLabel(Edge::query()->where('name', 'pop-0')->firstOrFail()));
    }

    public function test_a_far_behind_edge_is_counted_only_to_the_limit(): void
    {
        $this->log(1100, 1100);

        $edge = $this->edge(1);

        $this->assertSame(EdgeLogPosition::COUNT_LIMIT, EdgeLogPosition::of($edge)['entries_behind']);
        $this->assertSame('More than 1,000 entries', EdgeLogPosition::behindLabel($edge));
    }

    public function test_the_page_and_the_api_show_it(): void
    {
        $this->log(10, 10);
        $edge = $this->edge(8);
        $admin = User::factory()->admin()->create();

        $this->actingAs($admin)->getJson("/api/admin/edges/{$edge->id}")->assertOk()
            ->assertJsonPath('data.change_log_position.served_sequence', 8)
            ->assertJsonPath('data.change_log_position.entries_behind', 2);
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        Livewire::test(ViewEdge::class, ['record' => $edge->id])->assertSee('Served log sequence')->assertSee('Behind the log')->assertSee('2 entries');
    }
}
