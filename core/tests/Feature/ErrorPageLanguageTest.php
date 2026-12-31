<?php

namespace Tests\Feature;

use App\Filament\Domain\Resources\Domains\Pages\ViewDomain;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\ChangeLogObject;
use App\Models\Domain;
use App\Models\EdgeRevision;
use App\Models\SystemSetting;
use App\Models\User;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Str;
use Livewire\Livewire;
use Tests\TestCase;

/** The language of the pages the edge writes: the domain's choice, or the platform default for a domain that inherits. */
class ErrorPageLanguageTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
    }

    private function domain(string $name, ?array $proxy = null): Domain
    {
        $domain = Domain::query()->create(['name' => $name, 'display_name' => 'D', 'lifecycle_state' => 'active', 'revision' => 1, 'nameservers_verified_at' => now(), 'tls_mode' => 'disabled', 'proxy_settings' => $proxy]);
        $domain->dnsRecords()->create(['name' => $name, 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'mode' => 'proxied', 'ttl' => 60,
            'origin' => ['host' => '8.8.8.8', 'port' => 80, 'scheme' => 'http', 'host_header' => $name, 'sni' => null, 'verify_tls' => false, 'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => null]]);

        return $domain;
    }

    /** @return array<string, mixed> the settings the cells receive for the domain */
    private function snapshotSettings(Domain $domain): array
    {
        $domain->increment('revision');
        (new ReconcileEdgeDomain($domain->id))->handle();

        return EdgeRevision::query()->where('domain_id', $domain->id)->latest('revision')->firstOrFail()->snapshot['settings'];
    }

    private function platform(bool $localized): void
    {
        $row = SystemSetting::query()->findOrFail('proxy_defaults');
        $row->update(['values' => [...$row->values, 'localized_error_pages' => $localized]]);
        app()->forgetInstance(PlatformSettings::class);
    }

    private function proxy(array $over = []): array
    {
        return ['enabled' => true, 'redirect_https' => false, 'http_versions' => ['1.1', '2'], 'retry_count' => 0, 'maintenance' => null, ...$over];
    }

    public function test_pages_are_english_at_first_and_a_domain_can_differ_from_the_platform_default(): void
    {
        $this->assertFalse(app(PlatformSettings::class)->get('proxy_defaults', 'localized_error_pages'));
        $domains = [
            [$this->domain('new.example'), false, true],
            [$this->domain('inherit.example', $this->proxy(['page_language' => 'inherit'])), false, true],
            [$this->domain('english.example', $this->proxy(['page_language' => 'english'])), false, false],
            [$this->domain('country.example', $this->proxy(['page_language' => 'country'])), true, true],
        ];
        foreach ([false, true] as $platform) {
            $this->platform($platform);
            foreach ($domains as [$domain, $off, $on]) {
                $this->assertSame($platform ? $on : $off, $this->snapshotSettings($domain)['localized_pages'] ?? false, $domain->name);
            }
        }
        $this->assertArrayNotHasKey('page_language', $this->snapshotSettings($domains[1][0]), 'a domain that inherits carries no choice');
        $records = ChangeLogObject::query()->get()->filter(fn (ChangeLogObject $object): bool => str_contains((string) $object->getAttribute('body'), '"localized_pages"'));
        $this->assertCount(0, $records, 'a domain record keeps only the choice, so a new platform default never rewrites it');
    }

    public function test_the_choice_is_validated_authorized_kept_when_omitted_and_restored_by_rollback(): void
    {
        $owner = User::factory()->create();
        $domain = $this->domain('policy.example', $this->proxy());
        $domain->users()->attach($owner->id);
        $send = fn (User $user, array $over) => $this->actingAs($user)->withHeader('Idempotency-Key', (string) Str::uuid())->patchJson("/api/domains/{$domain->id}/proxy", $this->proxy($over));

        $send($owner, ['page_language' => 'fr'])->assertUnprocessable()->assertJsonValidationErrors('page_language');
        $send(User::factory()->create(), ['page_language' => 'country'])->assertNotFound();
        $send($owner, ['page_language' => 'country'])->assertStatus(202);
        $this->assertTrue($this->snapshotSettings($domain->refresh())['localized_pages']);
        $revision = EdgeRevision::query()->where('domain_id', $domain->id)->latest('revision')->firstOrFail();
        $revision->update(['status' => 'validated']);

        $send($owner, ['retry_count' => 1])->assertStatus(202);
        $this->assertSame('country', $domain->refresh()->proxy_settings['page_language'], 'a request that omits the choice keeps it');
        $send($owner, ['page_language' => 'english'])->assertStatus(202);
        $this->assertArrayNotHasKey('localized_pages', $this->snapshotSettings($domain->refresh()));

        $this->actingAs($owner)->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson("/api/domains/{$domain->id}/rollback", ['revision' => $revision->revision])->assertStatus(202);
        $this->assertSame('country', $domain->refresh()->proxy_settings['page_language']);
    }

    public function test_rolling_back_to_an_inheriting_revision_does_not_freeze_the_platform_default(): void
    {
        $this->platform(true);
        $owner = User::factory()->create();
        $domain = $this->domain('frozen.example', $this->proxy());
        $domain->users()->attach($owner->id);
        $this->assertTrue($this->snapshotSettings($domain)['localized_pages']);
        $revision = EdgeRevision::query()->where('domain_id', $domain->id)->latest('revision')->firstOrFail();
        $revision->update(['status' => 'validated']);
        $domain->update(['proxy_settings' => $this->proxy(['page_language' => 'english'])]);

        $this->actingAs($owner)->withHeader('Idempotency-Key', (string) Str::uuid())
            ->postJson("/api/domains/{$domain->id}/rollback", ['revision' => $revision->revision])->assertStatus(202);
        $this->platform(false);
        $this->assertArrayNotHasKey('localized_pages', $this->snapshotSettings($domain->refresh()));
    }

    public function test_an_assigned_user_chooses_the_language_in_the_panel(): void
    {
        $owner = User::factory()->create();
        $domain = $this->domain('panel.example', $this->proxy());
        $domain->users()->attach($owner->id);
        $this->actingAs($owner);

        Livewire::test(ViewDomain::class, ['record' => $domain->getRouteKey()])
            ->callAction('proxyDefaults', ['page_language' => 'country'])->assertHasNoActionErrors();
        $this->assertSame('country', $domain->refresh()->proxy_settings['page_language']);
    }
}
