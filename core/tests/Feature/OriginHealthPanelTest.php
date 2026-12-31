<?php

namespace Tests\Feature;

use App\Filament\Domain\Resources\Domains\Pages\ViewDomain;
use App\Filament\Domain\Resources\Domains\RelationManagers\DnsRecordsRelationManager;
use App\Models\Domain;
use App\Models\User;
use App\Support\OriginHealth;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Livewire\Livewire;
use Tests\TestCase;

class OriginHealthPanelTest extends TestCase
{
    use RefreshDatabase;

    public function test_assigned_user_can_inspect_individually_aged_probe_groups(): void
    {
        $this->freezeTime();
        $this->enableOriginMonitoring();
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'health-panel.example', 'display_name' => 'Health panel', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user);
        $record = $domain->dnsRecords()->create(['name' => 'www.health-panel.example', 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'ttl' => 60, 'mode' => 'proxied',
            'origin' => ['host' => '8.8.8.8', 'port' => 443, 'scheme' => 'https', 'health_check' => ['enabled' => true, 'interval_seconds' => 60]]]);
        OriginHealth::record($record, 'primary', 'active', ['status' => 'healthy', 'at' => now()->toIso8601String(), 'checksum' => OriginHealth::checksum($record->origin),
            'regions' => [
                ['group' => 'Frankfurt', 'state' => 'healthy', 'at' => now()->subSeconds(30)->toIso8601String(), 'address_family' => 4, 'latency_ms' => 0],
                ['group' => 'Singapore', 'state' => 'unhealthy', 'at' => now()->subHour()->toIso8601String(), 'address_family' => 6],
                ['group' => '<script>unobserved</script>', 'state' => 'unknown', 'address_family' => 6],
            ]]);
        Filament::setCurrentPanel(Filament::getPanel('app'));
        $this->actingAs($user);
        $this->assertTrue($user->can('view', $domain));

