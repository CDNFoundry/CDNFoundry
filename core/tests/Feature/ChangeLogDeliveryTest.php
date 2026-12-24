<?php

namespace Tests\Feature;

use App\Actions\CutChangeLogSegment;
use App\Jobs\PublishChangeLogSegments;
use App\Models\ChangeLogSegment;
use App\Models\Edge;
use App\Support\EdgeCertificateAuthority;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Facades\Storage;
use Illuminate\Testing\TestResponse;
use Tests\Concerns\CompilesChangeLogDomains;
use Tests\TestCase;

/** Hubs, and agents that fall back to the control region, read the signed log through the edge endpoints. */
class ChangeLogDeliveryTest extends TestCase
{
    use CompilesChangeLogDomains;
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->publishableDisk();
    }

    public function test_the_endpoints_refuse_an_unauthenticated_caller(): void
    {
        $this->getJson('/edge/v1/change-log/segments')->assertUnauthorized();
        $this->getJson('/edge/v1/change-log/segments/1')->assertUnauthorized();
        $this->postJson('/edge/v1/hub/heartbeat', [])->assertUnauthorized();
    }

    public function test_a_hub_reads_the_published_segments_after_a_cursor(): void
    {
        $this->compile($this->domain());
        config(['change_log.segment_entries' => 2]);
        $this->publish();
        $headers = $this->identity($this->enrol('hub'));
        $segments = ChangeLogSegment::query()->orderBy('first_sequence')->get();
        $this->assertGreaterThanOrEqual(2, $segments->count());

        $all = $this->withHeaders($headers)->getJson('/edge/v1/change-log/segments?after=0')->assertOk();
        $this->assertSame($segments->pluck('digest')->all(), array_column($all->json('data'), 'digest'));
        $this->assertSame($segments->last()->digest, $all->json('head.digest'));
        $this->assertSame('"'.$segments->last()->digest.'"', $all->headers->get('ETag'));

        $rest = $this->withHeaders($headers)->getJson('/edge/v1/change-log/segments?after='.$segments->first()->last_sequence)->assertOk();
        $this->assertSame($segments->skip(1)->pluck('digest')->values()->all(), array_column($rest->json('data'), 'digest'));
        $this->assertSame($segments->first()->digest, $rest->json('data.0.previous_digest') === null ? null : $segments->first()->digest);
    }

    public function test_an_unpublished_segment_is_never_listed_or_served(): void
    {
        $this->compile($this->domain());
        $segment = CutChangeLogSegment::execute();
        $headers = $this->identity($this->enrol('hub'));

        $this->withHeaders($headers)->get('/edge/v1/change-log/segments?after=0')->assertStatus(304);
        $this->withHeaders($headers)->get('/edge/v1/change-log/segments/'.$segment->first_sequence)->assertNotFound();
    }

    public function test_nothing_new_answers_304_and_the_wait_is_bounded(): void
    {
        $this->compile($this->domain());
        $this->publish();
        $head = (int) ChangeLogSegment::query()->max('last_sequence');
        config(['change_log.delivery.wait_maximum_seconds' => 1, 'change_log.delivery.poll_interval_milliseconds' => 100]);
        $headers = $this->identity($this->enrol('hub'));

        $started = microtime(true);
        $response = $this->withHeaders($headers)->get("/edge/v1/change-log/segments?after={$head}&wait=3600");
        $elapsed = microtime(true) - $started;

        $response->assertStatus(304);
        $this->assertGreaterThanOrEqual(0.9, $elapsed, 'a long poll waits for a segment');
        $this->assertLessThan(5, $elapsed, 'the wait is capped by configuration, not by the caller');
        $this->assertNotEmpty($response->headers->get('ETag'));
    }

    public function test_a_segment_and_an_object_are_served_exactly_as_published_and_honour_etags(): void
    {
        $this->compile($this->domain());
        $this->publish();
        $segment = ChangeLogSegment::query()->orderBy('first_sequence')->firstOrFail();
        $headers = $this->identity($this->enrol('hub'));

        $served = $this->withHeaders($headers)->get('/edge/v1/change-log/segments/'.$segment->first_sequence)->assertOk();
        $this->assertSame(PublishChangeLogSegments::segmentFile($segment), $served->getContent());
        $this->assertStringContainsString('immutable', (string) $served->headers->get('Cache-Control'));
        $this->withHeaders($headers + ['If-None-Match' => '"'.$segment->digest.'"'])->get('/edge/v1/change-log/segments/'.$segment->first_sequence)->assertStatus(304);

        $digest = collect(json_decode($segment->document, true)['entries'])->pluck('digest')->filter()->first();
        $object = $this->withHeaders($headers)->get('/edge/v1/change-log/objects/'.$digest)->assertOk();
        $this->assertSame($digest, hash('sha256', $object->getContent()));
        $this->withHeaders($headers)->get('/edge/v1/change-log/objects/'.str_repeat('a', 64))->assertNotFound();
        $this->withHeaders($headers)->get('/edge/v1/change-log/objects/not-a-digest')->assertNotFound();
    }

    public function test_a_store_outage_answers_503_and_never_500(): void
    {
        $this->compile($this->domain());
        $this->publish();
        $segment = ChangeLogSegment::query()->firstOrFail();
        $headers = $this->identity($this->enrol('hub'));
        Storage::shouldReceive('disk')->andThrow(new \RuntimeException('store down'));

        $this->withHeaders($headers)->getJson('/edge/v1/change-log/segments/'.$segment->first_sequence)->assertStatus(503)->assertJsonPath('error.code', 'change_log_unavailable');
    }

    public function test_without_an_object_store_segments_and_objects_come_from_postgresql(): void
    {
        $this->compile($this->domain());
        config(['change_log.store_enabled' => false]);
        Storage::shouldReceive('disk')->never();
        (new PublishChangeLogSegments)->handle();
        $segment = ChangeLogSegment::query()->orderBy('first_sequence')->firstOrFail();
        $this->assertNotNull($segment->published_at, 'a segment in PostgreSQL is delivered');
        $headers = $this->identity($this->enrol('hub'));

        $list = $this->withHeaders($headers)->getJson('/edge/v1/change-log/segments?after=0')->assertOk();
        $this->assertSame($segment->digest, $list->json('data.0.digest'));
        $served = $this->withHeaders($headers)->get('/edge/v1/change-log/segments/'.$segment->first_sequence)->assertOk();
        $this->assertSame(PublishChangeLogSegments::segmentFile($segment), $served->getContent());
        $digest = collect(json_decode($segment->document, true)['entries'])->pluck('digest')->filter()->first();
        $object = $this->withHeaders($headers)->get('/edge/v1/change-log/objects/'.$digest)->assertOk();
        $this->assertSame($digest, hash('sha256', $object->getContent()));
        $this->withHeaders($headers)->get('/edge/v1/change-log/objects/'.str_repeat('b', 64))->assertNotFound();
    }

    public function test_a_pop_agent_may_read_the_log_as_its_fallback(): void
    {
        $this->compile($this->domain());
        $this->publish();

        $this->withHeaders($this->identity($this->enrol('pop')))->getJson('/edge/v1/change-log/segments?after=0')->assertOk();
    }

    public function test_a_hub_cannot_use_the_runtime_endpoints_and_a_pop_cannot_report_as_a_hub(): void
    {
        $hub = $this->enrol('hub');
        $this->withHeaders($this->identity($hub))->getJson('/edge/v1/tasks')->assertForbidden();
        $this->withHeaders($this->identity($hub))->getJson('/edge/v1/config/manifest')->assertForbidden();
        $this->withHeaders($this->identity($this->enrol('pop')))->postJson('/edge/v1/hub/heartbeat', ['agent_version' => '1', 'verified_sequence' => 3])->assertForbidden();
    }

    public function test_a_hub_heartbeat_records_its_verified_sequence_and_cache(): void
    {
        $hub = $this->enrol('hub');

        $this->withHeaders($this->identity($hub))->postJson('/edge/v1/hub/heartbeat', ['agent_version' => '2.9.0', 'verified_sequence' => 41, 'cache_bytes' => 1000, 'cache_segments' => 4, 'cache_objects' => 90])
            ->assertOk()->assertJsonStructure(['data' => ['head_sequence']]);

        $hub = Edge::withHubs()->findOrFail($hub->id);
        $this->assertSame(41, (int) $hub->change_log_verified_sequence);
        $this->assertSame(1000, $hub->capacity['hub']['cache_bytes']);
        $this->assertNotNull($hub->last_heartbeat_at);
    }

    public function test_a_hub_is_invisible_to_every_serving_query(): void
    {
        $this->enrol('hub');
        $pop = $this->enrol('pop');

        $this->assertSame([$pop->id], Edge::query()->pluck('id')->all());
        $this->assertSame(2, Edge::withHubs()->count());
        $this->assertSame(0, Edge::withHubs()->where('kind', 'hub')->firstOrFail()->cells()->count());
    }

    public function test_enrolling_a_hub_creates_no_cells_and_needs_no_shared_pool(): void
    {
        $this->assertSame(0, Artisan::call('cdnf:edges:enroll', ['name' => 'hub-eu', '--country' => 'DE', '--continent' => 'EU', '--hub' => true]));
        $payload = json_decode(trim(Artisan::output()), true, flags: JSON_THROW_ON_ERROR);

        $hub = Edge::withHubs()->findOrFail($payload['edge_id']);
        $this->assertTrue($hub->isHub());
        $this->assertSame(0, $hub->cells()->count());
        $this->assertNull($payload['pool_id']);
        $this->assertSame(1, Artisan::call('cdnf:edges:enroll', ['name' => 'hub-eu', '--country' => 'DE', '--continent' => 'EU', '--hub' => true]), 'names stay unique across kinds');
        $this->assertDatabaseHas('audit_logs', ['action' => 'edge.hub_created']);
    }

    public function test_a_pop_heartbeat_records_the_verified_sequence(): void
    {
        $pop = $this->enrol('pop');
        $pop->cells()->create(['slot' => 1, 'edge_pool_id' => null, 'status' => 'unassigned']);

        $this->withHeaders($this->identity($pop))->postJson('/edge/v1/heartbeat', [
            'agent_version' => '2.9.0', 'listener_ready' => true, 'active_sequence' => 0, 'change_log_verified_sequence' => 77,
            'cells' => [['name' => 'cell-01', 'status' => 'ready', 'capacity' => ['ready' => true]]],
        ])->assertOk();

        $this->assertSame(77, (int) $pop->refresh()->change_log_verified_sequence);
    }

    public function test_a_pop_heartbeat_records_the_applied_sequence_and_the_comparison(): void
    {
        $pop = $this->enrol('pop');
        $pop->cells()->create(['slot' => 1, 'edge_pool_id' => null, 'status' => 'unassigned']);
        $shadow = ['applied_sequence' => 80, 'segments_applied' => 4, 'compared' => 10, 'equal' => 9, 'artifact_ahead' => 1, 'log_ahead' => 0, 'missing' => 0, 'invalid' => 0, 'differences' => 0, 'entries_rejected' => 2, 'rejection' => 'segment is out of order', 'samples' => ['one.example.test: origin differs']];

        $this->withHeaders($this->identity($pop))->postJson('/edge/v1/heartbeat', [
            'agent_version' => '2.9.0', 'listener_ready' => true, 'active_sequence' => 0, 'change_log_verified_sequence' => 80, 'change_log_applied_sequence' => 80, 'change_log_shadow' => $shadow,
            'cells' => [['name' => 'cell-01', 'status' => 'ready', 'capacity' => ['ready' => true]]],
        ])->assertOk();

        $pop->refresh();
        $this->assertSame(80, (int) $pop->change_log_applied_sequence);
        $this->assertSame(9, $pop->capacity['change_log_shadow']['equal']);
        $this->assertSame('segment is out of order', $pop->capacity['change_log_shadow']['rejection']);
        $this->withHeaders($this->identity($pop))->postJson('/edge/v1/heartbeat', [
            'agent_version' => '2.9.0', 'listener_ready' => true, 'active_sequence' => 0, 'change_log_applied_sequence' => -1,
            'cells' => [['name' => 'cell-01', 'status' => 'ready', 'capacity' => ['ready' => true]]],
        ])->assertUnprocessable();
    }

    public function test_a_pop_heartbeat_records_the_served_sequence_and_what_it_withheld(): void
    {
        $pop = $this->enrol('pop');
        $pop->cells()->create(['slot' => 1, 'edge_pool_id' => null, 'status' => 'unassigned']);

        $this->sendHeartbeat($pop, ['change_log_applied_sequence' => 90, 'change_log_served_sequence' => 88, 'change_log_shadow' => ['log_only' => 1, 'refused' => [], 'refused_more' => false]])->assertOk();
        $pop->refresh();
        $this->assertSame(88, (int) $pop->change_log_served_sequence);
        $this->assertSame([[], false, 1], [$pop->capacity['change_log_shadow']['refused'], $pop->capacity['change_log_shadow']['refused_more'], $pop->capacity['change_log_shadow']['log_only']]);

        $withheld = ['sequence' => 88, 'kind' => 'domain', 'key' => 'one.example.test'];
        $this->sendHeartbeat($pop, ['change_log_shadow' => ['refused' => [$withheld], 'refused_more' => true]])->assertOk();
        $this->assertSame([$withheld], $pop->refresh()->capacity['change_log_shadow']['refused']);
        $this->sendHeartbeat($pop, ['change_log_shadow' => ['refused' => array_fill(0, 21, $withheld)]])->assertUnprocessable();
    }

    public function test_a_pop_heartbeat_records_the_source_it_reads_the_log_from(): void
    {
        $pop = $this->enrol('pop');
        $hub = $this->enrol('hub');
        $pop->cells()->create(['slot' => 1, 'edge_pool_id' => null, 'status' => 'unassigned']);

        $this->sendHeartbeat($pop, ['change_log_source' => $hub->id])->assertOk();
        $pop->refresh();
        $this->assertSame($hub->id, $pop->change_log_source);
        $this->assertNotNull($pop->change_log_source_reported_at);

        $this->sendHeartbeat($pop, ['change_log_source' => 'control'])->assertOk();
        $this->assertSame('control', $pop->refresh()->change_log_source);
    }

    public function test_an_unknown_source_is_stored_as_unknown(): void
    {
        $pop = $this->enrol('pop');
        $otherPop = $this->enrol('pop');
        $pop->cells()->create(['slot' => 1, 'edge_pool_id' => null, 'status' => 'unassigned']);

        foreach (['hub-that-does-not-exist', '4c1ad0c4-0d0b-4a5b-9f55-3b1f5f1f6d11', $otherPop->id] as $reported) {
            $this->sendHeartbeat($pop, ['change_log_source' => $reported])->assertOk();
            $this->assertSame('unknown', $pop->refresh()->change_log_source, 'a source that names no hub is not trusted as a hub');
        }
    }

    public function test_a_source_longer_than_the_limit_is_refused(): void
    {
        $pop = $this->enrol('pop');
        $pop->cells()->create(['slot' => 1, 'edge_pool_id' => null, 'status' => 'unassigned']);

        $this->sendHeartbeat($pop, ['change_log_source' => str_repeat('a', 65)])->assertUnprocessable();
    }

    public function test_a_heartbeat_without_a_source_keeps_the_recorded_one(): void
    {
        $pop = $this->enrol('pop');
        $pop->cells()->create(['slot' => 1, 'edge_pool_id' => null, 'status' => 'unassigned']);
        $pop->update(['change_log_source' => 'control', 'change_log_source_reported_at' => now()->subMinute()]);

        $this->sendHeartbeat($pop, [])->assertOk();

        $pop->refresh();
        $this->assertSame('control', $pop->change_log_source);
        $this->assertTrue($pop->change_log_source_reported_at->lt(now()->subSeconds(30)), 'an agent that omits the field does not refresh the report time');
    }

    /** @param array<string, mixed> $extra */
    private function sendHeartbeat(Edge $pop, array $extra): TestResponse
    {
        return $this->withHeaders($this->identity($pop))->postJson('/edge/v1/heartbeat', [
            'agent_version' => '2.9.0', 'listener_ready' => true, 'active_sequence' => 0,
            'cells' => [['name' => 'cell-01', 'status' => 'ready', 'capacity' => ['ready' => true]]],
            ...$extra,
        ]);
    }

    public function test_a_heartbeat_without_the_applied_sequence_keeps_the_recorded_one(): void
    {
        $pop = $this->enrol('pop');
        $pop->cells()->create(['slot' => 1, 'edge_pool_id' => null, 'status' => 'unassigned']);
        $pop->update(['change_log_applied_sequence' => 12]);

        $this->withHeaders($this->identity($pop))->postJson('/edge/v1/heartbeat', [
            'agent_version' => '2.9.0', 'listener_ready' => true, 'active_sequence' => 0,
            'cells' => [['name' => 'cell-01', 'status' => 'ready', 'capacity' => ['ready' => true]]],
        ])->assertOk();

        $this->assertSame(12, (int) $pop->refresh()->change_log_applied_sequence);
    }

    private function publish(): void
    {
        $disk = Storage::disk('change_log');
        while (($segment = CutChangeLogSegment::execute()) !== null) {
            PublishChangeLogSegments::write($disk, $segment);
            $segment->update(['published_at' => now()]);
        }
    }

    private function enrol(string $kind): Edge
    {
        $edge = Edge::query()->create(['name' => $kind.'-'.bin2hex(random_bytes(3)), 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true, 'registered_at' => now(), 'kind' => $kind, 'cell_slot_count' => 8]);
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        $csr = openssl_csr_new(['commonName' => $edge->id], $key, ['digest_alg' => 'sha256']);
        openssl_csr_export($csr, $csrPem);
        $signed = EdgeCertificateAuthority::sign($csrPem, $edge->id);
        $edge->update(['identity_certificate' => $signed['certificate'], 'identity_certificate_serial' => $signed['serial'], 'identity_certificate_expires_at' => $signed['expires_at']]);

        return $edge->refresh();
    }

    /** @return array<string, string> */
    private function identity(Edge $edge): array
    {
        return ['X-Edge-Proxy-Secret' => config('edge.proxy_secret'), 'X-Edge-Certificate-Verify' => 'SUCCESS', 'X-Edge-Certificate-Serial' => $edge->identity_certificate_serial, 'X-Edge-Certificate-Pem' => rawurlencode($edge->identity_certificate)];
    }
}
