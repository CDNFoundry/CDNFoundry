<?php

namespace Tests\Feature;

use App\Actions\DispatchCachePurge;
use App\Models\CachePurge;
use App\Models\Domain;
use App\Models\Edge;
use App\Models\EdgeTask;
use App\Models\Operation;
use App\Models\User;
use App\Support\ArtifactSigner;
use App\Support\EdgeCertificateAuthority;
use App\Support\PlatformSettings;
use App\Support\PurgeLog;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

/** Purges delivered as one signed log that hosts read, beside the per-host tasks every other host still gets. */
class PurgeLogTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
    }

    public function test_the_log_is_off_by_default_and_every_host_gets_a_task(): void
    {
        $edge = $this->enrol();
        $purge = $this->purge();

        $this->assertFalse($purge->delivered_by_log);
        $this->assertDatabaseHas('edge_tasks', ['edge_id' => $edge->id, 'cache_purge_id' => $purge->id]);
        $this->withHeaders($this->identity($edge))->get('/edge/v1/purge-log')->assertStatus(304);
    }

    public function test_purges_already_written_stay_readable_after_the_setting_is_turned_off(): void
    {
        $this->turnOn();
        $headers = $this->identity($this->enrol());
        $this->follow($headers);
        $purge = $this->purge();

        app(PlatformSettings::class)->update('purge_log', ['enabled' => false, 'entries_per_response' => 1000]);

        $this->withHeaders($headers)->getJson('/edge/v1/purge-log?after=0')->assertOk()->assertJsonPath('data.last', $purge->sequence);
    }

    public function test_the_routes_refuse_an_unauthenticated_caller(): void
    {
        $this->getJson('/edge/v1/purge-log')->assertUnauthorized();
        $this->postJson('/edge/v1/purge-log/applied', ['sequence' => 1])->assertUnauthorized();
    }

    public function test_a_host_that_follows_the_log_gets_no_task_and_a_host_that_does_not_still_does(): void
    {
        $this->turnOn();
        $follower = $this->enrol();
        $other = $this->enrol();
        $this->follow($this->identity($follower));

        $purge = $this->purge();

        $this->assertTrue($purge->delivered_by_log);
        $this->assertDatabaseMissing('edge_tasks', ['edge_id' => $follower->id, 'cache_purge_id' => $purge->id]);
        $this->assertDatabaseHas('edge_tasks', ['edge_id' => $other->id, 'cache_purge_id' => $purge->id]);
        $this->assertSame('running', $purge->refresh()->status);
    }

    public function test_the_response_is_signed_ordered_and_covers_exactly_what_it_carries(): void
    {
        $this->turnOn();
        $edge = $this->enrol();
        $headers = $this->identity($edge);
        $this->follow($headers);
        $first = $this->purge(['https://example.test/a.css']);
        $second = $this->purge(['https://example.test/b.css', 'https://example.test/c.css']);

        $response = $this->withHeaders($headers)->getJson('/edge/v1/purge-log?after=0')->assertOk();
        $data = $response->json('data');
        $entries = json_decode($data['entries_json'], true);

        $this->assertSame([$first->sequence, $second->sequence], array_column($entries, 'sequence'));
        $this->assertSame('example.test', $entries[0]['domain']);
        $this->assertSame($second->cache_keys, $entries[1]['cache_keys']);
        $this->assertSame(hash('sha256', $data['entries_json']), $data['digest']);
        $message = PurgeLog::message(0, $first->sequence, $second->sequence, 2, 0, $data['digest']);
        $this->assertTrue(sodium_crypto_sign_verify_detached(sodium_hex2bin($data['signature']), $message, sodium_hex2bin(ArtifactSigner::publicKey())));

        $rest = $this->withHeaders($headers)->getJson('/edge/v1/purge-log?after='.$first->sequence)->assertOk();
        $this->assertSame([$second->sequence], array_column(json_decode($rest->json('data.entries_json'), true), 'sequence'));
        $this->withHeaders($headers)->get('/edge/v1/purge-log?after='.$second->sequence)->assertStatus(304);
    }

    public function test_a_response_holds_at_most_the_configured_number_of_purges(): void
    {
        $this->turnOn(['entries_per_response' => 100]);
        $edge = $this->enrol();
        $headers = $this->identity($edge);
        $this->follow($headers);
        foreach (range(1, 3) as $number) {
            $this->purge(["https://example.test/{$number}.css"]);
        }

        $this->withHeaders($headers)->getJson('/edge/v1/purge-log?after=0&limit=2')->assertOk()->assertJsonPath('data.count', 2);
    }

    public function test_the_wait_is_bounded_by_configuration(): void
    {
        $this->turnOn();
        config(['change_log.purge_log.wait_maximum_seconds' => 1, 'change_log.purge_log.poll_interval_milliseconds' => 100]);
        $headers = $this->identity($this->enrol());

        $started = microtime(true);
        $this->withHeaders($headers)->get('/edge/v1/purge-log?after=0&wait=3600')->assertStatus(304);

        $this->assertGreaterThanOrEqual(0.9, microtime(true) - $started);
        $this->assertLessThan(5, microtime(true) - $started);
    }

    public function test_a_purge_is_done_when_every_following_host_has_applied_it(): void
    {
        $this->turnOn();
        $one = $this->enrol();
        $two = $this->enrol();
        foreach ([$one, $two] as $edge) {
            $this->follow($this->identity($edge));
        }
        $purge = $this->purge();
        $this->assertSame('running', $purge->status);

        $this->withHeaders($this->identity($one))->postJson('/edge/v1/purge-log/applied', ['sequence' => $purge->sequence])->assertOk();
        $this->assertSame('running', $purge->refresh()->status, 'one host that has not applied it keeps the purge running');

        $this->withHeaders($this->identity($two))->postJson('/edge/v1/purge-log/applied', ['sequence' => $purge->sequence])->assertOk()->assertJsonPath('data.settled', 1);
        $this->assertSame('succeeded', $purge->refresh()->status);
        $this->assertSame('succeeded', Operation::query()->findOrFail($purge->operation_id)->status);
    }

    public function test_a_host_cannot_claim_a_sequence_beyond_the_log(): void
    {
        $this->turnOn();
        $edge = $this->enrol();
        $this->follow($this->identity($edge));
        $purge = $this->purge();

        $this->withHeaders($this->identity($edge))->postJson('/edge/v1/purge-log/applied', ['sequence' => $purge->sequence + 1000])->assertOk()
            ->assertJsonPath('data.applied_sequence', $purge->sequence);
    }

    public function test_a_mixed_purge_waits_for_its_tasks_as_well(): void
    {
        $this->turnOn();
        $follower = $this->enrol();
        $other = $this->enrol();
        $this->follow($this->identity($follower));
        $purge = $this->purge();

        $this->withHeaders($this->identity($follower))->postJson('/edge/v1/purge-log/applied', ['sequence' => $purge->sequence])->assertOk();
        $this->assertSame('running', $purge->refresh()->status, 'the host without the log has not applied its task');

        EdgeTask::query()->where('edge_id', $other->id)->where('cache_purge_id', $purge->id)->update(['status' => 'succeeded']);
        PurgeLog::refreshStatus($purge->refresh());
        $this->assertSame('succeeded', $purge->refresh()->status);
    }

    public function test_a_host_that_stopped_asking_is_served_by_tasks_again(): void
    {
        $this->turnOn();
        $edge = $this->enrol();
        $this->follow($this->identity($edge));
        $edge->forceFill(['purge_log_polled_at' => now()->subHour()])->save();

        $purge = $this->purge();

        $this->assertFalse($purge->delivered_by_log);
        $this->assertDatabaseHas('edge_tasks', ['edge_id' => $edge->id, 'cache_purge_id' => $purge->id]);
    }

    public function test_a_full_purge_is_one_entry_that_carries_the_new_epoch(): void
    {
        $this->turnOn();
        $edge = $this->enrol();
        $headers = $this->identity($edge);
        $this->follow($headers);
        $purge = $this->purge(null);

        $entry = json_decode($this->withHeaders($headers)->getJson('/edge/v1/purge-log?after=0')->json('data.entries_json'), true)[0];
        $this->assertSame('all', $entry['type']);
        $this->assertSame([], $entry['cache_keys']);
        $this->assertSame((int) $purge->cache_epoch, $entry['cache_epoch']);
        $this->assertGreaterThan(1, $entry['cache_epoch']);
    }

    public function test_a_reader_behind_the_pruned_rows_is_told_the_floor_it_must_drop(): void
    {
        $this->turnOn();
        $edge = $this->enrol();
        $headers = $this->identity($edge);
        $this->follow($headers);
        $old = $this->purge(['https://example.test/old.css']);
        $this->withHeaders($headers)->postJson('/edge/v1/purge-log/applied', ['sequence' => $old->sequence])->assertOk();
        $old->refresh()->forceFill(['updated_at' => now()->subYear()])->saveQuietly();
        $this->artisan('cdnf:history:prune')->assertSuccessful();
        $this->assertDatabaseMissing('cache_purges', ['id' => $old->id]);

        $data = $this->withHeaders($headers)->getJson('/edge/v1/purge-log?after=0')->assertOk()->json('data');
        $this->assertSame([0, $old->sequence, 0, $old->sequence], [$data['first'], $data['last'], $data['count'], $data['floor']]);
        $message = PurgeLog::message(0, 0, $old->sequence, 0, $old->sequence, $data['digest']);
        $this->assertTrue(sodium_crypto_sign_verify_detached(sodium_hex2bin($data['signature']), $message, sodium_hex2bin(ArtifactSigner::publicKey())));
        $this->withHeaders($headers)->get('/edge/v1/purge-log?after='.$old->sequence)->assertStatus(304);
    }

    public function test_a_hub_reads_the_log_but_reports_nothing(): void
    {
        $this->turnOn();
        $follower = $this->enrol();
        $this->follow($this->identity($follower));
        $purge = $this->purge();
        $hub = $this->enrol(Edge::KIND_HUB);

        $this->withHeaders($this->identity($hub))->getJson('/edge/v1/purge-log?after=0')->assertOk()->assertJsonPath('data.last', $purge->sequence);
        $this->withHeaders($this->identity($hub))->postJson('/edge/v1/purge-log/applied', ['sequence' => 1])->assertForbidden();
        $this->assertNull(Edge::withHubs()->findOrFail($hub->id)->purge_log_applied_sequence);
    }

    public function test_a_heartbeat_enrols_a_host_and_one_without_the_report_hands_it_back_to_tasks(): void
    {
        $this->turnOn();
        $edge = $this->enrol();
        $headers = $this->identity($edge);
        $heartbeat = $this->heartbeat();
        $this->withHeaders($headers)->postJson('/edge/v1/heartbeat', [...$heartbeat, 'purge_log_applied_sequence' => 0])->assertOk();

        $purge = $this->purge();
        $this->assertTrue($purge->delivered_by_log);
        $this->assertDatabaseMissing('edge_tasks', ['cache_purge_id' => $purge->id]);

        $this->withHeaders($headers)->postJson('/edge/v1/heartbeat', $heartbeat)->assertOk();

        $this->assertNull($edge->refresh()->purge_log_applied_sequence);
        $this->assertDatabaseHas('edge_tasks', ['edge_id' => $edge->id, 'cache_purge_id' => $purge->id, 'status' => 'pending']);
        $this->assertSame('running', $purge->refresh()->status);
    }

    public function test_a_purge_settles_from_a_heartbeat_when_its_only_follower_is_removed(): void
    {
        $this->turnOn();
        $gone = $this->enrol();
        $stays = $this->enrol();
        $this->follow($this->identity($gone));
        $purge = $this->purge();
        EdgeTask::query()->where('cache_purge_id', $purge->id)->update(['status' => 'succeeded']);
        $gone->update(['enabled' => false]);

        $this->withHeaders($this->identity($stays))->postJson('/edge/v1/heartbeat', $this->heartbeat())->assertOk();

        $this->assertSame('succeeded', $purge->refresh()->status);
        $this->assertSame('succeeded', Operation::query()->findOrFail($purge->operation_id)->status);
    }

    /** A host follows the log once it has reported a position, which a reader of the log alone has not. */
    private function follow(array $headers): void
    {
        $this->withHeaders($headers)->postJson('/edge/v1/purge-log/applied', ['sequence' => 0])->assertOk();
    }

    /** @return array<string, mixed> */
    private function heartbeat(): array
    {
        return ['agent_version' => 'test', 'listener_ready' => true, 'active_sequence' => 0, 'cells' => [
            ['name' => 'cell-01', 'status' => 'ready', 'capacity' => ['assigned_domain_count' => 0]],
        ]];
    }

    /** @param  array<string, mixed>  $values */
    private function turnOn(array $values = []): void
    {
        app(PlatformSettings::class)->update('purge_log', ['enabled' => true, 'entries_per_response' => 1000, ...$values]);
    }

    /** @param  list<string>|null  $urls */
    private function purge(?array $urls = ['https://example.test/app.css']): CachePurge
    {
        $domain = Domain::query()->where('name', 'example.test')->first()
            ?? Domain::query()->create(['name' => 'example.test', 'display_name' => 'Example', 'revision' => 1, 'nameservers_verified_at' => now()]);

        return DispatchCachePurge::execute($domain, $urls === null ? 'all' : 'urls', $urls ?? [], User::factory()->create(), null)->refresh();
    }

    private function enrol(string $kind = 'pop'): Edge
    {
        $edge = Edge::query()->create(['name' => 'pop-'.bin2hex(random_bytes(3)), 'country_code' => 'DE', 'continent_code' => 'EU', 'enabled' => true, 'registered_at' => now(), 'kind' => $kind, 'cell_slot_count' => 8]);
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        $csr = openssl_csr_new(['commonName' => $edge->id], $key, ['digest_alg' => 'sha256']);
        openssl_csr_export($csr, $csrPem);
        $signed = EdgeCertificateAuthority::sign($csrPem, $edge->id);
        $edge->update(['identity_certificate' => $signed['certificate'], 'identity_certificate_serial' => $signed['serial'], 'identity_certificate_expires_at' => $signed['expires_at']]);

        if ($kind === Edge::KIND_POP) {
            $edge->cells()->create(['name' => 'cell-01', 'status' => 'ready']);
        }

        return Edge::withHubs()->findOrFail($edge->id);
    }

    /** @return array<string, string> */
    private function identity(Edge $edge): array
    {
        return ['X-Edge-Proxy-Secret' => config('edge.proxy_secret'), 'X-Edge-Certificate-Verify' => 'SUCCESS', 'X-Edge-Certificate-Serial' => $edge->identity_certificate_serial, 'X-Edge-Certificate-Pem' => rawurlencode($edge->identity_certificate)];
    }
}
