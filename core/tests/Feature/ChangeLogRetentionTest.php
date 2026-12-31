<?php

namespace Tests\Feature;

use App\Actions\AppendChangeLogEntries;
use App\Actions\PruneChangeLogHistory;
use App\Jobs\PublishChangeLogSegments;
use App\Jobs\WriteChangeLogSnapshot;
use App\Models\ChangeLogEntry;
use App\Models\ChangeLogObject;
use App\Models\ChangeLogSegment;
use App\Models\ChangeLogSnapshot;
use App\Models\Edge;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

/** What change log retention removes, and what it must keep for snapshots and connected hosts. */
class ChangeLogRetentionTest extends TestCase
{
    use RefreshDatabase;

    /** @param  array<mixed>|null  $body */
    private function append(string $key, ?array $body, string $kind = 'domain'): void
    {
        AppendChangeLogEntries::execute([['kind' => $kind, 'key' => $key, 'body' => $body]]);
    }

    private function publish(): void
    {
        (new PublishChangeLogSegments)->handle();
    }

    private function snapshot(): ChangeLogSnapshot
    {
        (new WriteChangeLogSnapshot)->handle();

        return ChangeLogSnapshot::query()->orderByDesc('sequence')->firstOrFail();
    }

    /** @return array<string, string> the digest by key that a snapshot lists */
    private function listed(ChangeLogSnapshot $snapshot): array
    {
        $listed = [];
        foreach ($snapshot->partDigests() as $digest) {
            foreach (json_decode(ChangeLogObject::query()->findOrFail($digest)->body, true)['entries'] as [$sequence, $kind, $key, $object]) {
                $listed[$key] = $object;
            }
        }
        ksort($listed);

        return $listed;
    }

    /** Appends several revisions, publishing a segment after each round. */
    private function revisions(int $count, int $from = 1): void
    {
        for ($revision = $from; $revision < $from + $count; $revision++) {
            $this->append('busy.test', ['v' => $revision]);
            $this->publish();
        }
    }

    public function test_retention_keeps_three_revisions_and_what_the_snapshots_need(): void
    {
        config(['change_log.retention.object_grace_minutes' => 0, 'change_log.retention.chunk' => 2]);
        $this->append('quiet.test', ['v' => 100]);
        $this->revisions(5);
        $first = $this->snapshot();
        // With one snapshot nothing is removed.
        $this->assertSame(0, PruneChangeLogHistory::floor());
        $this->revisions(2, 6);
        $this->snapshot();
        $this->travel(1)->minutes();

        $result = PruneChangeLogHistory::execute();

        $this->assertSame((int) $first->sequence, PruneChangeLogHistory::floor());
        // Revisions 1 to 4 have at least 3 newer ones and are older than what a reader at the floor sees.
        $this->assertSame(4, $result['entries']);
        $this->assertCount(4, $result['objects']);
        $this->assertSame([['v' => 5], ['v' => 6], ['v' => 7]], ChangeLogEntry::query()->where('key', 'busy.test')->orderBy('sequence')->get()
            ->map(fn (ChangeLogEntry $entry): array => json_decode(ChangeLogObject::query()->findOrFail($entry->digest)->body, true))->all());
        $this->assertSame(1, ChangeLogEntry::query()->where('key', 'quiet.test')->count());
        $this->assertSame((int) $first->sequence + 1, (int) ChangeLogSegment::query()->min('first_sequence'));
        // Every object the older snapshot lists is still there, and a new one can be built.
        foreach ($this->listed($first) as $digest) {
            $this->assertNotNull(ChangeLogObject::query()->find($digest));
        }
        $this->assertEquals(['entries' => 0, 'segments' => [], 'objects' => [], 'more' => false], PruneChangeLogHistory::execute());
        $this->revisions(1, 8);
        $this->assertSame(2, (int) $this->snapshot()->entry_count);
    }

    public function test_retention_removes_nothing_a_connected_host_has_not_read(): void
    {
        config(['change_log.retention.object_grace_minutes' => 0]);
        $this->revisions(5);
        $behind = (int) ChangeLogEntry::query()->orderBy('sequence')->value('sequence');
        $edge = Edge::query()->create([
            'name' => 'pop-1', 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true, 'drained' => false,
            'last_heartbeat_at' => now(), 'change_log_verified_sequence' => $behind + 1, 'change_log_applied_sequence' => $behind,
        ]);
        $this->snapshot();
        $this->revisions(1, 6);
        $this->snapshot();

        $this->assertSame($behind, PruneChangeLogHistory::floor());
        $this->assertSame(0, PruneChangeLogHistory::execute()['entries']);

        // A host that has not been heard from no longer holds it back; it loads a snapshot when it returns.
        $edge->update(['last_heartbeat_at' => now()->subDays(8)]);
        $this->assertGreaterThan($behind, PruneChangeLogHistory::floor());
    }

    public function test_the_prune_command_needs_both_settings(): void
    {
        Queue::fake();
        app(PlatformSettings::class)->update('change_log', ['retention_enabled' => true], null, null);
        $this->artisan('cdnf:change-log:prune')->assertSuccessful();
        Queue::assertNothingPushed();
    }
}
