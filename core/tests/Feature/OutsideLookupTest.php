<?php

namespace Tests\Feature;

use App\Filament\Admin\Pages\Investigate;
use App\Jobs\LookupOutsideDomain;
use App\Models\Operation;
use App\Models\PlatformDnsSetting;
use App\Models\User;
use App\Support\Investigate\OutsideLookup;
use App\Support\Investigate\Subject;
use App\Support\PlatformSettings;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Str;
use Illuminate\Validation\ValidationException;
use Livewire\Livewire;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

class OutsideLookupTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();
        config(['app.url' => 'https://panel.cdn-platform.example']);
        $this->settings(true);
    }

    public function test_it_is_off_by_default(): void
    {
        Queue::fake();
        $this->settings(false);
        $admin = User::factory()->admin()->create();

        $this->actingAs($admin)->withHeader('Idempotency-Key', (string) Str::uuid())->postJson('/api/investigate/lookup', ['q' => 'example.com'])->assertForbidden();
        Filament::setCurrentPanel(Filament::getPanel('admin'));
        Livewire::test(Investigate::class)->set('q', 'example.com')->call('search')->assertDontSeeHtml('investigate-lookup');
        Queue::assertNothingPushed();
    }

    public function test_the_api_accepts_the_request_and_only_the_requester_and_administrators_read_it(): void
    {
        Queue::fake();
        $user = User::factory()->create();
        $other = User::factory()->create();

        $response = $this->actingAs($user)->withHeader('Idempotency-Key', '6f9619ff-8b86-4d11-b42d-00cf4fc964ff')->postJson('/api/investigate/lookup', ['q' => 'https://Shop.Example.com/a?token=secret'])
            ->assertStatus(202)->assertJsonPath('data.status', 'pending');
        $id = $response->json('data.operation_id');

        // Only the name is kept: no path, no query.
        $this->assertSame(['user_id' => $user->id, 'name' => 'shop.example.com'], Operation::query()->findOrFail($id)->input);
        $this->assertDatabaseHas('audit_logs', ['action' => 'investigate.lookup_requested', 'actor_id' => $user->id]);
        Queue::assertPushed(LookupOutsideDomain::class, 1);
        $this->withHeader('Idempotency-Key', '6f9619ff-8b86-4d11-b42d-00cf4fc964ff')->postJson('/api/investigate/lookup', ['q' => 'https://Shop.Example.com/a?token=secret'])->assertStatus(202)->assertJsonPath('data.operation_id', $id);
        Queue::assertPushed(LookupOutsideDomain::class, 1);
        $this->getJson("/api/operations/{$id}")->assertOk();
        $this->actingAs($other)->getJson("/api/operations/{$id}")->assertForbidden();
        $this->actingAs(User::factory()->admin()->create())->getJson("/api/operations/{$id}")->assertOk();
    }

    /** @return array<string, array{0: string}> */
    public static function refused(): array
    {
        return array_combine($values = ['203.0.113.9', '2001:db8::1', '10.0.0.0/8', 'AS64500', 'http://127.0.0.1/', 'http://[::1]:8080/x', 'printer.local', 'db.internal',
            'host.localhost', 'router.home.arpa', '9.113.0.203.in-addr.arpa', 'secret.onion', 'box.lan', 'panel.cdn-platform.example', 'ns1.cdn-platform.example', '0123456789abcdef0123'], array_map(fn (string $value): array => [$value], $values));
    }

    #[DataProvider('refused')]
    public function test_addresses_internal_names_and_platform_names_are_refused(string $value): void
    {
        PlatformDnsSetting::query()->create(['id' => 1, 'revision' => 1, 'platform_domain' => 'cdn-platform.example', 'proxy_hostname' => 'proxy.cdn-platform.example',
            'nameservers' => [['hostname' => 'ns1.cdn-platform.example', 'ipv4' => '203.0.113.1'], ['hostname' => 'ns2.cdn-platform.example', 'ipv4' => '203.0.113.2']],
            'soa_primary' => 'ns1.cdn-platform.example', 'soa_mailbox' => 'host.cdn-platform.example', 'soa_refresh' => 3600, 'soa_retry' => 600, 'soa_expire' => 86400, 'soa_minimum_ttl' => 60, 'default_ttl' => 300]);

        $this->expectException(ValidationException::class);
        app(OutsideLookup::class)->name(Subject::parse($value));
    }

    public function test_the_job_reads_dns_registration_and_certificates_and_sends_only_the_name(): void
    {
        $this->resolver([DNS_A => [['ip' => '45.9.9.9', 'ttl' => 300]], DNS_MX => [['target' => 'mail.example.com', 'pri' => 10, 'ttl' => 60]]]);
        Http::fake([
            'data.iana.org/*' => Http::response(['services' => [[['com'], ['https://rdap.example.net/']]]]),
            'rdap.example.net/domain/shop.example.com' => Http::response('', 404),
            'rdap.example.net/domain/example.com' => Http::response(['status' => ['active'], 'events' => [['eventAction' => 'expiration', 'eventDate' => '2027-01-01T00:00:00Z']],
                'entities' => [['roles' => ['registrar'], 'vcardArray' => ['vcard', [['fn', [], 'text', 'Example Registrar']]]], ['roles' => ['registrant'], 'vcardArray' => ['vcard', [['fn', [], 'text', 'A Person']]]]],
                'nameservers' => [['ldhName' => 'NS1.EXAMPLE.COM']]]),
            'crt.sh/*' => Http::response([['issuer_name' => 'C=US, O=Example CA', 'name_value' => "shop.example.com\nwww.example.com", 'not_before' => '2026-01-01T00:00:00', 'not_after' => '2027-01-01T00:00:00']]),
        ]);
        $operation = $this->lookUp('https://shop.example.com/private/path?token=secret');

        $this->assertSame('succeeded', $operation->status);
        $result = $operation->result;
        $this->assertSame(['ok', 'found', 'ok'], [$result['state'], $result['registration']['state'], $result['certificates']['state']]);
        $this->assertSame(['example.com', 'Example Registrar', '2027-01-01T00:00:00Z', ['ns1.example.com']],
            [$result['registration']['name'], $result['registration']['registrar'], $result['registration']['expires'], $result['registration']['nameservers']]);
        $this->assertSame([['type' => 'A', 'value' => '45.9.9.9', 'ttl' => 300], ['type' => 'MX', 'value' => '10 mail.example.com', 'ttl' => 60]], $result['dns']);
        $this->assertSame(['shop.example.com', 'www.example.com'], $result['certificates']['entries'][0]['names']);
        $this->assertStringNotContainsString('A Person', json_encode($result));
        // The searched URL is never requested, and nothing of its path or query leaves.
        foreach (Http::recorded() as [$request]) {
            /** @var Request $request */
            $this->assertContains(parse_url($request->url(), PHP_URL_HOST), ['data.iana.org', 'rdap.example.net', 'crt.sh'], $request->url());
            $this->assertStringNotContainsString('private', $request->url());
            $this->assertStringNotContainsString('secret', $request->url());
        }
    }

    /** @return array<string, array{0: array<int, ?list<array<string, mixed>>>, 1: string}> */
    public static function unsendable(): array
    {
        return [
            'private IPv4' => [[DNS_A => [['ip' => '10.1.2.3']]], 'internal_address'],
            'loopback IPv6' => [[DNS_A => [['ip' => '45.9.9.9']], DNS_AAAA => [['ipv6' => '::1']]], 'internal_address'],
            'metadata' => [[DNS_A => [['ip' => '169.254.169.254']]], 'internal_address'],
            'no answer' => [[DNS_A => null], 'dns_unavailable'],
        ];
    }

    #[DataProvider('unsendable')]
    public function test_a_name_that_resolves_inside_or_not_at_all_goes_no_further(array $answers, string $state): void
    {
        $this->resolver($answers);
        Http::fake();

        $operation = $this->lookUp('intra.example.com');

        $this->assertSame(['succeeded', $state], [$operation->status, $operation->result['state']]);
        $this->assertArrayNotHasKey('dns', $operation->result);
        Http::assertNothingSent();
    }

    public function test_outside_services_that_fail_are_reported_and_nothing_fails(): void
    {
        $this->resolver([]);
        Http::fake(['data.iana.org/*' => Http::response('', 500), 'crt.sh/*' => Http::response('<html>busy</html>')]);

        $operation = $this->lookUp('example.com');

        $this->assertSame(['succeeded', 'unknown', 'unavailable'], [$operation->status, $operation->result['registration']['state'], $operation->result['certificates']['state']]);
    }

    public function test_turning_it_off_stops_a_queued_lookup_without_sending_anything(): void
    {
        Queue::fake();
        Http::fake();
        $operation = app(OutsideLookup::class)->request(User::factory()->create(), Subject::parse('example.com'), null);
        $this->settings(false);

        app()->call([new LookupOutsideDomain($operation->id), 'handle']);

        $this->assertSame('failed', $operation->refresh()->status);
        $this->assertSame(0, Operation::query()->unresolvedFailures()->count());
        Http::assertNothingSent();
    }

    public function test_one_lookup_runs_at_a_time_and_a_waiting_one_runs_afterwards(): void
    {
        $this->resolver([]);
        Http::fake(['data.iana.org/*' => Http::response(['services' => []]), 'crt.sh/*' => Http::response([])]);
        Queue::fake();
        $operation = app(OutsideLookup::class)->request(User::factory()->create(), Subject::parse('example.com'), null);
        $running = Cache::lock(LookupOutsideDomain::LOCK, 60);
        $this->assertTrue($running->get());

        $job = (new LookupOutsideDomain($operation->id))->withFakeQueueInteractions();
        app()->call([$job, 'handle']);

        $job->assertReleased(LookupOutsideDomain::RETRY_SECONDS);
        $this->assertSame('pending', $operation->refresh()->status);
        Http::assertNothingSent();

        $running->release();
        app()->call([(new LookupOutsideDomain($operation->id))->withFakeQueueInteractions(), 'handle']);

        $this->assertSame('succeeded', $operation->refresh()->status);
        $this->assertTrue($running->get(), 'the lock is given back');
    }

    public function test_a_lookup_that_waited_too_long_ends_with_a_clear_message(): void
    {
        Queue::fake();
        Http::fake();
        $operation = app(OutsideLookup::class)->request(User::factory()->create(), Subject::parse('example.com'), null);
        $this->assertTrue(Cache::lock(LookupOutsideDomain::LOCK, 600)->get());
        $this->travel(LookupOutsideDomain::WAIT_SECONDS + 1)->seconds();

        $job = (new LookupOutsideDomain($operation->id))->withFakeQueueInteractions();
        app()->call([$job, 'handle']);

        $job->assertNotReleased();
        $this->assertSame(['failed', LookupOutsideDomain::BUSY], [$operation->refresh()->status, $operation->error]);
        Http::assertNothingSent();
    }

    public function test_one_time_limit_covers_all_services_and_what_was_not_read_is_unavailable(): void
    {
        Http::fake();
        $this->app->instance(OutsideLookup::class, $slow = new class extends OutsideLookup
        {
            protected function resolve(string $name, int $type): ?array
            {
                if ($type !== DNS_AAAA) {
                    return $type === DNS_A ? [['ip' => '45.9.9.9', 'ttl' => 60]] : [];
                }
                // The second question uses up the whole limit.
                (new \ReflectionProperty(OutsideLookup::class, 'deadline'))->setValue($this, hrtime(true) - 1);

                return [];
            }
        });

        $result = $slow->read('example.com');

        $this->assertSame(['ok', true, 'unknown', 'unavailable'], [$result['state'], $result['dns_partial'], $result['registration']['state'], $result['certificates']['state']]);
        Http::assertNothingSent();
    }

    public function test_requests_are_limited_per_user(): void
    {
        Queue::fake();
        $this->actingAs(User::factory()->create());
        foreach (range(1, 5) as $i) {
            $this->withHeader('Idempotency-Key', (string) Str::uuid())->postJson('/api/investigate/lookup', ['q' => 'example.com'])->assertStatus(202);
        }

        $this->withHeader('Idempotency-Key', (string) Str::uuid())->postJson('/api/investigate/lookup', ['q' => 'example.com'])->assertStatus(429)->assertHeader('Retry-After');
        $this->withHeader('Idempotency-Key', (string) Str::uuid())->postJson('/api/investigate/lookup', ['q' => 'localhost.localdomain'])->assertUnprocessable();
    }

    public function test_the_page_asks_and_shows_the_result(): void
    {
        $this->resolver([DNS_A => [['ip' => '45.9.9.9', 'ttl' => 300]]]);
        Http::fake(['data.iana.org/*' => Http::response(['services' => []]), 'crt.sh/*' => Http::response([])]);
        $this->actingAs(User::factory()->admin()->create());
        Filament::setCurrentPanel(Filament::getPanel('admin'));

        // The test queue runs the job at once.
        Livewire::test(Investigate::class)->set('q', 'example.com')->call('search')->assertSee('Only the domain name is sent')
            ->call('lookUp')->assertSee('45.9.9.9')->assertSee('publishes no registration service')->assertSee('lists no certificate');
    }

    private function lookUp(string $value): Operation
    {
        Queue::fake();
        $operation = app(OutsideLookup::class)->request(User::factory()->create(), Subject::parse($value), null);
        app()->call([new LookupOutsideDomain($operation->id), 'handle']);

        return $operation->refresh();
    }

    /** @param  array<int, ?list<array<string, mixed>>>  $answers */
    private function resolver(array $answers): void
    {
        $this->app->instance(OutsideLookup::class, new class($answers) extends OutsideLookup
        {
            public function __construct(private array $answers) {}

            protected function resolve(string $name, int $type): ?array
            {
                return array_key_exists($type, $this->answers) ? $this->answers[$type] : [];
            }
        });
    }

    private function settings(bool $lookups): void
    {
        app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => true, 'searches_per_minute' => 100, 'outside_lookups' => $lookups, 'lookups_per_minute' => 5]]);
    }
}
