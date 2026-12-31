<?php

namespace Tests\Feature;

use App\Filament\Admin\Pages\InternetDiagnostics;
use App\Filament\Admin\Resources\NetworkEvents\Pages\ListNetworkEvents;
use App\Filament\Admin\Resources\NetworkIncidents\Pages\ListNetworkIncidents;
use App\Filament\Admin\Resources\NetworkMeasurements\Pages\ListNetworkMeasurements;
use App\Filament\Admin\Resources\NetworkTargets\Pages\ListNetworkTargets;
use App\Filament\Admin\Resources\NetworkTargets\Pages\ViewNetworkTarget;
use App\Filament\Admin\Resources\NetworkTargets\RelationManagers\RoutesRelationManager;
use App\Jobs\LookupInternetResource;
use App\Jobs\MeasureNetwork;
use App\Models\AuditLog;
use App\Models\NetworkMeasurement;
use App\Models\NetworkTarget;
use App\Models\Operation;
use App\Models\SystemSetting;
use App\Models\User;
use App\Support\PlatformSettings;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Tests\TestCase;

class InternetIntelligencePanelTest extends TestCase
{
    use RefreshDatabase;

    private const PAGES = ['internet', 'internet-lookup', 'internet-targets', 'internet-incidents', 'internet-measurements', 'internet-routing-changes'];

