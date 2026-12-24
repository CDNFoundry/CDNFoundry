<?php

namespace Tests\Feature;

use App\Enums\DomainLifecycleState;
use App\Filament\Domain\Resources\Domains\Widgets\DomainSummary;
use App\Models\Domain;
use App\Models\User;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Support\Facades\Http;
use Livewire\Livewire;
use Tests\TestCase;

class DomainSummaryTest extends TestCase
{
    use RefreshDatabase;

    public function test_status_cells_render_and_traffic_says_unavailable_while_clickhouse_is_down(): void
    {
        [$user, $domain] = $this->domainWithUser();
        Http::fake(fn () => throw new ConnectionException('Connection refused'));

        Livewire::actingAs($user)->test(DomainSummary::class, ['record' => $domain])
            ->assertSeeInOrder(['Serving', 'Nameservers', 'Verified', 'DNS records', 'Certificate', 'Protection', 'Normal', 'Cache', 'On', 'Never purged'])
            ->assertSee('Traffic data is unavailable right now.')
            ->assertDontSee('From cache');
    }

    public function test_traffic_totals_and_one_bar_per_hour_come_from_the_hourly_rollup(): void
    {
        [$user, $domain] = $this->domainWithUser();
        $rows = collect(range(1, 24))->map(fn (int $hour): string => json_encode([
            'bucket' => gmdate('Y-m-d H:00:00', time() - $hour * 3600), 'requests' => 50000, 'bytes_in' => 0, 'bytes_out' => 1073741824,
            'cache_hits' => 40000, 'cache_misses' => 10000, 'cache_bypass' => 0, 'cache_stale' => 0, 'cache_bytes_out' => 0,
            'requests_4xx' => 0, 'requests_5xx' => 0, 'origin_errors' => 0, 'origin_latency_sum_ms' => 0, 'origin_latency_samples' => 0,
        ]))->implode("\n");
        Http::fake(fn () => Http::response($rows."\n"));

        $html = Livewire::actingAs($user)->test(DomainSummary::class, ['record' => $domain])
            ->assertSeeInOrder(['Requests', '1.20 M', 'Bandwidth', '24.0 GiB', 'From cache', '80.0%'])
            ->html();
        // The 24 whole hours before this one plus the current hour, which has no rows yet.
        $this->assertSame(25, substr_count($html, ' requests"'));
    }

    public function test_problems_take_the_tone_and_the_words_of_the_problem(): void
    {
        [$user, $domain] = $this->domainWithUser([
            'incident_expires_at' => now()->addHour(), 'incident_started_at' => now(),
            'cache_development_mode_until' => now()->addHours(2), 'ns_check_result' => 'mismatch',
        ]);
        Http::fake(fn () => Http::response(''));

        $html = Livewire::actingAs($user)->test(DomainSummary::class, ['record' => $domain])
            ->assertSee('Under attack')->assertSee('Development mode')->assertSee('Changed')->assertSee('Fix it at your registrar')
            ->assertSee('No requests in the last 24 hours.')
            ->html();
        $this->assertMatchesRegularExpression('/data-testid="domain-summary-protection" data-tone="danger"/', $html);
        $this->assertMatchesRegularExpression('/data-testid="domain-summary-nameservers" data-tone="danger"/', $html);
        $this->assertMatchesRegularExpression('/data-testid="domain-summary-cache" data-tone="warning"/', $html);
    }

    /** @return array{0: User, 1: Domain} */
    private function domainWithUser(array $attributes = []): array
    {
        Filament::setCurrentPanel(Filament::getPanel('app'));
        $user = User::factory()->create();
        $domain = Domain::query()->create([
            'name' => 'summary.example.test', 'display_name' => 'Summary', 'lifecycle_state' => DomainLifecycleState::Active,
            'revision' => 1, 'nameservers_verified_at' => now(),
        ]);
        $domain->forceFill($attributes)->save();
        $domain->users()->attach($user, ['created_at' => now()]);

        return [$user, $domain->fresh()];
    }
}
