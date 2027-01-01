<?php

namespace Tests\Feature;

use App\Filament\Domain\Resources\Domains\Pages\ViewDomain;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use App\Models\EdgeRevision;
use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Str;
use Illuminate\Testing\TestResponse;
use Livewire\Livewire;
use Tests\TestCase;

/** HSTS grows one step at a time, only on a domain whose HTTPS works, and can be turned off again. */
class StrictTransportTest extends TestCase
{
    use RefreshDatabase;

    private User $owner;

    private Domain $domain;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->owner = User::factory()->create();
        $this->domain = Domain::query()->create(['name' => 'shop.example', 'display_name' => 'Shop', 'lifecycle_state' => 'active', 'revision' => 1, 'nameservers_verified_at' => now(), 'tls_mode' => 'custom', 'proxy_settings' => $this->settings()]);
        $this->domain->users()->attach($this->owner->id);
        $this->domain->dnsRecords()->create(['name' => 'shop.example', 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'mode' => 'proxied', 'ttl' => 60,
            'origin' => ['host' => '8.8.8.8', 'port' => 80, 'scheme' => 'http', 'host_header' => 'shop.example', 'sni' => null, 'verify_tls' => false, 'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => null]]);
    }

    private function settings(array $over = []): array
    {
        return ['enabled' => true, 'redirect_https' => true, 'http_versions' => ['1.1', '2'], 'retry_count' => 0, 'maintenance' => null, ...$over];
    }

    private function certificate(array $names = ['shop.example']): void
    {
        $certificate = $this->domain->tlsCertificates()->create(['kind' => 'custom', 'status' => 'active', 'names' => $names, 'certificate_pem' => 'certificate', 'chain_pem' => 'chain', 'private_key_ciphertext' => 'key',
            'fingerprint_sha256' => hash('sha256', implode($names)), 'not_before' => now()->subDay(), 'expires_at' => now()->addMonth(), 'activated_at' => now()]);
        $this->domain->update(['active_tls_certificate_id' => $certificate->id]);
    }

    private function save(array $over, ?User $user = null): TestResponse
    {
        return $this->actingAs($user ?? $this->owner)->withHeader('Idempotency-Key', (string) Str::uuid())->patchJson("/api/domains/{$this->domain->id}/proxy", $this->settings($over));
    }

    private function sent(): array
    {
        $this->domain->refresh()->increment('revision');
        (new ReconcileEdgeDomain($this->domain->id))->handle();

        return array_intersect_key(EdgeRevision::query()->where('domain_id', $this->domain->id)->latest('revision')->firstOrFail()->snapshot['settings'], ['hsts' => 1, 'hsts_subdomains' => 1]);
    }

    public function test_it_needs_working_https_and_grows_one_step_at_a_time(): void
    {
        $this->assertSame([], $this->sent(), 'a domain that never used it sends nothing');
        $this->save(['hsts' => 'five_minutes'])->assertUnprocessable()->assertJsonValidationErrors(['hsts' => 'valid certificate for every proxied hostname']);
        $this->certificate(['other.example']);
        $this->save(['hsts' => 'five_minutes'])->assertUnprocessable();
        $this->certificate();

        $this->save(['hsts' => 'five_minutes', 'redirect_https' => false])->assertUnprocessable()->assertJsonValidationErrors('redirect_https');
        $this->save(['hsts' => 'one_week'])->assertUnprocessable()->assertJsonValidationErrors(['hsts' => 'Choose 5 minutes (test) first']);
        $this->save(['hsts' => 'forever'])->assertUnprocessable();
        $this->save(['hsts' => 'five_minutes'], User::factory()->create())->assertNotFound();

        $this->save(['hsts' => 'five_minutes'])->assertStatus(202);
        $this->assertSame(['hsts' => 'five_minutes', 'hsts_subdomains' => false], $this->sent());
        $this->save(['hsts' => 'one_year'])->assertUnprocessable()->assertJsonValidationErrors(['hsts' => 'Choose 1 week first']);
        $this->save(['hsts' => 'one_week'])->assertStatus(202);
        $this->save(['hsts' => 'one_year', 'hsts_subdomains' => true])->assertStatus(202);
        $this->assertSame(['hsts' => 'one_year', 'hsts_subdomains' => true], $this->sent());

        // A certificate that ends later must not block an unrelated change, and a request without the fields keeps them.
        $this->domain->tlsCertificates()->update(['expires_at' => now()->subDay()]);
        $this->save(['retry_count' => 1])->assertStatus(202);
        $this->assertSame('one_year', $this->domain->refresh()->proxy_settings['hsts']);
        $this->save(['redirect_https' => false])->assertUnprocessable()->assertJsonValidationErrors('redirect_https');
    }

    public function test_turning_it_off_tells_browsers_to_forget_it(): void
    {
        $this->certificate();
        $this->save(['hsts' => 'off'])->assertStatus(202);
        $this->assertSame([], $this->sent(), 'off on a domain that never used it stays nothing');
        $this->save(['hsts' => 'five_minutes'])->assertStatus(202);

        $send = fn (string $mode) => $this->actingAs($this->owner)->withHeader('Idempotency-Key', (string) Str::uuid())->patchJson("/api/domains/{$this->domain->id}/tls", ['mode' => $mode]);
        $send('disabled')->assertUnprocessable()->assertJsonValidationErrors(['mode' => 'Turn HSTS off first']);
        $this->save(['hsts' => 'off', 'redirect_https' => false])->assertStatus(202);
        $this->assertSame(['hsts' => 'off'], $this->sent());
        $send('disabled')->assertStatus(202);
    }

    public function test_a_rollback_to_a_revision_without_it_turns_it_off_and_one_with_it_restores_it(): void
    {
        $this->certificate();
        $this->sent();
        $before = EdgeRevision::query()->where('domain_id', $this->domain->id)->latest('revision')->firstOrFail();
        $this->save(['hsts' => 'five_minutes'])->assertStatus(202);
        $this->sent();
        $with = EdgeRevision::query()->where('domain_id', $this->domain->id)->latest('revision')->firstOrFail();
        EdgeRevision::query()->update(['status' => 'validated']);
        $roll = fn (EdgeRevision $revision) => $this->actingAs($this->owner)->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson("/api/domains/{$this->domain->id}/rollback", ['revision' => $revision->revision])->assertStatus(202);

        $roll($before);
        $this->assertSame('off', $this->domain->refresh()->proxy_settings['hsts']);
        $roll($with);
        $this->assertSame('five_minutes', $this->domain->refresh()->proxy_settings['hsts']);
    }

    public function test_an_assigned_user_goes_through_the_steps_in_the_panel(): void
    {
        $this->actingAs($this->owner);
        $page = fn () => Livewire::test(ViewDomain::class, ['record' => $this->domain->getRouteKey()]);
        $page()->callAction('proxyDefaults', ['hsts' => 'five_minutes'])->assertHasActionErrors(['hsts']);
        $this->certificate();
        $page()->callAction('proxyDefaults', ['hsts' => 'five_minutes', 'hsts_subdomains' => true])->assertHasNoActionErrors()->assertSee('HSTS 5 minutes (test) with subdomains');
        $page()->callAction('proxyDefaults', ['redirect_https' => false])->assertHasActionErrors(['redirect_https']);
        $page()->callAction('tlsMode', ['mode' => 'disabled'])->assertHasActionErrors(['mode']);
        $page()->callAction('proxyDefaults', ['hsts' => 'off'])->assertHasNoActionErrors()->assertDontSee('HSTS 5');
        $this->assertSame('off', $this->domain->refresh()->proxy_settings['hsts']);
        $this->assertArrayNotHasKey('hsts_subdomains', $this->domain->proxy_settings);
    }
}