    private User $admin;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->admin = User::factory()->create(['type' => 'admin']);
        $this->settings(['enabled' => true, 'public_sources' => true]);
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        $this->actingAs($this->admin);
    }

    public function test_the_pages_exist_only_while_the_feature_is_on_and_only_for_administrators(): void
    {
        $target = $this->target();
        foreach ([...self::PAGES, "internet-targets/{$target->id}"] as $page) {
            $this->get("/admin/{$page}")->assertOk();
        }
        $this->get('/admin/internet')->assertSee('Watched targets')->assertSee('Routing changes');
        $this->settings(['enabled' => false]);
        foreach ([...self::PAGES, "internet-targets/{$target->id}"] as $page) {
            $this->get("/admin/{$page}")->assertForbidden();
        }
        $this->get('/admin')->assertOk()->assertDontSee('Internet overview');
        $this->settings(['enabled' => true]);
        $this->actingAs(User::factory()->create(['type' => 'user']));
        foreach (self::PAGES as $page) {
            $this->get("/admin/{$page}")->assertForbidden();
        }
    }

    public function test_a_target_is_added_edited_measured_and_deleted_with_the_rules_of_the_api(): void
    {
        Livewire::test(ListNetworkTargets::class)->callAction('create', ['value' => '10.0.0.5'])->assertHasActionErrors(['value']);
        $this->assertSame(0, NetworkTarget::query()->count());
        Livewire::test(ListNetworkTargets::class)->callAction('create', ['value' => 'www.example.com', 'label' => 'Shop', 'expected_origins' => ['64500']])->assertHasNoActionErrors();
        $target = NetworkTarget::query()->sole();
        $this->assertSame(['host', 'www.example.com', [64500], $this->admin->id], [$target->kind, $target->value, $target->expected_origins, (int) $target->created_by]);

        $page = Livewire::test(ViewNetworkTarget::class, ['record' => $target->id]);
        $page->assertSee('Shop')->assertSee('Not asked yet')->callAction('edit', ['label' => 'Shop front', 'checks' => ['http', 'ping'], 'port' => 8443])->assertHasNoActionErrors();
        $this->assertSame(['Shop front', ['ping', 'http'], 8443], [$target->refresh()->label, $target->checks, $target->port]);
        $page->callAction('edit', ['port' => 70000])->assertHasActionErrors(['port']);
        $page = Livewire::test(ViewNetworkTarget::class, ['record' => $target->id]);

        $page->callAction('readNow')->assertNotified('Asked');
        Queue::assertPushed(MeasureNetwork::class, 1);
        $this->settings(['requests_per_minute' => 1]);
        $page->callAction('readNow')->assertNotified('Not measured');
        Queue::assertPushed(MeasureNetwork::class, 1);

        $page->callAction('delete');
        $this->assertSame(0, NetworkTarget::query()->count());
        $this->assertSame(['internet.measurement_requested', 'internet.target_created', 'internet.target_deleted', 'internet.target_updated'], AuditLog::query()->where('action', 'like', 'internet.%')->orderBy('action')->pluck('action')->all());
    }

    public function test_the_overview_says_what_is_known_and_never_reads_missing_data_as_a_failure(): void
    {
        $this->get('/admin/internet')->assertSee('No edge can measure')->assertSee('Nothing is watched');
        $target = $this->target();
        $this->get('/admin/internet')->assertSee('Not known')->assertSee('Not measured');
        $this->measurement($target, 'edge-one', true);
        $this->measurement($target, 'edge-two', false);
        $this->get('/admin/internet')->assertSee('1 of 2 edges')->assertSee('Partly');
        // An old answer says nothing about now.
        NetworkMeasurement::query()->update(['created_at' => now()->subHours(5)]);
        $this->get('/admin/internet')->assertDontSee('1 of 2 edges')->assertSee('Not known');

        $this->settings(['public_sources' => false]);
        $this->get('/admin/internet')->assertSee('Routing is not read');
    }

    public function test_an_incident_shows_what_was_measured_apart_from_what_is_concluded(): void
    {
        $target = $this->target();
        $row = $this->measurement($target, 'edge-one', false);
        $incident = $target->incidents()->create(['kind' => 'unreachable', 'status' => 'open', 'open_key' => 'x', 'confidence' => 'medium', 'title' => 'Shop does not answer from any edge', 'facts' => ['edge-one: no answer over IPv4 in 2 rounds.'],
            'inference' => 'The problem is at the address.', 'evidence' => ['measurements' => [$row->id], 'routes' => [], 'events' => []], 'started_at' => now(), 'last_seen_at' => now()]);
        Livewire::test(ListNetworkIncidents::class)->assertCanSeeTableRecords([$incident])->mountTableAction('details', $incident)
            ->assertMountedActionModalSee(['What was measured', 'edge-one: no answer', 'Likely cause', 'The problem is at the address.', 'Evidence', 'edge-one over IPv4']);
        $this->get('/admin/internet')->assertSee('Shop does not answer from any edge')->assertSee('The problem is at the address.');
    }

    public function test_the_details_show_every_check_and_the_history_opens(): void
    {
        $target = $this->target();
        $row = $this->measurement($target, 'edge-one', true);
        Livewire::test(ListNetworkMeasurements::class)->mountTableAction('details', $row)->assertMountedActionModalSee(['12 ms', '1. 203.0.113.1, 0.4 ms', '2. No answer', 'Valid', '1500 bytes']);
        $route = $target->routes()->create(['source' => 'ris', 'resource' => '8.8.8.0/24', 'state' => 'announced', 'covering_prefix' => null, 'origins' => [64500], 'upstreams' => [['asn' => 64510, 'share' => 95.0]], 'networks' => [], 'paths' => ['64510 64500'],
            'seen' => 300, 'observers' => 310, 'rpki_state' => 'valid', 'roas' => [['origin' => 64500, 'prefix' => '8.8.8.0/24', 'max_length' => 24]], 'observed_at' => now(), 'last_seen_at' => now()]);
        Livewire::test(RoutesRelationManager::class, ['ownerRecord' => $target, 'pageClass' => ViewNetworkTarget::class])->mountTableAction('details', $route)
            ->assertMountedActionModalSee(['AS64510, 95% of paths', '300 of 310 networks', 'AS64500: 8.8.8.0/24, up to /24']);
        foreach (['origin_changed' => ['before' => [64500], 'after' => [64666]], 'rpki_changed' => ['before' => 'valid', 'after' => 'invalid'], 'path_changed' => ['gained' => [], 'lost' => [64510]], 'flapping' => ['changes' => 4, 'hours' => 24], 'network_added' => ['networks' => ['8.8.8.0/25'], 'count' => 1]] as $kind => $detail) {
            $event = $target->events()->create(['source' => 'ris', 'kind' => $kind, 'resource' => '8.8.8.0/24', 'detail' => $detail, 'occurred_at' => now()]);
            Livewire::test(ListNetworkEvents::class)->mountTableAction('details', $event)->assertMountedActionModalSee(['origin_changed' => 'AS64666', 'rpki_changed' => 'Invalid', 'path_changed' => 'Lost upstreams', 'flapping' => '4 in 24 hours', 'network_added' => '8.8.8.0/25'][$kind]);
        }
    }

    public function test_a_question_is_measured_or_looked_up_and_only_its_asker_reads_it(): void
    {
        $page = Livewire::test(InternetDiagnostics::class)->set('q', '127.0.0.1')->call('measure')->assertSee('This was not asked');
        $page->set('q', '8.8.8.8')->set('checks', [])->call('measure')->assertHasErrors('checks');
        Queue::assertNothingPushed();
        $page->set('checks', ['ping', 'trace'])->call('measure')->assertSee('Asking the edges');
        Queue::assertPushed(MeasureNetwork::class, 1);
        $operation = Operation::query()->sole();
        $this->assertSame(['ping', 'trace'], $operation->input['checks']);
        $row = $this->measurement(null, 'edge-one', true, $operation->id);
        $operation->update(['status' => 'succeeded']);
        $page->call('$refresh')->assertSee('edge-one')->assertSee('2 routers')->mountAction('details', ['id' => $row->id])->assertMountedActionModalSee('Largest packet');

        $page = Livewire::test(InternetDiagnostics::class)->set('q', '8.8.8.8')->call('lookUp')->assertSee('Asking the public sources');
        Queue::assertPushed(LookupInternetResource::class, 1);
        Operation::query()->where('type', 'internet.lookup')->sole()->update(['status' => 'succeeded', 'result' => ['kind' => 'address', 'value' => '8.8.8.8', 'read_at' => now()->toIso8601String(), 'registry' => ['state' => 'found', 'registry' => 'ARIN', 'holder' => 'Example Holder'],
            'routing' => ['ris' => ['state' => 'unavailable', 'reason' => 'stale'], 'routeviews' => ['resource' => '8.8.8.0/24', 'state' => 'announced', 'covering_prefix' => null, 'origins' => [64500], 'upstreams' => [], 'networks' => [], 'paths' => [], 'seen' => 40, 'observers' => null, 'rpki_state' => 'unknown', 'roas' => []]]]]);
        $page->call('$refresh')->assertSee('Example Holder')->assertSee('Data too old')->assertSee('40 networks')->assertSee('No ROA');
        $this->settings(['public_sources' => false]);
        Livewire::test(InternetDiagnostics::class)->assertDontSee('Look up asks')->call('lookUp')->assertForbidden();
    }

    private function target(): NetworkTarget
    {
        return NetworkTarget::query()->create(['kind' => 'address', 'value' => '8.8.8.8', 'label' => 'Shop', 'checks' => ['ping', 'tcp'], 'expected_origins' => []])->refresh();
    }

    private function measurement(?NetworkTarget $target, string $edge, bool $answers, ?string $operation = null): NetworkMeasurement
    {
        $row = NetworkMeasurement::query()->create(['network_target_id' => $target?->id, 'edge_id' => sprintf('00000000-0000-4000-8000-%012d', crc32($edge)), 'edge_name' => $edge, 'region' => 'sg', 'address' => '8.8.8.8', 'family' => 4, 'status' => 'pending', 'operation_id' => $operation]);
        $row->finish(true, $answers ? ['ping' => ['state' => 'answered', 'sent' => 10, 'received' => 10, 'avg_ms' => 12.0], 'trace' => ['state' => 'reached', 'hops' => [['ttl' => 1, 'address' => '203.0.113.1', 'ms' => 0.4], ['ttl' => 2]]], 'mtu' => ['state' => 'answered', 'bytes' => 1500],
            'http' => ['state' => 'answered', 'status_code' => 200, 'tls' => ['state' => 'verified']]] : ['tcp' => ['state' => 'no_answer']], null);

        return $row->refresh();
    }

    private function settings(array $values): void
    {
        $row = SystemSetting::query()->findOrFail('internet');
        $row->update(['values' => [...$row->values, ...$values]]);
        $this->app->forgetInstance(PlatformSettings::class);
    }
}
