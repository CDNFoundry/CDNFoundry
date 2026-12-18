<?php

namespace Tests\Feature;

use App\Actions\CutChangeLogSegment;
use App\Jobs\PublishChangeLogSegments;
use App\Models\ChangeLogEntry;
use App\Models\ChangeLogSegment;
use App\Support\ArtifactSigner;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Facades\Storage;
use RuntimeException;
use Tests\Concerns\CompilesChangeLogDomains;
use Tests\TestCase;

/** The change log is cut into signed, chained segments and written to the object store. */
class ChangeLogPublisherTest extends TestCase
{
    use CompilesChangeLogDomains;
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
    }

    public function test_the_object_store_is_used_only_when_it_is_turned_on_and_has_an_endpoint(): void
    {
        $read = function (array $environment): bool {
            foreach ($environment as $key => $value) {
                putenv($value === null ? $key : "{$key}={$value}");
                $_ENV[$key] = $_SERVER[$key] = $value;
            }

            return (require config_path('change_log.php'))['store_enabled'];
        };

        try {
            $this->assertFalse($read(['OBJECT_STORE_ENABLED' => null, 'OBJECT_STORE_ENDPOINT' => null]), 'off by default');
            $this->assertFalse($read(['OBJECT_STORE_ENABLED' => 'false', 'OBJECT_STORE_ENDPOINT' => 'http://object-store:8333']));
            $this->assertFalse($read(['OBJECT_STORE_ENABLED' => 'true', 'OBJECT_STORE_ENDPOINT' => '']));
            $this->assertTrue($read(['OBJECT_STORE_ENABLED' => 'true', 'OBJECT_STORE_ENDPOINT' => 'http://object-store:8333']));
        } finally {
            $read(['OBJECT_STORE_ENABLED' => null, 'OBJECT_STORE_ENDPOINT' => null]);
        }
    }

    public function test_segments_chain_by_digest_and_verify_with_the_platform_key(): void
    {
        $this->compile($this->domain('first.example.test'));
        config(['change_log.segment_entries' => 3]);

        $segments = [];
        while (($segment = CutChangeLogSegment::execute()) !== null) {
            $segments[] = $segment;
            $segment->update(['published_at' => now()]);
        }

        $this->assertGreaterThanOrEqual(3, count($segments));
        $this->assertNull($segments[0]->previous_digest);
        $covered = [];
        foreach ($segments as $index => $segment) {
            if ($index > 0) {
                $this->assertSame($segments[$index - 1]->digest, $segment->previous_digest);
                $this->assertGreaterThan($segments[$index - 1]->last_sequence, $segment->first_sequence);
            }
            $this->assertSame(hash('sha256', $segment->document), $segment->digest);
            $this->assertTrue(ArtifactSigner::verifySegment($segment->signature, $segment->digest, $segment->first_sequence, $segment->last_sequence, $segment->previous_digest));
            $this->assertFalse(ArtifactSigner::verifySegment($segment->signature, $segment->digest, $segment->first_sequence, $segment->last_sequence + 1, $segment->previous_digest));
            $this->assertLessThanOrEqual(3, $segment->entry_count);
            array_push($covered, ...array_column(json_decode($segment->document, true)['entries'], 'sequence'));
        }
        $this->assertSame(ChangeLogEntry::query()->orderBy('sequence')->pluck('sequence')->map(fn ($value): int => (int) $value)->all(), $covered, 'every entry is in exactly one segment, in order');
    }

    public function test_nothing_is_cut_while_the_previous_segment_is_unpublished(): void
    {
        $this->compile($this->domain());
        config(['change_log.segment_entries' => 2]);
        $this->assertNotNull(CutChangeLogSegment::execute());

        $this->assertNull(CutChangeLogSegment::execute());
    }

    public function test_the_publisher_writes_objects_segments_and_the_head_and_is_idempotent(): void
    {
        $this->publishableDisk();
        $this->compile($this->domain());

        (new PublishChangeLogSegments)->handle();

        $segment = ChangeLogSegment::query()->firstOrFail();
        $this->assertNotNull($segment->published_at);
        $disk = Storage::disk('change_log');
        $file = json_decode($disk->get($segment->objectKey()), true);
        $this->assertSame($segment->digest, hash('sha256', ArtifactSigner::encode($file['document'])));
        $this->assertTrue(ArtifactSigner::verifySegment($file['signature'], $file['digest'], $file['document']['first_sequence'], $file['document']['last_sequence'], $file['document']['previous_digest']));
        foreach ($file['document']['entries'] as $entry) {
            $this->assertSame($entry['digest'], hash('sha256', $disk->get(PublishChangeLogSegments::objectKey($entry['digest']))));
        }
        $this->assertSame($segment->digest, json_decode($disk->get('head.json'), true)['digest']);

        $files = count($disk->allFiles());
        (new PublishChangeLogSegments)->handle();
        $this->assertSame(1, ChangeLogSegment::query()->count());
        $this->assertSame($files, count($disk->allFiles()));
    }

    public function test_a_failed_write_keeps_the_previous_state_and_the_same_segment_is_written_again(): void
    {
        $this->publishableDisk();
        $this->compile($this->domain('first.example.test'));
        (new PublishChangeLogSegments)->handle();
        $published = ChangeLogSegment::query()->firstOrFail();
        $headBefore = Storage::disk('change_log')->get('head.json');

        $this->compile($this->domain('second.example.test'));
        $real = Storage::disk('change_log');
        $failing = true;
        $flaky = \Mockery::mock($real)->makePartial();
        $flaky->shouldReceive('put')->andReturnUsing(function (...$arguments) use (&$failing, $real) {
            if ($failing) {
                throw new RuntimeException('object store unavailable');
            }

            return $real->put(...$arguments);
        });
        Storage::set('change_log', $flaky);

        try {
            (new PublishChangeLogSegments)->handle();
            $this->fail('The failed write was not reported.');
        } catch (RuntimeException $exception) {
            $this->assertSame('object store unavailable', $exception->getMessage());
        }
        $pending = ChangeLogSegment::query()->whereNull('published_at')->firstOrFail();
        $this->assertSame(1, $pending->failed_attempts);
        $this->assertSame($headBefore, $real->get('head.json'), 'the head still names the last published segment');
        $this->assertSame($published->digest, $pending->previous_digest);

        $failing = false;
        (new PublishChangeLogSegments)->handle();

        $this->assertSame(2, ChangeLogSegment::query()->count(), 'the retry wrote the pending segment instead of cutting another');
        $this->assertSame($pending->digest, ChangeLogSegment::query()->orderByDesc('id')->first()->digest);
        $this->assertNotNull($pending->refresh()->published_at);
        $this->assertSame($pending->digest, json_decode($real->get('head.json'), true)['digest']);
    }

    public function test_without_an_object_store_the_publisher_cuts_and_signs_but_uploads_nothing(): void
    {
        config(['change_log.store_enabled' => false]);
        Storage::shouldReceive('disk')->never();
        $this->compile($this->domain());

        (new PublishChangeLogSegments)->handle();

        $segment = ChangeLogSegment::query()->firstOrFail();
        $this->assertNotNull($segment->published_at);
        $this->assertTrue(ArtifactSigner::verifySegment($segment->signature, $segment->digest, $segment->first_sequence, $segment->last_sequence, $segment->previous_digest));
        $this->assertGreaterThan(0, ChangeLogEntry::query()->count());
    }

    public function test_republishing_rebuilds_an_emptied_object_store_in_order(): void
    {
        $this->publishableDisk();
        $this->compile($this->domain('first.example.test'));
        config(['change_log.segment_entries' => 3]);
        (new PublishChangeLogSegments)->handle();
        $segments = ChangeLogSegment::query()->orderBy('first_sequence')->get();
        $this->assertGreaterThan(1, $segments->count());
        Storage::disk('change_log')->deleteDirectory('segments');
        Storage::disk('change_log')->deleteDirectory('objects');

        $this->artisan('cdnf:change-log:republish')->assertSuccessful();
        (new PublishChangeLogSegments)->handle();

        $disk = Storage::disk('change_log');
        foreach ($segments as $segment) {
            $this->assertTrue($disk->exists($segment->objectKey()));
        }
        $this->assertSame($segments->last()->digest, json_decode($disk->get('head.json'), true)['digest']);
        $this->assertSame($segments->count(), ChangeLogSegment::query()->count(), 'no segment was cut again');
    }
}
