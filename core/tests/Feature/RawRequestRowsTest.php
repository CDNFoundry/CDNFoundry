<?php

namespace Tests\Feature;

use App\Actions\CompileDomainSnapshot;
use App\Filament\Domain\Pages\RequestLogs as DomainRequestLogs;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use App\Models\User;
use App\Support\AnalyticsStore;
use App\Support\RawRequestRows;
use Carbon\CarbonImmutable;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Str;
use Livewire\Livewire;
use Tests\TestCase;

class RawRequestRowsTest extends TestCase
{
    use RefreshDatabase;

    public function test_every_row_is_kept_until_an_administrator_asks_for_a_sample(): void
    {
        Queue::fake();
        [$owner, $domain] = $this->ownedDomain();
        $url = "/api/admin/domains/{$domain->id}/raw-request-rows";

        $this->actingAs($owner)->getJson("/api/domains/{$domain->id}/raw-request-rows")->assertOk()
            ->assertJsonPath('data.mode', 'all')->assertJsonPath('data.sample_percent', null);
        $this->assertArrayNotHasKey('raw_log', $this->snapshot($domain));
        $this->actingAs($owner)->patchJson($url, ['mode' => 'sampled'])->assertForbidden();
        $this->actingAs(User::factory()->create())->getJson("/api/domains/{$domain->id}/raw-request-rows")->assertNotFound();

        $admin = User::factory()->admin()->create();
        $this->actingAs($admin)->patchJson($url, ['mode' => 'sampled', 'sample_percent' => 3])->assertUnprocessable()->assertJsonValidationErrors('sample_percent');
        $this->actingAs($admin)->patchJson($url, ['mode' => 'errors'])->assertUnprocessable()->assertJsonValidationErrors('mode');
        $this->assertSame(1, $domain->refresh()->revision);

        $headers = ['Idempotency-Key' => (string) Str::uuid()];
        $this->actingAs($admin)->withHeaders($headers)->patchJson($url, ['mode' => 'sampled'])->assertAccepted()->assertJsonPath('data.sample_percent', 5);
        $this->actingAs($admin)->withHeaders($headers)->patchJson($url, ['mode' => 'all'])->assertConflict();
        $this->assertSame(2, $domain->refresh()->revision);
        $this->assertSame(['sample_percent' => 5], $this->snapshot($domain)['raw_log']);
        $this->assertDatabaseHas('audit_logs', ['action' => 'raw_request_rows.updated', 'subject_id' => (string) $domain->id]);
        Queue::assertPushed(ReconcileEdgeDomain::class);

        // The same choice again changes nothing.
        $this->actingAs($admin)->withHeaders(['Idempotency-Key' => (string) Str::uuid()])->patchJson($url, ['mode' => 'sampled', 'sample_percent' => 5])->assertOk();
        $this->assertSame(2, $domain->refresh()->revision);

        $this->actingAs($admin)->withHeaders(['Idempotency-Key' => (string) Str::uuid()])->patchJson($url, ['mode' => 'all'])->assertAccepted();
        $this->assertArrayNotHasKey('raw_log', $this->snapshot($domain->refresh()));
        // Sampled rows stay stored for the retention, so screens keep saying so until they are gone.
        $this->assertTrue(RawRequestRows::partial($domain));
        CarbonImmutable::setTestNow(now()->addDays(8));
        $this->assertFalse(RawRequestRows::partial($domain->refresh()));
    }

    public function test_reads_weigh_rows_and_say_so_only_for_a_sampled_domain(): void
    {
        Filament::setCurrentPanel(Filament::getPanel('app'));
        [$owner, $domain] = $this->ownedDomain();
        Http::fake(['*' => Http::response('')]);
        $store = app(AnalyticsStore::class);
        $range = ['from' => CarbonImmutable::now('UTC')->subHour(), 'to' => CarbonImmutable::now('UTC'), 'raw' => true];

        $store->logs($domain, $range, 'requests', null);
        Http::assertNotSent(fn (Request $request): bool => str_contains($request->body(), 'sample_weight'));
        $this->assertSame('none', $store->metadata($range, $domain)['sampling']);
        $store->aggregate($domain, $range, 'compression');
        Http::assertSent(fn (Request $request): bool => str_contains($request->body(), 'compression_ratio') && str_contains($request->body(), 'cdnf.edge_events'));
        Livewire::actingAs($owner)->test(DomainRequestLogs::class)->assertDontSee(RawRequestRows::NOTICE);

        $domain->update(['raw_log_sample_percent' => 5]);
        $store->logs($domain, $range, 'requests', null);
        $store->topUrls($domain, $range);
        Http::assertSent(fn (Request $request): bool => str_contains($request->body(), 'challenge_solve_ms, sample_weight FROM'));
        Http::assertSent(fn (Request $request): bool => str_contains($request->body(), 'path, sum(sample_weight) AS requests'));
        $this->assertSame('raw_rows', $store->metadata($range, $domain)['sampling']);
        Livewire::actingAs($owner)->test(DomainRequestLogs::class)->assertSee(RawRequestRows::NOTICE);
        // Totals of a sampled domain never come from its rows.
        $store->aggregate($domain, $range, 'compression');
        Http::assertSent(fn (Request $request): bool => str_contains($request->body(), 'cdnf.edge_compression_hourly'));
    }

    /** @return array<string, mixed> */
    private function snapshot(Domain $domain): array
    {
        $domain->refresh()->load('dnsRecords', 'activeTlsCertificate', 'tlsCertificates');

        return CompileDomainSnapshot::execute($domain, $domain->revision, null, [], collect());
    }

    /** @return array{User, Domain} */
    private function ownedDomain(): array
    {
        $owner = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'rows.example', 'display_name' => 'Rows', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($owner);

        return [$owner, $domain];
    }
}
