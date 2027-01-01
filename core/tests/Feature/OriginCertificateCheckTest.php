<?php

namespace Tests\Feature;

use App\Filament\Domain\Resources\Domains\Pages\ViewDomain;
use App\Filament\Domain\Resources\Domains\RelationManagers\DnsRecordsRelationManager;
use App\Filament\Domain\Resources\Domains\RelationManagers\OriginPoolsRelationManager;
use App\Http\Controllers\EdgeAgentController;
use App\Jobs\DispatchOriginTest;
use App\Models\DnsRecord;
use App\Models\Domain;
use App\Models\DomainEdgeCell;
use App\Models\Edge;
use App\Models\EdgePool;
use App\Models\EdgeTask;
use App\Models\Operation;
use App\Models\User;
use App\Support\OriginCertificateCheck;
use App\Support\OriginHealth;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Queue;
use Livewire\Features\SupportTesting\Testable;
use Livewire\Livewire;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

class OriginCertificateCheckTest extends TestCase
{
    use RefreshDatabase;

    private User $owner;

    private Domain $domain;

    private Edge $edge;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->owner = User::factory()->create();
        $this->domain = Domain::query()->create(['name' => 'certcheck.example', 'display_name' => 'Certificate check', 'lifecycle_state' => 'active', 'nameservers_verified_at' => now(), 'revision' => 1]);
        $this->domain->users()->attach($this->owner);
        $this->edge = Edge::query()->create(['name' => 'certificate-edge', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now(), 'last_heartbeat_at' => now(),
            'origin_probe_worker_ready' => true, 'origin_probe_ipv4' => true, 'origin_probe_ipv6' => true, 'origin_probe_reported_at' => now()]);
        DomainEdgeCell::query()->create(['domain_id' => $this->domain->id, 'edge_id' => $this->edge->id, 'desired_revision' => 1, 'state' => 'active']);
        Filament::setCurrentPanel(Filament::getPanel('app'));
        $this->actingAs($this->owner);
    }

    public function test_a_new_https_origin_starts_verified_and_is_saved_only_after_an_edge_accepted_the_certificate(): void
    {
        $component = $this->form();
        $component->mountTableAction('create')->assertSchemaStateSet(fn (array $state): array => ['origin.verify_tls' => true]);
        $component = $this->submit($this->form());
        $this->assertSame(0, $this->domain->dnsRecords()->count());
        $component->assertMountedActionModalSee('Testing the certificate of your server from an edge')->assertHasNoFormErrors();

        // While the edge has not answered, the form keeps waiting and starts no second test.
        $component->call('continueCertificateCheck');
        $this->assertSame(1, Operation::query()->where('type', 'edge.origin_test')->count());
        $this->assertSame(0, $this->domain->dnsRecords()->count());

        $this->answer(['status' => 'healthy', 'tls_result' => 'verified', 'certificate' => 'valid', 'certificate_expires_at' => '2027-06-01T00:00:00Z', 'certificate_names' => ['www.certcheck.example']]);
        $component->call('continueCertificateCheck')->assertHasNoFormErrors()->assertSet('certificateChecks', []);
        $origin = $this->domain->dnsRecords()->sole()->origin;
        $this->assertTrue($origin['verify_tls']);
        $this->assertSame('www.certcheck.example', $origin['sni']);
    }

    #[DataProvider('problems')]
    public function test_a_bad_certificate_is_explained_and_turning_verification_off_saves(string $result, string $expected): void
    {
        $component = $this->submit($this->form());
        $this->answer(['status' => 'unhealthy', 'tls_result' => 'failed', 'failure_reason' => 'tls_handshake_failed', 'certificate' => $result,
            'certificate_expires_at' => '2026-05-01T00:00:00Z', 'certificate_names' => ['other.example']]);
        $component->call('continueCertificateCheck')->assertHasFormErrors(['origin.verify_tls'])->assertMountedActionModalSee($expected)->assertMountedActionModalSee('Or turn verification off');
        $this->assertSame(0, $this->domain->dnsRecords()->count());

        // The same form asks again, because the certificate may have been repaired meanwhile.
        $component->callMountedTableAction();
        $this->assertSame(2, Operation::query()->where('type', 'edge.origin_test')->count());
        $component->set('mountedActions.0.data.origin.verify_tls', false)->callMountedTableAction()->assertHasNoFormErrors();
        $this->assertFalse($this->domain->dnsRecords()->sole()->origin['verify_tls']);
    }

    public static function problems(): array
    {
        return [
            'expired' => ['expired', 'expired on 2026-05-01'],
            'wrong name' => ['wrong_name', 'is not for www.certcheck.example, it is for other.example'],
            'self-signed' => ['unknown_issuer', 'not from an authority the edges trust'],
            'not yet valid' => ['not_yet_valid', 'is not valid yet'],
        ];
    }

    public function test_an_origin_no_edge_can_test_is_saved_as_before(): void
    {
        $this->edge->update(['origin_probe_worker_ready' => false]);
        $this->submit($this->form())->assertHasNoFormErrors();
        $this->assertTrue($this->domain->dnsRecords()->sole()->origin['verify_tls']);
        $this->assertSame(0, Operation::query()->where('type', 'edge.origin_test')->count());
    }

    public function test_an_unreachable_origin_or_an_edge_that_never_answers_does_not_hold_the_form(): void
    {
        $component = $this->submit($this->form());
        $this->answer(['status' => 'unhealthy', 'failure_reason' => 'connect_timeout']);
        $component->call('continueCertificateCheck')->assertHasNoFormErrors();
        $this->assertSame(1, $this->domain->dnsRecords()->count());

        $component = $this->submit($this->form(), 'late');
        $this->travel(OriginCertificateCheck::WAIT_SECONDS + 1)->seconds();
        $component->call('continueCertificateCheck')->assertHasNoFormErrors();
        $this->assertSame(2, $this->domain->dnsRecords()->count());
    }

    public function test_an_edit_keeps_the_stored_choice_and_tests_only_what_changed(): void
    {
        $this->submit($this->form(), 'www', ['verify_tls' => false])->assertHasNoFormErrors();
        $record = $this->domain->dnsRecords()->sole();
        $this->form()->callTableAction('edit', $record, ['ttl' => 600])->assertHasNoFormErrors();
        $this->assertFalse($record->refresh()->origin['verify_tls']);
        $this->assertSame(0, Operation::query()->where('type', 'edge.origin_test')->count());

        $component = $this->form()->callTableAction('edit', $record, ['origin.verify_tls' => true]);
        $this->assertFalse($record->refresh()->origin['verify_tls']);
        $this->answer(['status' => 'healthy', 'certificate' => 'valid']);
        $component->call('continueCertificateCheck')->assertHasNoFormErrors();
        $this->assertTrue($record->refresh()->origin['verify_tls']);
        $this->form()->callTableAction('edit', $record, ['ttl' => 900])->assertHasNoFormErrors();
        $this->assertSame(900, $record->refresh()->ttl);
        $this->assertSame(1, Operation::query()->where('type', 'edge.origin_test')->count());
    }

    public function test_a_dns_only_record_that_becomes_proxied_starts_verified(): void
    {
        $record = $this->domain->dnsRecords()->create(['type' => 'A', 'mode' => 'dns_only', 'name' => 'www.certcheck.example', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'ttl' => 60]);
        $component = $this->form()->mountTableAction('edit', $record)->set('mountedActions.0.data.mode', 'proxied');
        $this->assertTrue($component->get('mountedActions.0.data.origin.verify_tls'));
    }

    public function test_a_candidate_runs_only_on_the_edges_of_the_domain_or_of_the_pools_it_would_be_placed_on(): void
    {
        $stranger = Edge::query()->create([...$this->edge->only(['country_code', 'continent_code', 'enabled', 'origin_probe_worker_ready', 'origin_probe_ipv4', 'origin_probe_ipv6']),
            'name' => 'another-edge', 'registered_at' => now(), 'last_heartbeat_at' => now(), 'origin_probe_reported_at' => now()]);
        $this->assertSame([$this->edge->id], OriginCertificateCheck::edges($this->domain)->modelKeys());

        DomainEdgeCell::query()->delete();
        $this->assertSame([], OriginCertificateCheck::edges($this->domain)->modelKeys());
        $shared = EdgePool::query()->where('kind', 'shared')->firstOrCreate([], ['name' => 'shared-check', 'kind' => 'shared', 'enabled' => true]);
        $stranger->cells()->create(['name' => 'cell-01', 'slot' => 1, 'edge_pool_id' => $shared->id, 'status' => 'assigned']);
        $this->assertSame([$stranger->id], OriginCertificateCheck::edges($this->domain)->modelKeys());
    }

    public function test_a_test_of_a_candidate_is_cancelled_when_the_person_loses_the_domain(): void
    {
        $this->submit($this->form());
        (new DispatchOriginTest(Operation::query()->where('type', 'edge.origin_test')->sole()->id))->handle();
        $this->domain->users()->detach($this->owner);
        $request = Request::create('/edge/v1/tasks', 'GET');
        $request->attributes->set('edge', $this->edge);
        $this->assertSame([], app(EdgeAgentController::class)->tasks($request)->getData(true)['data']);
        $this->assertSame('failed', EdgeTask::query()->sole()->status);
        $this->assertSame('failed', Operation::query()->where('type', 'edge.origin_test')->sole()->status);
    }

    public function test_another_persons_test_and_a_test_of_another_origin_say_nothing(): void
    {
        $origin = $this->origin(['verify_tls' => true]);
        $operation = OriginCertificateCheck::start($this->domain, $this->owner, $origin, 'www.certcheck.example');
        $this->assertSame('checking', OriginCertificateCheck::result($operation->id, $this->owner, $origin)['state']);
        $this->assertSame('unknown', OriginCertificateCheck::result($operation->id, User::factory()->create(), $origin)['state']);
        $this->assertSame('unknown', OriginCertificateCheck::result($operation->id, $this->owner, [...$origin, 'host' => '1.1.1.1'])['state']);
    }

    public function test_a_pool_tests_each_new_origin_and_names_the_bad_one(): void
    {
        $component = Livewire::test(OriginPoolsRelationManager::class, ['ownerRecord' => $this->domain, 'pageClass' => ViewDomain::class]);
        $component->mountTableAction('create');
        $row = [...$this->origin(['verify_tls' => true]), 'weight' => 1, 'enabled' => true];
        $component->set('mountedActions.0.data', ['name' => 'primary', 'steering' => 'weighted', 'health_check_enabled' => false, 'origins' => ['a' => $row, 'b' => [...$row, 'host' => '1.1.1.1', 'sni' => null]]])
            ->callMountedTableAction();
        $this->assertSame(0, $this->domain->originPools()->count());
        $operations = Operation::query()->where('type', 'edge.origin_test')->orderBy('created_at')->get();
        $this->assertSame(['1.1.1.1', '8.8.8.8'], $operations->pluck('input.candidate.host')->sort()->values()->all());
        $this->assertSame('www.certcheck.example', $operations->firstWhere('input.candidate.host', '1.1.1.1')->input['candidate']['sni']);
        $this->answer(['status' => 'healthy', 'certificate' => 'valid'], '8.8.8.8');
        $component->call('continueCertificateCheck');
        $this->assertSame(0, $this->domain->originPools()->count());
        $this->answer(['status' => 'unhealthy', 'certificate' => 'unknown_issuer'], '1.1.1.1');
        $component->call('continueCertificateCheck')->assertMountedActionModalSee('Origin 2: The certificate of your server is not from an authority the edges trust');
        $this->assertSame(0, $this->domain->originPools()->count());
    }

    public function test_the_api_keeps_its_default_and_says_what_was_left_out(): void
    {
        $url = "/api/domains/{$this->domain->id}";
        $omitted = array_diff_key($this->origin(), ['verify_tls' => 0]);
        $body = fn (string $name, array $origin): array => ['type' => 'A', 'name' => $name, 'ttl' => 60, 'mode' => 'proxied', 'origin' => $origin];
        $created = $this->postJson("{$url}/dns/records", $body('api', [...$omitted, 'backup' => [...$omitted, 'host' => '1.1.1.1'], 'failover' => ['failure_threshold' => 2, 'recovery_threshold' => 2, 'hold_down_seconds' => 10, 'failback_delay_seconds' => 10]]))->assertCreated()
            ->assertJsonPath('data.origin.verify_tls', false)->assertJsonPath('meta.notices.0.code', 'origin_certificate_not_verified')
            ->assertJsonPath('meta.notices.0.fields', ['origin.verify_tls', 'origin.backup.verify_tls']);
        $record = $created->json('data.id');
        foreach ([true, false] as $choice) {
            $this->postJson("{$url}/dns/records", $body('explicit-'.(int) $choice, $this->origin(['verify_tls' => $choice])))->assertCreated()->assertJsonMissingPath('meta');
        }
        $this->postJson("{$url}/dns/records", $body('plain', [...$omitted, 'scheme' => 'http', 'port' => 80, 'sni' => null]))->assertCreated()->assertJsonMissingPath('meta');
        $this->putJson("{$url}/dns/records/{$record}/origin", $omitted)->assertAccepted()->assertJsonPath('meta.notices.0.fields', ['origin.verify_tls']);
        $this->putJson("{$url}/dns/records/{$record}/origin", $this->origin(['verify_tls' => true]))->assertAccepted()->assertJsonMissingPath('meta');
        $this->putJson("{$url}/dns/records/{$record}/origin", $omitted)->assertAccepted()->assertJsonMissingPath('meta');
        $this->assertTrue($this->domain->dnsRecords()->findOrFail($record)->origin['verify_tls']);

        $pool = ['name' => 'primary', 'origins' => [['weight' => 1] + $omitted, ['weight' => 1] + $this->origin(['host' => '1.1.1.1', 'verify_tls' => true])]];
        $id = $this->postJson("{$url}/origin-pools", $pool)->assertSuccessful()->assertJsonPath('meta.notices.0.fields', ['origins.0.verify_tls'])->json('data.id');
        unset($pool['origins'][1]['verify_tls']);
        $this->putJson("{$url}/origin-pools/{$id}", $pool)->assertSuccessful();
        $this->assertSame([false, true], $this->domain->originPools()->sole()->origins->pluck('endpoint.verify_tls')->all());
    }

    public function test_the_test_of_a_saved_origin_shows_whether_verification_would_pass_and_the_filter_finds_it(): void
    {
        $this->submit($this->form(), 'www', ['verify_tls' => false])->assertHasNoFormErrors();
        $this->submit($this->form(), 'plain', ['scheme' => 'http', 'verify_tls' => false])->assertHasNoFormErrors();
        $record = $this->domain->dnsRecords()->where('name', 'www.certcheck.example')->sole();
        $this->assertSame([$record->id], DnsRecord::withUnverifiedOrigin($this->domain->dnsRecords()->getQuery())->pluck('id')->all());
        $this->form()->assertSee('Origin certificate not verified (1)')->filterTable('unverifiedOrigin')->assertCanSeeTableRecords([$record])->assertCountTableRecords(1);

        $record->requestOriginTest($this->owner);
        $this->answer(['status' => 'healthy', 'tls_result' => 'unverified', 'certificate' => 'valid', 'certificate_expires_at' => '2027-06-01T00:00:00Z', 'certificate_names' => ['<b>x</b>', 'www.certcheck.example']]);
        $certificate = OriginHealth::summarize($record->refresh())['roles']['primary']['certificate'];
        $this->assertSame(['result' => 'valid', 'verified' => false, 'expires_at' => '2027-06-01T00:00:00Z', 'message' => null], $certificate);
        $this->assertSame('www.certcheck.example', $record->origin_signals['primary']['manual']['certificate_names']);
        $this->view('filament.domain.origin-health', ['health' => OriginHealth::summarize($record)])->assertSee('Verification would pass.');
    }

    public function test_the_key_exchange_of_an_origin_is_chosen_in_the_form_and_an_old_server_is_reported(): void
    {
        $this->submit($this->form(), 'www', ['verify_tls' => false, 'key_exchange' => 'classic'])->assertHasNoFormErrors();
        $record = $this->domain->dnsRecords()->sole();
        $this->assertSame('classic', $record->origin['key_exchange']);
        $this->form()->mountTableAction('edit', $record)->assertSchemaStateSet(fn (array $state): array => ['origin.key_exchange' => 'classic']);
        $this->form()->callTableAction('edit', $record, ['origin.key_exchange' => 'auto'])->assertHasNoFormErrors();
        $this->assertArrayNotHasKey('key_exchange', $record->refresh()->origin);
        $this->form()->mountTableAction('edit', $record)->assertSchemaStateSet(fn (array $state): array => ['origin.key_exchange' => 'auto']);

        $record->requestOriginTest($this->owner);
        $this->answer(['status' => 'healthy', 'tls_result' => 'unverified', 'key_exchange' => 'classic_only']);
        $primary = OriginHealth::summarize($record->refresh())['roles']['primary'];
        $this->assertSame(['healthy', 'classic_only'], [$primary['state'], $primary['key_exchange']['result']]);
        $this->view('filament.domain.origin-health', ['health' => OriginHealth::summarize($record)])->assertSee('Your server does not support the newer key exchange.');

        $this->travel(31)->seconds();
        $record->requestOriginTest($this->owner);
        $this->answer(['status' => 'healthy', 'tls_result' => 'unverified']);
        $this->assertNull(OriginHealth::summarize($record->refresh())['roles']['primary']['key_exchange']);
    }

    public function test_the_origin_of_a_wildcard_is_tested_with_a_name_under_it(): void
    {
        $record = $this->domain->dnsRecords()->create(['type' => 'A', 'mode' => 'proxied', 'name' => '*.certcheck.example', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'ttl' => 60,
            'origin' => $this->origin(['host_header' => '*.certcheck.example', 'sni' => '*.certcheck.example', 'verify_tls' => true])]);
        $record->requestOriginTest($this->owner);
        $this->answer(['status' => 'healthy', 'certificate' => 'valid']);
        $this->assertSame('origin-check.certcheck.example', EdgeTask::query()->sole()->payload['origin']['sni']);
        $this->assertSame('healthy', $record->refresh()->origin_signals['primary']['manual']['status']);
    }

    private function form(): Testable
    {
        return Livewire::test(DnsRecordsRelationManager::class, ['ownerRecord' => $this->domain->refresh(), 'pageClass' => ViewDomain::class]);
    }

    private function submit(Testable $component, string $name = 'www', array $origin = []): Testable
    {
        return $component->callTableAction('create', null, ['type' => 'A', 'mode' => 'proxied', 'name' => $name, 'ttl' => 300,
            'origin' => [...$this->origin(['verify_tls' => true]), 'health_check' => ['enabled' => false], ...$origin]]);
    }

    /** Runs the queued test, takes it as the edge would and sends its answer. */
    private function answer(array $result, ?string $host = null): void
    {
        $operation = Operation::query()->where('type', 'edge.origin_test')->whereIn('status', ['pending', 'running'])->get()
            ->first(fn (Operation $one): bool => $host === null || $one->input['candidate']['host'] === $host);
        (new DispatchOriginTest($operation->id))->handle();
        $request = Request::create('/edge/v1/tasks', 'GET');
        $request->attributes->set('edge', $this->edge);
        $delivered = collect(app(EdgeAgentController::class)->tasks($request)->getData(true)['data']);
        $task = EdgeTask::query()->where('payload->operation_id', $operation->id)->sole();
        $this->assertContains($task->id, $delivered->pluck('id')->all());
        $request = Request::create('/edge/v1/tasks/'.$task->id.'/result', 'POST', ['status' => $result['status'] === 'healthy' ? 'succeeded' : 'failed', 'result' => $result]);
        $request->attributes->set('edge', $this->edge);
        $this->assertSame(200, app(EdgeAgentController::class)->taskResult($request, $task->id)->getStatusCode());
    }

    private function origin(array $override = []): array
    {
        return [...['host' => '8.8.8.8', 'port' => 443, 'scheme' => 'https', 'host_header' => 'www.certcheck.example', 'sni' => 'www.certcheck.example', 'verify_tls' => false,
            'connect_timeout_ms' => 1000, 'response_timeout_ms' => 1000, 'retry_count' => 0, 'websocket' => false], ...$override];
    }
}
