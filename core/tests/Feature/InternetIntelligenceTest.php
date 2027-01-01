<?php

namespace Tests\Feature;

use App\Jobs\DeliverNotification;
use App\Jobs\LookupInternetResource;
use App\Jobs\MeasureNetwork;
use App\Jobs\ReadTargetRouting;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;
use App\Models\EdgeTask;
use App\Models\NetworkEvent;
use App\Models\NetworkIncident;
use App\Models\NetworkMeasurement;
use App\Models\NetworkTarget;
use App\Models\Operation;
use App\Models\SystemSetting;
use App\Models\User;
use App\Support\ArtifactSigner;
use App\Support\EdgeCertificateAuthority;
use App\Support\Internet\IncidentRules;
use App\Support\Internet\InternetIntelligence;
use App\Support\Internet\MeasurementData;
use App\Support\Internet\Measurements;
use App\Support\Internet\PublicSourceException;
use App\Support\Internet\RouteObserver;
use App\Support\Internet\RoutingSources;
use App\Support\OriginData;
use App\Support\OriginMonitoring;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Illuminate\Validation\ValidationException;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

class InternetIntelligenceTest extends TestCase
{
    use RefreshDatabase;

    private User $admin;

    /** @var array<string, mixed> what a public service answers, by a part of its address */
    private array $answers = [];

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->travelTo(now()->startOfMinute());
        $this->admin = User::factory()->create(['type' => 'admin']);
        $this->settings(['enabled' => true, 'public_sources' => true]);
        Http::fake(function (Request $request) {
            foreach ($this->answers as $part => $answer) {
                if (str_contains(urldecode($request->url()), $part)) {
                    return is_int($answer) ? Http::response('', $answer) : (is_array($answer) ? Http::response($answer) : $answer);
                }
            }

            return Http::response('', 503);
        });
    }

    protected function tearDown(): void
    {
        OriginData::releaseResolutions();
        parent::tearDown();
    }

    public function test_it_is_off_until_an_administrator_turns_it_on_and_only_administrators_reach_it(): void
    {
        $user = User::factory()->create(['type' => 'user']);
        $this->actingAs($user)->getJson('/api/admin/internet/targets')->assertForbidden();
        $this->actingAs($user)->postJson('/api/admin/internet/lookups', ['q' => '8.8.8.8'])->assertForbidden();

        $this->settings(['enabled' => false]);
        foreach (['targets', 'measurements', 'routes', 'events', 'incidents'] as $list) {
            $this->actingAs($this->admin)->getJson("/api/admin/internet/{$list}")->assertForbidden();
        }
        $this->target();
        $this->artisan('cdnf:internet:run')->assertSuccessful();
        Queue::assertNothingPushed();
    }

    #[DataProvider('refused')]
    public function test_a_private_reserved_or_internal_subject_is_never_measured_or_looked_up(string $value): void
    {
        $this->actingAs($this->admin)->postJson('/api/admin/internet/targets', ['value' => $value])->assertUnprocessable()->assertJsonValidationErrors('value');
        $this->actingAs($this->admin)->postJson('/api/admin/internet/lookups', ['q' => $value])->assertUnprocessable()->assertJsonValidationErrors('q');
        $this->actingAs($this->admin)->postJson('/api/admin/internet/diagnostics', ['q' => $value])->assertUnprocessable()->assertJsonValidationErrors('q');
        Queue::assertNothingPushed();
        $this->assertSame(0, Operation::query()->count());
    }

    public static function refused(): array
    {
        return array_map(fn (string $value): array => [$value], ['127.0.0.1', '10.0.0.5', '169.254.169.254', '::1', 'fd00::1', '::ffff:10.0.0.1', '64:ff9b::a00:1', '192.0.2.0/24', '8.0.0.0/5', 'router.local', 'metadata.internal', 'http://127.0.0.1/']);
    }

    public function test_a_private_address_is_measured_only_as_a_registered_target_inside_the_private_origin_list(): void
    {
        SystemSetting::query()->find('origin_safety')->update(['values' => [...SystemSetting::query()->find('origin_safety')->values, 'private_origin_allowlist' => ['10.20.0.0/16']]]);
        $this->app->forgetInstance(PlatformSettings::class);
        $this->actingAs($this->admin)->postJson('/api/admin/internet/targets', ['value' => '10.20.0.5'])->assertCreated();
        $this->actingAs($this->admin)->postJson('/api/admin/internet/targets', ['value' => '10.21.0.5'])->assertUnprocessable();
        $this->actingAs($this->admin)->postJson('/api/admin/internet/diagnostics', ['q' => '10.20.0.5'])->assertUnprocessable();

        // Its routing is never asked about outside.
        (new ReadTargetRouting(NetworkTarget::query()->sole()->id))->handle(app(RoutingSources::class));
        Http::assertNothingSent();
    }

    public function test_targets_are_validated_limited_and_audited(): void
    {
        $this->actingAs($this->admin);
        $created = $this->postJson('/api/admin/internet/targets', ['value' => 'https://WWW.Example.com/path', 'label' => 'Shop', 'checks' => ['http', 'ping'], 'interval_minutes' => 15])->assertCreated();
        $created->assertJsonPath('data.kind', 'host')->assertJsonPath('data.value', 'www.example.com')->assertJsonPath('data.checks', ['ping', 'http'])->assertJsonPath('data.port', 443);
        $this->postJson('/api/admin/internet/targets', ['value' => 'www.example.com'])->assertUnprocessable();
        $this->postJson('/api/admin/internet/targets', ['value' => 'www.example.com', 'interval_minutes' => 1])->assertJsonValidationErrors('interval_minutes');
        $this->postJson('/api/admin/internet/targets', ['value' => 'www.example.com', 'command' => 'id'])->assertJsonValidationErrors('command');
        $id = $created->json('data.id');
        $this->patchJson("/api/admin/internet/targets/{$id}", ['value' => 'other.example.com'])->assertJsonValidationErrors('value');
        $this->patchJson("/api/admin/internet/targets/{$id}", ['enabled' => false])->assertOk()->assertJsonPath('data.enabled', false);
        foreach (range(2, InternetIntelligence::MAX_TARGETS) as $number) {
            NetworkTarget::query()->create(['kind' => 'asn', 'value' => "AS{$number}", 'checks' => [], 'expected_origins' => []]);
        }
        $this->postJson('/api/admin/internet/targets', ['value' => 'AS64500'])->assertJsonValidationErrors('value');
        $this->deleteJson("/api/admin/internet/targets/{$id}")->assertNoContent();
        $this->assertDatabaseHas('audit_logs', ['action' => 'internet.target_created'])->assertDatabaseHas('audit_logs', ['action' => 'internet.target_deleted']);
    }

    public function test_an_administrator_asks_a_limited_number_of_times(): void
    {
        $this->settings(['requests_per_minute' => 2]);
        $this->actingAs($this->admin);
        $this->postJson('/api/admin/internet/lookups', ['q' => 'AS64500'])->assertAccepted();
        $this->postJson('/api/admin/internet/diagnostics', ['q' => '8.8.8.8'])->assertAccepted();
        $this->postJson('/api/admin/internet/lookups', ['q' => 'AS64500'])->assertTooManyRequests()->assertHeader('Retry-After');
        Queue::assertPushed(LookupInternetResource::class, 1);
        Queue::assertPushed(MeasureNetwork::class, 1);
    }

    public function test_only_edges_that_can_measure_get_a_signed_task_that_is_issued_once(): void
    {
        $edge = $this->edge('edge-a', 'europe');
        $this->edge('edge-old', 'asia', ['capacity' => []]);
        $this->edge('edge-gone', 'africa', ['last_heartbeat_at' => now()->subHour()]);
        $operation = $this->diagnose('8.8.8.8');
        $task = EdgeTask::query()->sole();
        $this->assertSame([$edge->id, 'network_measurement'], [$task->edge_id, $task->type]);
        $this->assertSame(['host' => '', 'address' => '8.8.8.8', 'port' => 443, 'scheme' => 'https', 'checks' => ['ping', 'tcp', 'trace', 'mtu', 'http']], $task->payload['measurement']);

        $headers = $this->identity($edge);
        $issued = $this->withHeaders($headers)->getJson('/edge/v1/tasks')->assertOk()->assertJsonCount(1, 'data')->json('data.0.probe_lease');
        $signed = json_decode((string) base64_decode($issued['encoded_payload']), true);
        $this->assertSame([$edge->id, $task->id, 'network_measurement'], [$signed['edge_id'], $signed['id'], $signed['type']]);
        $this->assertSame(ArtifactSigner::signDelivery("origin-probe:{$edge->id}:{$task->id}", $issued['checksum'], 0, $issued['expires_at']), $issued['delivery_signature']);
        $this->withHeaders($headers)->getJson('/edge/v1/tasks')->assertJsonCount(0, 'data');
        $this->assertSame('running', $operation->refresh()->status);

        $answer = ['status' => 'succeeded', 'result' => ['status' => 'completed', ...$this->answered(12.5)]];
        $this->withHeaders($headers)->postJson("/edge/v1/tasks/{$task->id}/result", $answer)->assertOk();
        $this->withHeaders($headers)->postJson("/edge/v1/tasks/{$task->id}/result", ['status' => 'failed', 'result' => ['status' => 'failed']])->assertJsonPath('data.replayed', true);
        $row = NetworkMeasurement::query()->sole();
        $this->assertSame(['completed', true, 12.5, 'edge-a', 'europe'], [$row->status, $row->reachable, $row->latency_ms, $row->edge_name, $row->region]);
        $this->assertSame('succeeded', $operation->refresh()->status);
        // The large result stays in one place.
        $this->assertArrayNotHasKey('ping', $task->refresh()->result);
        $this->actingAs($this->admin)->getJson("/api/admin/internet/measurements?operation_id={$operation->id}")->assertOk()->assertJsonPath('data.0.method', 'edge probe')->assertJsonPath('data.0.result.ping.avg_ms', 12.5);
    }

    public function test_an_edge_without_ipv6_is_not_asked_about_an_ipv6_address(): void
    {
        $this->edge('edge-a', 'europe', ['origin_probe_ipv6' => false]);
        $operation = $this->diagnose('2001:4860:4860::8888');
        $this->assertSame(['failed', 'This is an IPv6 address, and no edge that measures has an IPv6 connection.'], [$operation->status, $operation->error]);
    }

    public function test_a_measurement_that_cannot_start_says_what_is_missing(): void
    {
        $this->assertStringStartsWith('No edge is connected', (string) $this->diagnose('8.8.8.8')->error);

        $this->edge('edge-a', 'europe', ['origin_probe_worker_ready' => false, 'capacity' => ['network_measurements' => false]]);
        $error = (string) $this->diagnose('8.8.8.8')->error;
        $this->assertStringContainsString('origin health-check worker', $error);
        $this->assertStringContainsString('configure-origin-probe --mode enabled', $error);
        $this->actingAs($this->admin)->get('/admin/internet-lookup')->assertOk()->assertSee('No edge can measure')->assertSee('configure-origin-probe --mode enabled');
    }

    public function test_edges_come_from_different_places_and_stay_the_same_for_a_target(): void
    {
        foreach (['a', 'b', 'c', 'd'] as $name) {
            $this->edge("eu-{$name}", 'europe');
        }
        $this->edge('as-a', 'asia');
        $this->edge('af-a', 'africa');
        $this->diagnose('8.8.8.8');
        $first = NetworkMeasurement::query()->pluck('edge_name')->sort()->values()->all();
        $this->assertSame(3, NetworkMeasurement::query()->distinct()->count('region'));
        NetworkMeasurement::query()->delete();
        $this->diagnose('8.8.8.8');
        $this->assertSame($first, NetworkMeasurement::query()->pluck('edge_name')->sort()->values()->all());
    }

    public function test_a_name_that_leads_to_an_internal_address_is_refused_after_resolution(): void
    {
        $this->edge('edge-a', 'europe');
        $this->resolves(['rebind.example.com' => ['8.8.8.8', '10.0.0.8']]);
        $this->assertSame('failed', $this->diagnose('rebind.example.com')->status);
        $this->assertSame(0, EdgeTask::query()->count());
    }

    public function test_an_edge_that_stays_silent_is_a_missing_measurement_and_not_an_unreachable_address(): void
    {
        $edge = $this->edge('edge-a', 'europe');
        $target = $this->target();
        (new MeasureNetwork($target->id))->handle();
        $operation = $this->diagnose('8.8.8.8');
        $this->travel(5)->minutes();
        $this->artisan('cdnf:internet:run')->assertSuccessful();
        $this->assertSame([['failed', null], ['failed', null]], NetworkMeasurement::query()->get()->map(fn (NetworkMeasurement $row): array => [$row->status, $row->reachable])->all());
        $this->assertSame('failed', $operation->refresh()->status);
        $this->withHeaders($this->identity($edge))->getJson('/edge/v1/tasks')->assertJsonCount(0, 'data');
        $this->assertSame(0, NetworkIncident::query()->count());
    }

    public function test_hostile_results_are_reduced_to_the_known_fields(): void
    {
        $clean = MeasurementData::clean([
            'ping' => ['state' => 'answered', 'sent' => 10, 'received' => 9, 'avg_ms' => 'nan', 'extra' => str_repeat('x', 9999)],
            'trace' => ['state' => 'reached', 'hops' => [['ttl' => 1, 'address' => '<script>'], ['ttl' => 999], 'x', ['ttl' => 2, 'address' => '8.8.8.8', 'ms' => -5]]],
            'http' => ['state' => 'answered', 'status_code' => 999, 'tls' => ['state' => 'verified', 'issuer' => "A\u{0}B".str_repeat('i', 500), 'expires_at' => 'never']],
            'dns' => ['state' => 'pwned', 'addresses' => ['8.8.8.8', 'x']], 'shell' => ['state' => 'answered'],
        ]);
        $this->assertSame(['dns', 'ping', 'trace', 'http'], array_keys($clean));
        $this->assertSame(['state' => 'answered', 'sent' => 10, 'received' => 9], $clean['ping']);
        $this->assertSame([['ttl' => 1], ['ttl' => 2, 'address' => '8.8.8.8', 'ms' => 0.0]], $clean['trace']['hops']);
        $this->assertSame('not_run', $clean['dns']['state']);
        $this->assertArrayNotHasKey('status_code', $clean['http']);
        $this->assertSame(200, mb_strlen($clean['http']['tls']['issuer']));
        $this->assertArrayNotHasKey('expires_at', $clean['http']['tls']);
    }

    public function test_what_says_nothing_about_the_address_leaves_its_reachability_open(): void
    {
        $reachable = fn (array $result): ?bool => MeasurementData::summary($result)['reachable'];
        $this->assertTrue($reachable(['ping' => ['state' => 'no_answer'], 'tcp' => ['state' => 'refused']]));
        $this->assertFalse($reachable(['ping' => ['state' => 'no_answer'], 'tcp' => ['state' => 'no_answer']]));
        $this->assertNull($reachable(['ping' => ['state' => 'no_answer']]));
        $this->assertNull($reachable(['ping' => ['state' => 'no_route'], 'tcp' => ['state' => 'no_route'], 'http' => ['state' => 'connect_failed']]));
        $this->assertNull($reachable(['ping' => ['state' => 'not_allowed']]));
    }

    public function test_the_registry_of_each_region_is_found_and_no_person_is_read(): void
    {
        $this->bootstrap();
        foreach (['8.8.8.8' => 'rdap.arin.net', '1.1.1.1' => 'rdap.apnic.net', '193.0.6.139' => 'rdap.db.ripe.net', '41.1.1.1' => 'rdap.afrinic.net', '200.3.13.10' => 'rdap.lacnic.net'] as $address => $host) {
            $this->answers["{$host}/ip/{$address}"] = ['handle' => 'NET-1', 'name' => 'EXAMPLE-NET', 'startAddress' => $address, 'endAddress' => $address, 'country' => 'SG',
                'cidr0_cidrs' => [['v4prefix' => $address, 'length' => 24]], 'events' => [['eventAction' => 'registration', 'eventDate' => '2001-01-01T00:00:00Z']],
                'entities' => [['roles' => ['registrant'], 'vcardArray' => ['vcard', [['fn', [], 'text', 'Example Holder']]]], ['roles' => ['abuse'], 'vcardArray' => ['vcard', [['fn', [], 'text', 'A Person'], ['email', [], 'text', 'person@example.com']]]]]];
            $result = $this->lookup($address)->result;
            $this->assertSame(['found', 'Example Holder', 'SG'], [$result['registry']['state'], $result['registry']['holder'], $result['registry']['country']]);
            $this->assertStringNotContainsString('A Person', json_encode($result));
            $this->assertStringNotContainsString('person@', json_encode($result));
        }
        $this->answers = ['rdap.db.ripe.net/rdap/autnum/64500' => 404, ...$this->answers];
        $this->assertSame('not_found', $this->lookup('AS64500')->result['registry']['state']);
    }

    public function test_a_public_source_that_fails_is_named_and_the_others_still_answer(): void
    {
        $this->bootstrap();
        $this->answers += ['api.routeviews.org/guest/prefix/193.0.0.0/21' => [$this->routeViews('193.0.0.0/21', 64500)], 'rdap.db.ripe.net' => 503, 'stat.ripe.net' => Http::response(str_repeat('x', 4_100_000))];
        $operation = $this->lookup('193.0.0.0/21');
        $this->assertSame('succeeded', $operation->status);
        $this->assertSame(['state' => 'unavailable', 'reason' => 'refused'], $operation->result['registry']);
        $this->assertSame(['state' => 'unavailable', 'reason' => 'too_large'], $operation->result['routing']['ris']);
        $this->assertSame([64500], $operation->result['routing']['routeviews']['origins']);
    }

    public function test_the_platform_asks_public_sources_a_limited_number_of_times_a_day(): void
    {
        $this->settings(['public_questions_per_day' => 50]);
        $this->answers = ['routeviews' => [], 'stat.ripe.net' => 503, 'data.iana.org' => 503];
        foreach (range(1, 20) as $number) {
            $last = $this->lookup("AS{$number}");
        }
        Http::assertSentCount(50);
        $this->assertSame('limit_reached', $last->result['routing']['routeviews']['reason']);
    }

    public function test_the_two_collections_are_read_into_the_same_form(): void
    {
        $this->ris('193.0.0.0/21', [['64501 64510 64500', 60], ['64502 64511 64500', 40]], 'valid');
        $this->answers['api.routeviews.org/guest/prefix/193.0.0.0/21'] = [$this->routeViews('193.0.0.0/21', 64500)];
        $ris = app(RoutingSources::class)->read('ris', '193.0.0.0/21');
        $this->assertSame(['announced', [64500], 100, 316, 'valid'], [$ris['state'], $ris['origins'], $ris['seen'], $ris['observers'], $ris['rpki_state']]);
        $this->assertSame([['asn' => 64510, 'share' => 60.0], ['asn' => 64511, 'share' => 40.0]], $ris['upstreams']);
        $views = app(RoutingSources::class)->read('routeviews', '193.0.0.0/21');
        $this->assertSame(array_keys($ris), array_keys($views));
        $this->assertSame(['announced', [64500], null, 'valid'], [$views['state'], $views['origins'], $views['observers'], $views['rpki_state']]);

        // The collection answers with the wider network when the asked one is not announced.
        $this->answers = ['api.routeviews.org/guest/prefix/193.0.4.0/24' => [$this->routeViews('193.0.0.0/21', 64500)]];
        $views = app(RoutingSources::class)->read('routeviews', '193.0.4.0/24');
        $this->assertSame(['not_announced', '193.0.0.0/21', []], [$views['state'], $views['covering_prefix'], $views['origins']]);
        // An address is asked about as the smallest network and answered with the one that routes it.
        $this->answers = ['api.routeviews.org/guest/prefix/193.0.6.139/32' => [$this->routeViews('193.0.0.0/21', 64500)]];
        $views = app(RoutingSources::class)->read('routeviews', '193.0.6.139');
        $this->assertSame(['announced', '193.0.0.0/21', [64500]], [$views['state'], $views['resource'], $views['origins']]);
    }

    public function test_an_empty_routing_table_is_believed_only_while_it_is_current(): void
    {
        $this->ris('193.0.0.0/21', [], 'unknown');
        $this->assertSame('not_announced', app(RoutingSources::class)->read('ris', '193.0.0.0/21')['state']);
        $this->ris('193.0.0.0/21', [], 'unknown', now()->subHours(3)->format('Y-m-d\TH:i:s'));
        $this->expectException(PublicSourceException::class);
        app(RoutingSources::class)->read('ris', '193.0.0.0/21');
    }

    public function test_an_as_path_with_a_set_or_padding_gives_the_real_origin_and_upstream(): void
    {
        $paths = RoutingSources::paths(['64501 64510 64500 64500 64500', '64501 64510 64500 {64496,64497}', '', '64500']);
        $this->assertSame([64500], $paths['origins']);
        $this->assertSame([64510], array_column($paths['upstreams'], 'asn'));
    }

    public function test_changes_of_a_route_become_events_and_an_unchanged_route_stays_one_row(): void
    {
        $target = $this->target('prefix', '193.0.0.0/21');
        $see = fn (array $change = []) => RouteObserver::record($target, 'ris', [...$this->observation(), ...$change]);
        $see();
        $this->travel(1)->hours();
        $row = $see(['seen' => 300, 'upstreams' => [['asn' => 64510, 'share' => 91.0], ['asn' => 64599, 'share' => 4.0]]]);
        $this->assertSame([1, 0, 300], [$target->routes()->count(), NetworkEvent::query()->count(), $row->refresh()->seen]);

        $see(['origins' => [64666]]);
        $see(['origins' => [64666], 'networks' => ['193.0.0.0/24'], 'rpki_state' => 'invalid', 'upstreams' => [['asn' => 64777, 'share' => 100.0]]]);
        $see(['state' => 'not_announced', 'origins' => [], 'upstreams' => [], 'rpki_state' => null]);
        $see();
        $this->assertSame(['origin_changed', 'path_changed', 'network_added', 'rpki_changed', 'withdrawn', 'announced'], NetworkEvent::query()->orderBy('id')->pluck('kind')->all());
        $see(['origins' => [64666]]);
        $this->assertSame(1, NetworkEvent::query()->where('kind', 'flapping')->count());
        $this->actingAs($this->admin)->getJson("/api/admin/internet/events?target_id={$target->id}&kind=origin_changed")->assertJsonCount(2, 'data');
        $this->assertSame(6, count($this->getJson("/api/admin/internet/routes?target_id={$target->id}")->json('data')));
    }

    public function test_an_incident_needs_several_rounds_and_closes_only_on_evidence(): void
    {
        $this->actingAs($this->admin)->postJson('/api/admin/notification-channels', ['name' => 'ops', 'type' => 'telegram', 'bot_token' => '123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', 'chat_id' => '-1001234567890', 'events' => ['network.incident']])->assertCreated();
        $target = $this->target();
        $this->round($target, ['a' => false, 'b' => false, 'c' => false]);
        IncidentRules::evaluate($target);
        $this->assertSame(0, NetworkIncident::query()->count());
        $this->round($target, ['a' => false, 'b' => false, 'c' => false]);
        IncidentRules::evaluate($target);
        IncidentRules::evaluate($target);
        $incident = NetworkIncident::query()->sole();
        $this->assertSame(['unreachable', 'open', 'high', 6], [$incident->kind, $incident->status, $incident->confidence, count($incident->evidence['measurements'])]);
        $this->assertStringContainsString('195.0.0.1', $incident->inference);
        Queue::assertPushed(DeliverNotification::class, 1);

        // No data says nothing: the incident stays.
        $this->travel(3)->days();
        IncidentRules::evaluate($target);
        $this->assertSame('open', $incident->refresh()->status);
        $this->round($target, ['a' => true, 'b' => true, 'c' => true]);
        IncidentRules::evaluate($target);
        $this->assertSame('recovered', $incident->refresh()->status);
        $this->assertNotNull($incident->recovered_at);
        Queue::assertPushed(DeliverNotification::class, 2);
    }

    public function test_the_place_of_a_problem_is_told_from_who_sees_it(): void
    {
        $target = $this->target();
        foreach ([1, 2] as $round) {
            $this->round($target, ['a' => false, 'b' => true, 'c' => true]);
        }
        IncidentRules::evaluate($target);
        $this->assertSame([['partly_unreachable', 'medium']], $this->incidents());

        $target = $this->target('address', '9.9.9.9');
        foreach ([1, 2] as $round) {
            $this->round($target, ['a' => true, 'b' => true]);
            $this->round($target, ['a' => false, 'b' => false], 6);
        }
        IncidentRules::evaluate($target);
        $this->assertSame([['family', 'high']], $this->incidents($target));
        $this->assertStringContainsString('IPv6', NetworkIncident::query()->latest('id')->first()->title);

        // One edge alone is never certain.
        $target = $this->target('address', '8.8.4.4');
        foreach ([1, 2] as $round) {
            $this->round($target, ['a' => false]);
        }
        IncidentRules::evaluate($target);
        $this->assertSame([['unreachable', 'low']], $this->incidents($target));
    }

    public function test_dns_tls_and_latency_problems_are_told_apart(): void
    {
        $target = $this->target('host', 'www.example.com');
        foreach (range(1, 12) as $round) {
            $this->round($target, ['a' => $this->answered(20), 'b' => $this->answered(22)]);
        }
        foreach ([1, 2] as $round) {
            $this->round($target, array_fill_keys(['a', 'b'], ['dns' => ['state' => 'failed', 'code' => 'SERVFAIL'], 'http' => ['state' => 'tls_failed', 'tls' => ['state' => 'expired']], ...$this->answered(95)]));
        }
        IncidentRules::evaluate($target);
        $this->assertEqualsCanonicalizing([['dns', 'high'], ['tls', 'high'], ['latency', 'high']], $this->incidents($target));
        $this->assertContains('Its last known address still answers.', NetworkIncident::query()->where('kind', 'dns')->sole()->facts);
    }

    public function test_an_unexpected_origin_is_certain_only_when_both_collections_see_it(): void
    {
        $target = $this->target('prefix', '193.0.0.0/21', ['expected_origins' => [64500]]);
        RouteObserver::record($target, 'routeviews', $this->observation());
        RouteObserver::record($target, 'ris', [...$this->observation(), 'origins' => [64666], 'rpki_state' => 'invalid']);
        IncidentRules::evaluate($target);
        $this->assertEqualsCanonicalizing([['origin', 'low'], ['rpki', 'low']], $this->incidents($target));
        RouteObserver::record($target, 'routeviews', [...$this->observation(), 'origins' => [64666], 'rpki_state' => 'invalid']);
        IncidentRules::evaluate($target);
        $this->assertEqualsCanonicalizing([['origin', 'high'], ['rpki', 'high']], $this->incidents($target));

        // Old sight is no sight.
        $this->travel(2)->days();
        IncidentRules::evaluate($target);
        $this->assertSame(2, NetworkIncident::query()->where('status', 'open')->count());
        RouteObserver::record($target, 'ris', $this->observation());
        RouteObserver::record($target, 'routeviews', $this->observation());
        IncidentRules::evaluate($target);
        $this->assertSame(0, NetworkIncident::query()->where('status', 'open')->count());
    }

    public function test_a_failed_source_changes_nothing_that_is_known_and_its_state_is_shown(): void
    {
        $target = $this->target('prefix', '193.0.0.0/21');
        $this->ris('193.0.0.0/21', [['64501 64510 64500', 50]], 'valid');
        (new ReadTargetRouting($target->id))->handle(app(RoutingSources::class));
        $this->assertSame(1, $target->routes()->count());
        $this->assertSame([null, 'refused'], [$target->refresh()->sources['ris']['error'], $target->sources['routeviews']['error']]);
        $this->answers = [];
        (new ReadTargetRouting($target->id))->handle(app(RoutingSources::class));
        $this->assertSame([1, 0], [$target->routes()->count(), NetworkEvent::query()->count()]);
        $this->assertSame('refused', $target->refresh()->sources['ris']['error']);
        $this->assertNotNull($target->sources['ris']['ok_at']);
    }

    public function test_due_work_is_queued_once_and_routing_slows_down_with_the_number_of_targets(): void
    {
        $this->target();
        $this->target('asn', 'AS64500');
        $this->artisan('cdnf:internet:run')->assertSuccessful();
        $this->artisan('cdnf:internet:run')->assertSuccessful();
        Queue::assertPushed(MeasureNetwork::class, 1);
        Queue::assertPushed(ReadTargetRouting::class, 2);
        $this->assertSame(60, InternetIntelligence::routingInterval());
        foreach (range(1, 48) as $number) {
            $this->target('asn', "AS{$number}");
        }
        $this->assertGreaterThan(600, InternetIntelligence::routingInterval());
    }

    public function test_old_history_is_deleted_and_the_present_state_stays(): void
    {
        $target = $this->target('prefix', '193.0.0.0/21');
        RouteObserver::record($target, 'ris', $this->observation());
        RouteObserver::record($target, 'ris', [...$this->observation(), 'origins' => [64666]]);
        $this->round($target, ['a' => true]);
        $this->travel(40)->days();
        $this->artisan('cdnf:history:prune')->assertSuccessful();
        $this->assertSame([0, 0, 1], [NetworkMeasurement::query()->count(), NetworkEvent::query()->count(), $target->routes()->count()]);
    }

    public function test_the_heartbeat_of_an_edge_says_whether_it_measures(): void
    {
        $edge = $this->edge('edge-a', 'europe', ['capacity' => []]);
        $edge->cells()->create(['slot' => 1, 'status' => 'ready']);
        $heartbeat = ['agent_version' => '2.12.0', 'listener_ready' => false, 'active_sequence' => 0, 'cells' => [['name' => 'cell-01', 'status' => 'stopped', 'capacity' => ['active_connections' => 0]]]];
        $this->withHeaders($this->identity($edge))->postJson('/edge/v1/heartbeat', [...$heartbeat, 'network_measurements' => true])->assertSuccessful();
        $this->assertTrue($edge->refresh()->capacity['network_measurements']);
        $this->withHeaders($this->identity($edge))->postJson('/edge/v1/heartbeat', $heartbeat)->assertSuccessful();
        $this->assertFalse($edge->refresh()->capacity['network_measurements']);
    }

    public function test_fleet_keeps_the_worker_that_measures_while_origin_monitoring_is_off(): void
    {
        $this->turnOff('origin_monitoring.enabled');
        $this->turnOff('origin_monitoring.manual_tests_when_off');
        $this->assertFalse(OriginMonitoring::manualAllowed());
        $this->assertTrue(OriginMonitoring::workerNeeded());

        $this->settings(['enabled' => false]);
        $this->assertFalse(OriginMonitoring::workerNeeded());
    }

    private function settings(array $values): void
    {
        $row = SystemSetting::query()->findOrFail('internet');
        $row->update(['values' => [...$row->values, ...$values]]);
        $this->app->forgetInstance(PlatformSettings::class);
    }

    private function edge(string $name, string $region, array $values = []): Edge
    {
        return Edge::query()->create(['name' => $name, 'region' => $region, 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now(), 'last_heartbeat_at' => now(), 'origin_probe_worker_ready' => true,
            'origin_probe_ipv4' => true, 'origin_probe_ipv6' => true, 'origin_probe_reported_at' => now(), 'capacity' => ['network_measurements' => true], ...$values]);
    }

    private function target(string $kind = 'address', string $value = '8.8.8.8', array $values = []): NetworkTarget
    {
        return NetworkTarget::query()->create(['kind' => $kind, 'value' => $value, 'checks' => ['ping', 'tcp', 'trace', 'http'], 'expected_origins' => [], ...$values])->refresh();
    }

    public function test_a_domain_on_this_cdn_can_be_measured_on_the_ports_visitors_use(): void
    {
        $edge = $this->edge('edge-a', 'europe');
        $pool = EdgePool::query()->where('kind', 'shared')->firstOrFail();
        EdgePoolEndpoint::query()->create(['edge_pool_id' => $pool->id, 'edge_id' => $edge->id, 'ipv4' => '8.8.4.4']);

        $this->assertSame(['8.8.4.4'], OriginData::resolveForMeasurement('8.8.4.4'));
        $this->assertSame(1, Measurements::dispatch('address', '8.8.4.4', ['tcp'], 443, 'https', null, null));
        foreach ([fn () => OriginData::resolveAndValidate('8.8.4.4'), fn () => Measurements::dispatch('address', '8.8.4.4', ['tcp'], 22, 'https', null, null), fn () => OriginData::resolveForMeasurement('10.0.0.1')] as $refused) {
            try {
                $refused();
                $this->fail('An origin, another port and an internal address stay refused.');
            } catch (ValidationException) {
                $this->assertSame(1, EdgeTask::query()->count());
            }
        }
    }

    private function diagnose(string $value): Operation
    {
        $id = $this->actingAs($this->admin)->postJson('/api/admin/internet/diagnostics', ['q' => $value])->assertAccepted()->json('data.operation_id');
        (new MeasureNetwork(null, $id))->handle();

        return Operation::query()->findOrFail($id);
    }

    private function lookup(string $value): Operation
    {
        $operation = Operation::query()->create(['type' => 'internet.lookup', 'status' => 'pending', 'input' => ['kind' => str_starts_with($value, 'AS') ? 'asn' : (str_contains($value, '/') ? 'prefix' : 'address'), 'value' => $value]]);
        (new LookupInternetResource($operation->id))->handle();

        return $operation->refresh();
    }

    /** @param array<string, list<string>> $names */
    private function resolves(array $names): void
    {
        // The same check a real answer passes, on addresses given here instead of by a resolver.
        $blocked = new \ReflectionMethod(OriginData::class, 'blockedAddress');
        $resolved = array_map(fn (array $addresses): mixed => collect($addresses)->contains(fn (string $address): bool => $blocked->invoke(null, $address))
            ? ValidationException::withMessages(['host' => 'blocked']) : $addresses, $names);
        (new \ReflectionProperty(OriginData::class, 'resolutions'))->setValue(null, $resolved);
    }

    private function answered(float $ms): array
    {
        return ['ping' => ['state' => 'answered', 'sent' => 10, 'received' => 10, 'min_ms' => $ms, 'avg_ms' => $ms, 'max_ms' => $ms], 'tcp' => ['state' => 'answered', 'sent' => 5, 'received' => 5, 'avg_ms' => $ms, 'port' => 443]];
    }

    /** @param array<string, bool|array<string, mixed>> $edges */
    private function round(NetworkTarget $target, array $edges, int $family = 4): void
    {
        $this->travel(15)->minutes();
        foreach ($edges as $edge => $outcome) {
            $result = is_array($outcome) ? $outcome : ($outcome ? $this->answered(20) : ['ping' => ['state' => 'no_answer'], 'tcp' => ['state' => 'no_answer'], 'trace' => ['state' => 'partial', 'hops' => [['ttl' => 1, 'address' => '10.0.0.1', 'ms' => 1], ['ttl' => 2, 'address' => '195.0.0.1', 'ms' => 5], ['ttl' => 3]]]]);
            NetworkMeasurement::query()->create(['network_target_id' => $target->id, 'edge_id' => sprintf('00000000-0000-4000-8000-%012d', ord($edge)), 'edge_name' => "edge-{$edge}", 'region' => $edge, 'host' => $target->kind === 'host' ? $target->value : null,
                'address' => $family === 4 ? '8.8.8.8' : '2001:4860:4860::8888', 'family' => $family, 'status' => 'pending'])->finish(true, $result, null);
        }
    }

    /** @return list<array{0: string, 1: string}> */
    private function incidents(?NetworkTarget $target = null): array
    {
        return NetworkIncident::query()->where('status', 'open')->when($target, fn ($rows) => $rows->where('network_target_id', $target->id))->get()->map(fn (NetworkIncident $row): array => [$row->kind, $row->confidence])->all();
    }

    private function observation(): array
    {
        return ['resource' => '193.0.0.0/21', 'state' => 'announced', 'covering_prefix' => null, 'origins' => [64500], 'upstreams' => [['asn' => 64510, 'share' => 95.0]], 'networks' => [], 'paths' => ['64510 64500'],
            'seen' => 310, 'observers' => 316, 'rpki_state' => 'valid', 'roas' => [['origin' => 64500, 'prefix' => '193.0.0.0/21', 'max_length' => 21]], 'observed_at' => now()->toIso8601String()];
    }

    /** @param list<array{0: string, 1: int}> $paths */
    private function ris(string $network, array $paths, string $rpki, ?string $latest = null): void
    {
        $peers = collect($paths)->flatMap(fn (array $path): array => array_fill(0, $path[1], ['prefix' => $network, 'as_path' => $path[0], 'asn_origin' => '64500']))->all();
        $this->answers = [
            'stat.ripe.net/data/routing-status' => ['status' => 'ok', 'data' => ['resource' => $network, 'visibility' => ['v4' => ['ris_peers_seeing' => 316, 'total_ris_peers' => 316], 'v6' => ['ris_peers_seeing' => 0, 'total_ris_peers' => 0]], 'less_specifics' => [], 'more_specifics' => []]],
            'stat.ripe.net/data/looking-glass' => ['status' => 'ok', 'data' => ['rrcs' => $peers === [] ? [] : [['rrc' => 'RRC00', 'peers' => $peers]], 'latest_time' => $latest ?? now('UTC')->format('Y-m-d\TH:i:s')]],
            'stat.ripe.net/data/rpki-validation' => ['status' => 'ok', 'data' => ['status' => $rpki, 'validating_roas' => [['origin' => '64500', 'prefix' => $network, 'max_length' => 21]]]],
        ];
    }

    private function routeViews(string $network, int $origin): array
    {
        return ['prefix' => $network, 'origin_asn' => $origin, 'rpki_state' => 'valid', 'rpki_roas' => [['prefix' => $network, 'asn' => $origin, 'max_length' => 21]],
            'reporting_peers' => [['peer_asn' => 64501, 'as_path' => "64501 {$origin}"], ['peer_asn' => 64502, 'as_path' => "64502 64510 {$origin}"]]];
    }

    private function bootstrap(): void
    {
        $list = fn (array $ranges): array => ['services' => array_map(fn (string $host, array $networks): array => [$networks, ["http://{$host}/", "https://{$host}/"]], array_keys($ranges), $ranges)];
        $this->answers = ['data.iana.org/rdap/ipv4.json' => $list(['rdap.arin.net' => ['8.0.0.0/8'], 'rdap.apnic.net' => ['1.0.0.0/8'], 'rdap.db.ripe.net' => ['193.0.0.0/8'], 'rdap.afrinic.net' => ['41.0.0.0/8'], 'rdap.lacnic.net' => ['200.0.0.0/8']]),
            'data.iana.org/rdap/asn.json' => $list(['rdap.db.ripe.net/rdap' => ['64496-64511']])];
    }

    /** @return array<string, string> */
    private function identity(Edge $edge): array
    {
        if ($edge->identity_certificate === null) {
            $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
            openssl_csr_export(openssl_csr_new(['commonName' => $edge->id], $key), $request);
            $signed = EdgeCertificateAuthority::sign($request, $edge->id);
            $edge->update(['identity_certificate_serial' => $signed['serial'], 'identity_certificate' => $signed['certificate'], 'identity_certificate_expires_at' => now()->addDay()]);
        }

        return ['X-Edge-Proxy-Secret' => config('edge.proxy_secret'), 'X-Edge-Certificate-Verify' => 'SUCCESS', 'X-Edge-Certificate-Serial' => $edge->identity_certificate_serial, 'X-Edge-Certificate-Pem' => rawurlencode($edge->identity_certificate)];
    }
}
