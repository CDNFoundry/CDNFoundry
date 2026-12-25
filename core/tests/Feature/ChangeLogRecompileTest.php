<?php

namespace Tests\Feature;

use App\Actions\AppendDomainChangeLogEntries;
use App\Actions\StartChangeLogRecompile;
use App\Jobs\CompileChangeLogChunk;
use App\Jobs\PublishChangeLogSegments;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\ChangeLogEntry;
use App\Models\ChangeLogRecompile;
use App\Models\ChangeLogRecompileChunk;
use App\Models\Domain;
use App\Models\SystemSetting;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Illuminate\Validation\ValidationException;
use Laravel\Horizon\ProvisioningPlan;
use RuntimeException;
use Tests\Concerns\CompilesChangeLogDomains;
use Tests\TestCase;

/** A platform-wide recompile of the change log runs in chunks, on its own lane, and can be run again safely. */
class ChangeLogRecompileTest extends TestCase
{
    use CompilesChangeLogDomains;
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
    }

    /** Compiles domains the ordinary way, then forgets the log, as a log that predates the current record format. */
    private function domainsWithoutLog(int $count): array
    {
        $domains = [];
        for ($index = 1; $index <= $count; $index++) {
            $domain = $this->domain("recompile-{$index}.example.test");
            $this->compile($domain);
            $domains[] = $domain;
        }

        return $domains;
    }

    private function forgetLog(): void
    {
        DB::table('change_log_heads')->delete();
        DB::table('change_log')->delete();
        DB::table('change_log_objects')->delete();
    }

    /** Domains with no proxied record: they fill chunks and compile to nothing. */
    private function fillerDomains(int $count): void
    {
        foreach (array_chunk(range(1, $count), 500) as $block) {
            DB::table('domains')->insert(array_map(fn (int $index): array => [
                'name' => "filler-{$index}.example.test", 'display_name' => "filler-{$index}.example.test", 'revision' => 1,
                'lifecycle_state' => 'active', 'created_at' => now(), 'updated_at' => now(),
            ], $block));
        }
    }

    private function chunkSize(int $size): void
    {
        $row = SystemSetting::query()->findOrFail('change_log');
        $row->update(['values' => ['recompile_chunk_domains' => $size] + $row->values]);
        app()->forgetInstance(PlatformSettings::class);
    }

    private function runAllChunks(): void
    {
        foreach (ChangeLogRecompileChunk::query()->orderBy('id')->get() as $chunk) {
            (new CompileChangeLogChunk($chunk->id))->handle();
        }
    }

    public function test_a_recompile_writes_the_same_records_a_reconcile_wrote(): void
    {
        $domains = $this->domainsWithoutLog(3);
        $expected = ChangeLogEntry::query()->orderBy('sequence')->get()->mapWithKeys(fn ($entry): array => [$entry->kind."\0".$entry->key => $entry->digest]);
        $this->forgetLog();

        $run = StartChangeLogRecompile::execute();
        $this->runAllChunks();

        $run->refresh();
        $this->assertSame('completed', $run->status);
        $this->assertNull($run->active);
        $this->assertSame(3, $run->domains_compiled);
        $actual = ChangeLogEntry::query()->orderBy('sequence')->get()->mapWithKeys(fn ($entry): array => [$entry->kind."\0".$entry->key => $entry->digest]);
        $this->assertEquals($expected->sortKeys()->all(), $actual->sortKeys()->all(), 'a batched compile writes byte-identical objects');
        $this->assertSame($actual->count(), $run->entries_appended);
        $this->assertCount(count($domains), $actual->keys()->filter(fn (string $key): bool => str_starts_with($key, "domain\0")));
        Queue::assertPushed(PublishChangeLogSegments::class);
    }

    public function test_the_plan_cuts_domain_ids_into_chunks_at_the_setting_even_with_gaps(): void
    {
        $this->fillerDomains(1210);
        Domain::query()->whereBetween('id', [3, 10])->delete();
        $this->chunkSize(500);

        $run = StartChangeLogRecompile::execute();

        $ids = Domain::query()->orderBy('id')->pluck('id')->all();
        $chunks = $run->chunks()->orderBy('first_domain_id')->get();
        $this->assertSame(1202, $run->domains_total);
        $this->assertCount(3, $chunks, '1,202 domains in chunks of 500 are 3 chunks');
        $this->assertSame(500, $run->chunk_domains);
        $this->assertSame([$ids[0], $ids[500], $ids[1000]], $chunks->pluck('first_domain_id')->all());
        $this->assertSame([$ids[500] - 1, $ids[1000] - 1, $ids[1201]], $chunks->pluck('last_domain_id')->all(), 'each chunk ends where the next begins, so no domain is in two');
        Queue::assertPushed(CompileChangeLogChunk::class, 3);
        Queue::assertPushedOn('change_log_recompile', CompileChangeLogChunk::class);
        Queue::assertNotPushed(CompileChangeLogChunk::class, fn (CompileChangeLogChunk $job): bool => $job->queue !== 'change_log_recompile');

        $this->runAllChunks();
        $run->refresh();
        $this->assertSame(1202, $run->domains_compiled);
        $this->assertSame(0, $run->entries_appended, 'a domain that was never proxied has nothing to write');
        $this->assertSame('completed', $run->status);
    }

    public function test_a_chunk_appends_with_few_statements_and_one_ordered_run_of_sequences(): void
    {
        $this->domainsWithoutLog(6);
        $this->forgetLog();
        $run = StartChangeLogRecompile::execute();
        $statements = [];
        DB::listen(function ($query) use (&$statements): void {
            if (str_starts_with(strtolower($query->sql), 'insert into "change_log"')) {
                $statements[] = $query->sql;
            }
        });

        $this->runAllChunks();

        $this->assertCount(1, $statements, 'one multi-row insert holds every entry of the chunk');
        $sequences = ChangeLogEntry::query()->orderBy('sequence')->pluck('sequence')->all();
        $this->assertSame(range($sequences[0], $sequences[0] + count($sequences) - 1), $sequences, 'sequences are contiguous');
        $this->assertSame(6, ChangeLogEntry::query()->where('kind', 'domain')->count());
        $this->assertSame(1, $run->chunks()->count());
    }

    public function test_running_a_chunk_again_or_a_second_recompile_appends_nothing(): void
    {
        $this->domainsWithoutLog(3);
        $this->forgetLog();
        $run = StartChangeLogRecompile::execute();
        $this->runAllChunks();
        $count = ChangeLogEntry::query()->count();

        $chunk = $run->chunks()->firstOrFail();
        $chunk->update(['status' => 'running']);
        (new CompileChangeLogChunk($chunk->id))->handle();
        $this->assertSame($count, ChangeLogEntry::query()->count(), 'a chunk that runs twice, as after a crash before its status update, appends nothing');

        $second = StartChangeLogRecompile::execute(force: true);
        $this->runAllChunks();
        $this->assertNotSame($run->id, $second->id);
        $this->assertSame($count, ChangeLogEntry::query()->count());
        $this->assertSame(0, $second->refresh()->entries_appended);
        $this->assertSame(3, $second->domains_compiled);
    }

    public function test_it_starts_only_when_the_record_format_is_newer_than_the_last_completed_run(): void
    {
        $this->domainsWithoutLog(1);
        $first = StartChangeLogRecompile::execute();
        $this->assertNotNull($first, 'a log never recompiled needs a first run');
        $this->assertSame($first->id, StartChangeLogRecompile::execute()->id, 'a run in flight is returned, not planned again');
        $this->runAllChunks();

        $this->assertNull(StartChangeLogRecompile::execute(), 'the format has not changed, so nothing is recompiled');
        ChangeLogRecompile::query()->whereKey($first->id)->update(['record_format' => AppendDomainChangeLogEntries::RECORD_FORMAT - 1]);
        $next = StartChangeLogRecompile::execute();
        $this->assertNotNull($next, 'a raised record format starts a run');
        $this->assertSame(AppendDomainChangeLogEntries::RECORD_FORMAT, $next->record_format);
    }

    public function test_no_domains_closes_the_run_at_once(): void
    {
        $run = StartChangeLogRecompile::execute();

        $this->assertSame('completed', $run->status);
        $this->assertSame(0, $run->chunks()->count());
        $this->assertNull(StartChangeLogRecompile::execute());
        Queue::assertNothingPushed();
    }

    public function test_an_oversize_domain_is_refused_alone_and_the_rest_is_written(): void
    {
        $domains = $this->domainsWithoutLog(2);
        $this->forgetLog();
        $large = $domains[1];
        for ($index = 0; $index < 300; $index++) {
            $large->dnsRecords()->create(['name' => "h{$index}.{$large->name}", 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', "8.8.8.8{$index}"), 'mode' => 'proxied', 'ttl' => 60,
                'origin' => ['host' => '8.8.8.8', 'port' => 80, 'scheme' => 'http', 'host_header' => "h{$index}.{$large->name}", 'sni' => null, 'verify_tls' => false, 'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => null]]);
        }
        $row = SystemSetting::query()->findOrFail('edge_runtime');
        $row->update(['values' => [...$row->values, 'max_domain_artifact_bytes' => 65536]]);
        app()->forgetInstance(PlatformSettings::class);

        $run = StartChangeLogRecompile::execute();
        $this->runAllChunks();

        $run->refresh();
        $this->assertSame('completed', $run->status, 'a refused domain is counted, it does not fail the run');
        $this->assertSame(1, $run->domains_compiled);
        $this->assertSame(1, $run->domains_rejected);
        $this->assertStringContainsString('exceeds the change log object limit', (string) $run->last_error);
        $this->assertTrue(ChangeLogEntry::query()->where('kind', 'domain')->where('key', $domains[0]->name)->exists());
        $this->assertFalse(ChangeLogEntry::query()->where('kind', 'domain')->where('key', $large->name)->exists(), 'the refused domain keeps the log it had');
    }

    public function test_a_domain_that_is_not_placed_yet_is_skipped_and_a_retired_domain_gets_a_tombstone(): void
    {
        [$retired] = $this->domainsWithoutLog(1);
        $unplaced = $this->domain('unplaced.example.test');
        $retired->dnsRecords()->delete();
        $retired->update(['revision' => $retired->revision + 1]);
        $this->chunkSize(500);

        $run = StartChangeLogRecompile::execute();
        $this->runAllChunks();

        $run->refresh();
        $this->assertSame(1, $run->domains_skipped, 'the unplaced domain waits for its own reconcile');
        $this->assertTrue(ChangeLogEntry::query()->where('key', $retired->name)->where('tombstone', true)->exists());
        $this->assertFalse(ChangeLogEntry::query()->where('key', $unplaced->name)->exists());
    }

    public function test_a_failed_chunk_keeps_the_log_and_the_run_fails_until_it_is_retried(): void
    {
        $this->domainsWithoutLog(3);
        $this->fillerDomains(1000);
        $this->forgetLog();
        $this->chunkSize(500);
        $run = StartChangeLogRecompile::execute();
        $chunks = $run->chunks()->orderBy('id')->get();
        $this->assertCount(3, $chunks);
        (new CompileChangeLogChunk($chunks[0]->id))->handle();
        $before = ChangeLogEntry::query()->count();
        $this->assertGreaterThan(0, $before);

        (new CompileChangeLogChunk($chunks[1]->id))->failed(new RuntimeException('the database went away'));

        $this->assertSame($before, ChangeLogEntry::query()->count(), 'a failed chunk writes nothing and the earlier chunks stay');
        $run->refresh();
        $this->assertSame('running', $run->status, 'a chunk still waiting keeps the run open');
        (new CompileChangeLogChunk($chunks[2]->id))->handle();
        $run->refresh();
        $this->assertSame('failed', $run->status);
        $this->assertNull($run->active);
        $this->assertSame('the database went away', $run->last_error);
        $this->assertSame($run->id, StartChangeLogRecompile::execute()->id, 'a failed run waits for an operator instead of being planned again');
        $this->artisan('cdnf:change-log:recompile', ['--status' => true])->assertFailed();

        Queue::fake();
        $this->artisan('cdnf:change-log:recompile', ['--retry-failed' => true])->assertSuccessful();
        $this->assertSame('running', $run->refresh()->status);
        Queue::assertPushed(CompileChangeLogChunk::class, 1);
        (new CompileChangeLogChunk($chunks[1]->id))->handle();
        $run->refresh();
        $this->assertSame('completed', $run->status);
        $this->assertSame(1003, $run->domains_compiled);
    }

    public function test_a_chunk_of_a_run_that_is_not_in_flight_does_nothing(): void
    {
        $this->domainsWithoutLog(1);
        $this->forgetLog();
        $run = StartChangeLogRecompile::execute();
        $run->update(['status' => 'failed', 'active' => null]);

        (new CompileChangeLogChunk($run->chunks()->firstOrFail()->id))->handle();

        $this->assertSame(0, ChangeLogEntry::query()->count());
    }

    public function test_a_stalled_chunk_is_dispatched_again_and_a_fresh_one_is_not(): void
    {
        $this->domainsWithoutLog(2);
        $this->fillerDomains(600);
        $this->forgetLog();
        $this->chunkSize(500);
        $run = StartChangeLogRecompile::execute();
        $chunks = $run->chunks()->orderBy('id')->get();
        $this->assertCount(2, $chunks);
        Queue::fake();
        ChangeLogRecompileChunk::query()->whereKey($chunks[0]->id)->update(['status' => 'running', 'updated_at' => now()->subMinutes(30)]);

        $this->assertSame(1, StartChangeLogRecompile::dispatchChunks($run), 'only the chunk with no progress for 15 minutes is dispatched');
        Queue::assertPushed(CompileChangeLogChunk::class, fn (CompileChangeLogChunk $job): bool => $job->chunkId === $chunks[0]->id);

        $this->artisan('cdnf:change-log:recompile')->assertSuccessful();
        $this->artisan('cdnf:change-log:recompile', ['--status' => true])->assertSuccessful();
    }

    public function test_the_recompile_has_its_own_bounded_lane_that_no_other_work_shares(): void
    {
        $supervisors = config('horizon.defaults');
        $this->assertSame(['change_log_recompile'], $supervisors['change-log-recompile']['queue']);
        foreach ($supervisors as $name => $supervisor) {
            if ($name !== 'change-log-recompile') {
                $this->assertNotContains('change_log_recompile', $supervisor['queue'], "{$name} must not take recompile work");
            }
        }
        foreach (['production', 'local'] as $environment) {
            $processes = config("horizon.environments.{$environment}.change-log-recompile.maxProcesses");
            $this->assertGreaterThan(0, $processes);
            $this->assertLessThanOrEqual(8, $processes, 'the lane is bounded per Horizon container');
        }
        // An idle lane keeps one worker: four always-on workers pushed the Horizon container past its memory limit.
        $this->assertSame('auto', $supervisors['change-log-recompile']['balance']);
        $production = ProvisioningPlan::get('test')->parsed['production']['change-log-recompile'];
        $this->assertSame(1, $production->minProcesses, 'Horizon refuses a minimum below one');
        $this->assertSame(4, $production->maxProcesses);
        $this->assertTrue($production->autoScaling());
        $this->assertArrayHasKey('redis:change_log_recompile', config('horizon.waits'));
        $this->assertSame('edge', (new ReconcileEdgeDomain(1))->queue, 'a customer change stays on the edge lane');
        $this->assertSame('change_log_recompile', (new CompileChangeLogChunk(1))->queue);
    }

    public function test_the_chunk_size_is_a_bounded_platform_setting(): void
    {
        $settings = app(PlatformSettings::class);
        $this->assertSame(1000, $settings->integer('change_log', 'recompile_chunk_domains'));
        $off = ['snapshots_enabled' => false, 'retention_enabled' => false];
        $this->assertSame(500, $settings->validate('change_log', ['recompile_chunk_domains' => 500] + $off)['recompile_chunk_domains']);
        $this->assertSame(2000, $settings->validate('change_log', ['recompile_chunk_domains' => 2000] + $off)['recompile_chunk_domains']);
        foreach ([499, 2001] as $invalid) {
            try {
                $settings->validate('change_log', ['recompile_chunk_domains' => $invalid] + $off);
                $this->fail("{$invalid} must be refused");
            } catch (ValidationException) {
                $this->addToAssertionCount(1);
            }
        }
    }
}