        $component = Livewire::test(DnsRecordsRelationManager::class, ['ownerRecord' => $domain, 'pageClass' => ViewDomain::class])
            ->assertTableActionVisible('originHealth', $record)
            ->mountTableAction('originHealth', $record)
            ->assertSet('mountedActions.0.name', 'originHealth');
        $html = $component->instance()->getMountedAction()->getModalContent()->render();
        foreach (['Frankfurt', 'Singapore', 'Stale', 'No observation', '0 ms', '&lt;script&gt;unobserved&lt;/script&gt;'] as $value) {
            $this->assertStringContainsString($value, $html);
        }
        $this->assertStringNotContainsString('<script>unobserved</script>', $html);
    }

    public function test_origin_details_remain_scoped_to_the_assigned_domain(): void
    {
        $user = User::factory()->create();
        $foreign = Domain::query()->create(['name' => 'foreign-health.example', 'display_name' => 'Foreign health', 'revision' => 1]);
        $this->actingAs($user)->get('/app/domains/'.$foreign->id)->assertNotFound();
    }

    public function test_a_stale_reading_keeps_what_it_last_reported(): void
    {
        $this->freezeTime();
        $this->enableOriginMonitoring();
        $domain = Domain::query()->create(['name' => 'stale-origins.example', 'display_name' => 'Stale', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $record = $domain->dnsRecords()->create(['name' => 'www.stale-origins.example', 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', 'stale'), 'ttl' => 60, 'mode' => 'proxied',
            'origin' => ['host' => '8.8.8.8', 'port' => 443, 'scheme' => 'https', 'health_check' => ['enabled' => true, 'interval_seconds' => 60]]]);
        OriginHealth::record($record, 'primary', 'passive', ['status' => 'unhealthy', 'at' => now()->subHours(17)->toIso8601String(), 'checksum' => OriginHealth::checksum($record->origin)]);

        $passive = OriginHealth::summarize($record->refresh())['roles']['primary']['signals']['passive'];

        $this->assertSame('stale', $passive['state']);
        $this->assertSame('unhealthy', $passive['last_result']);
        $html = view('filament.domain.origin-health', ['health' => OriginHealth::summarize($record)])->render();
        $this->assertStringContainsString('Last result: Unhealthy', $html);
    }

    public function test_the_sheet_shows_how_long_the_origin_has_been_down_and_its_recent_down_times(): void
    {
        $this->travelTo('2026-12-23 08:00:00');
        $this->enableOriginMonitoring();
        $domain = Domain::query()->create(['name' => 'down.example', 'display_name' => 'Down', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $record = $domain->dnsRecords()->create(['name' => 'www.down.example', 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', 'down'), 'ttl' => 60, 'mode' => 'proxied',
            'origin' => ['host' => '8.8.8.8', 'port' => 443, 'scheme' => 'https', 'health_check' => ['enabled' => true, 'interval_seconds' => 300]]]);
        // Down 08:00 to 08:20, up at 08:20, down again from 08:30.
        foreach (['08:00' => 'unhealthy', '08:10' => 'unhealthy', '08:20' => 'healthy', '08:30' => 'unhealthy', '08:42' => 'unhealthy'] as $time => $status) {
            $this->travelTo("2026-12-23 $time:00");
            OriginHealth::record($record, 'primary', 'active', ['status' => $status, 'scope' => $status === 'healthy' ? 'reachable' : 'origin']);
        }

        $html = view('filament.domain.origin-health', ['health' => OriginHealth::summarize($record->refresh())])->render();

        $this->assertStringContainsString('Down for', $html);
        $this->assertStringContainsString('12 minutes', $html);
        $this->assertStringContainsString('2026-12-23 08:30 UTC', $html);
        $this->assertStringContainsString('Recent down times', $html);
        $this->assertStringContainsString('20 min 0 s', $html);
        $this->assertStringNotContainsString('are kept', $html);
    }

    public function test_an_origin_that_fails_all_the_time_lists_only_the_last_down_times(): void
    {
        $this->travelTo('2026-12-23 08:00:00');
        $this->enableOriginMonitoring();
        $domain = Domain::query()->create(['name' => 'flapping.example', 'display_name' => 'Flapping', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $record = $domain->dnsRecords()->create(['name' => 'www.flapping.example', 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', 'flapping'), 'ttl' => 60, 'mode' => 'proxied',
            'origin' => ['host' => '8.8.8.8', 'port' => 443, 'scheme' => 'https', 'health_check' => ['enabled' => true, 'interval_seconds' => 300]]]);
        foreach (range(1, 40) as $round) {
            OriginHealth::record($record, 'primary', 'active', ['status' => 'unhealthy', 'scope' => 'origin']);
            $this->travel(302)->seconds();
            OriginHealth::record($record, 'primary', 'active', ['status' => 'healthy', 'scope' => 'reachable']);
            $this->travel(300)->seconds();
        }

        $html = view('filament.domain.origin-health', ['health' => OriginHealth::summarize($record->refresh())])->render();

        $this->assertSame(OriginHealth::MAXIMUM_OUTAGES, substr_count($html, '5 min 2 s'));
        $this->assertStringContainsString('Last 10 are kept', $html);
    }

    public function test_the_length_of_a_down_time_always_has_two_units(): void
    {
        foreach ([0 => '0 min 0 s', 42 => '0 min 42 s', 1602 => '26 min 42 s', 1620 => '27 min 0 s', 7200 => '2 h 0 min', 11530 => '3 h 12 min', 187200 => '2 d 4 h'] as $seconds => $text) {
            $this->assertSame($text, OriginHealth::shortDuration($seconds));
        }
    }

    public function test_a_disabled_origin_shows_one_line_instead_of_empty_signal_rows(): void
    {
        $html = view('filament.domain.origin-health', ['health' => ['status' => 'disabled', 'state' => 'disabled', 'roles' => ['primary' => ['state' => 'disabled', 'monitoring' => 'enabled', 'signals' => [
            'active' => ['state' => 'disabled'], 'manual' => ['state' => 'none'], 'passive' => ['state' => 'none'],
        ]]]]])->render();

        $this->assertStringContainsString('Health check is off for this origin', $html);
        $this->assertStringNotContainsString('Scheduled probes', $html);
        $this->assertStringNotContainsString('Live traffic', $html);
    }
}
