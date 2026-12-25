<?php

namespace Tests\Feature;

use App\Actions\AppendChangeLogEntries;
use App\Jobs\PublishChangeLogSegments;
use App\Jobs\WriteChangeLogSnapshot;
use App\Models\ChangeLogObject;
use App\Models\ChangeLogSegment;
use App\Models\ChangeLogSnapshot;
use App\Models\Edge;
use App\Support\ArtifactSigner;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Facades\Storage;
use Tests\TestCase;

/** Full snapshots of the change log, and the retention that they make safe. */
class ChangeLogSnapshotTest extends TestCase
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

    private function digestOf(array $body): string
    {
        return hash('sha256', ArtifactSigner::encode($body));
    }

    public function test_a_snapshot_lists_every_live_object_at_the_published_sequence_and_is_signed(): void
    {
        config(['change_log.snapshot.part_entries' => 2]);
        foreach (['a', 'b', 'c', 'gone'] as $key) {
            $this->append("{$key}.test", ['v' => 1]);
        }
        $this->append('gone.test', null);
        $this->append('a.test', ['v' => 2]);
        $this->publish();
        $head = ChangeLogSegment::query()->orderByDesc('last_sequence')->firstOrFail();
        // Appended after the last published segment: the snapshot stands for the segment, not for this.
        $this->append('a.test', ['v' => 3]);
        $this->append('new.test', ['v' => 1]);

        $snapshot = $this->snapshot();

        $this->assertSame((int) $head->last_sequence, (int) $snapshot->sequence);
        $this->assertSame($head->digest, $snapshot->segment_digest);
        $this->assertSame(['a.test' => $this->digestOf(['v' => 2]), 'b.test' => $this->digestOf(['v' => 1]), 'c.test' => $this->digestOf(['v' => 1])], $this->listed($snapshot));
        $this->assertCount(2, $snapshot->partDigests());
        $this->assertSame(3, (int) $snapshot->entry_count);
        $this->assertNotNull($snapshot->published_at);
        $this->assertTrue(sodium_crypto_sign_verify_detached(sodium_hex2bin($snapshot->signature),
            "change-log-snapshot|{$snapshot->digest}|{$snapshot->sequence}|{$snapshot->segment_digest}", sodium_hex2bin(ArtifactSigner::publicKey())));
        $this->assertSame(hash('sha256', $snapshot->document), $snapshot->digest);
        // Built again for the same segment, it is the same one.
        $this->assertSame($snapshot->id, $this->snapshot()->id);
    }

    public function test_a_rotated_signing_key_signs_the_newest_snapshot_again(): void
    {
        $this->append('a.test', ['v' => 1]);
        $this->publish();
        $before = $this->snapshot();

        config(['edge.artifact_signing_key' => 'another-key']);
        $after = $this->snapshot();

        $this->assertSame($before->id, $after->id);
        $this->assertNotSame($before->signature, $after->signature);
        $this->assertTrue(ArtifactSigner::verifySnapshot($after));
        $this->assertNotNull($after->published_at);
    }

    public function test_the_store_holds_the_snapshot_and_a_rebuilt_store_gets_every_object(): void
    {
        config(['change_log.store_enabled' => true]);
        Storage::fake('change_log');
        $this->append('a.test', ['v' => 1]);
        $this->publish();
        $snapshot = $this->snapshot();
        Storage::disk('change_log')->assertExists('snapshot.json');

        // An emptied store, and a log whose first segment retention removed.
        Storage::fake('change_log');
        ChangeLogSegment::query()->delete();
        Queue::fake();
        $this->artisan('cdnf:change-log:republish')->assertSuccessful();
        Queue::assertPushed(WriteChangeLogSnapshot::class);
        (new WriteChangeLogSnapshot)->handle();

        Storage::disk('change_log')->assertExists('snapshot.json');
        Storage::disk('change_log')->assertExists(PublishChangeLogSegments::objectKey($snapshot->partDigests()[0]));
        Storage::disk('change_log')->assertExists(PublishChangeLogSegments::objectKey($this->digestOf(['v' => 1])));
    }

    public function test_the_command_writes_only_when_it_is_on_and_due(): void
    {
        $this->append('a.test', ['v' => 1]);
        $this->publish();
        Queue::fake();
        $this->artisan('cdnf:change-log:snapshot')->assertSuccessful();
        Queue::assertNothingPushed();

        app(PlatformSettings::class)->update('change_log', ['snapshots_enabled' => true], null, null);
        $this->artisan('cdnf:change-log:snapshot')->assertSuccessful();
        Queue::assertPushed(WriteChangeLogSnapshot::class, 1);

        (new WriteChangeLogSnapshot)->handle();
        $this->append('b.test', ['v' => 1]);
        $this->publish();
        Queue::fake();
        $this->artisan('cdnf:change-log:snapshot')->assertSuccessful();
        Queue::assertNothingPushed();

        config(['change_log.snapshot.large_change_entries' => 1]);
        $this->artisan('cdnf:change-log:snapshot')->assertSuccessful();
        Queue::assertPushed(WriteChangeLogSnapshot::class, 1);

        config(['change_log.snapshot.large_change_entries' => 10000]);
        $this->travel(7)->hours();
        Queue::fake();
        $this->artisan('cdnf:change-log:snapshot')->assertSuccessful();
        Queue::assertPushed(WriteChangeLogSnapshot::class, 1);
    }

    public function test_the_snapshot_route_serves_the_newest_published_one(): void
    {
        $edge = Edge::query()->create(['name' => 'pop-1', 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true, 'drained' => false]);
        $this->append('a.test', ['v' => 1]);
        $this->publish();

        $this->withoutMiddleware()->get('/edge/v1/change-log/snapshot')->assertNotFound();
        $snapshot = $this->snapshot();
        $response = $this->withoutMiddleware()->get('/edge/v1/change-log/snapshot')->assertOk();

        $this->assertSame($snapshot->file(), $response->getContent());
    }
}
