<?php

namespace Tests\Feature;

use App\Enums\DomainLifecycleState;
use App\Models\AuditLog;
use App\Models\ClientReputation;
use App\Models\Domain;
use App\Models\User;
use App\Support\AnalyticsStore;
use App\Support\Investigate\Investigation;
use App\Support\Investigate\Subject;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Illuminate\Validation\ValidationException;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

class InvestigateTest extends TestCase
{
    use RefreshDatabase;

    /** @var list<array{sql: string, query: array<string, mixed>}> */
    private array $queries = [];

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        Http::fake(function (Request $request) {
            parse_str((string) parse_url($request->url(), PHP_URL_QUERY), $query);
            $this->queries[] = ['sql' => $request->body(), 'query' => $query];

            return Http::response(str_contains($request->body(), 'AS kind') ? $this->traffic($request->body()) : '');
        });
    }

    public function test_it_is_off_until_an_administrator_turns_it_on(): void
    {
        [$admin] = $this->accounts();

        $this->actingAs($admin)->getJson('/api/investigate?q=203.0.113.9')->assertForbidden();
        $this->assertSame([], $this->queries);

    }

    public function test_the_search_box_reads_each_kind_of_value(): void
    {
        foreach ([
            '203.0.113.9' => ['address', '203.0.113.9'],
            '2001:DB8:0:0::1' => ['address', '2001:db8::1'],
            '::ffff:192.0.2.1' => ['address', '192.0.2.1'],
            '203.0.113.77/24' => ['network', '203.0.113.0/24'],
            '2001:db8:abcd::1/48' => ['network', '2001:db8:abcd::/48'],
            'as64500' => ['asn', 'AS64500'],
            'Example.COM.' => ['domain', 'example.com'],
            'münchen.example' => ['domain', 'xn--mnchen-3ya.example'],
            'https://Example.com/a%20b?token=secret#part' => ['url', 'https://example.com/a%20b'],
            'example.com/café' => ['url', 'http://example.com/caf%C3%A9'],
            'http://[2001:db8::1]:8080/x' => ['url', 'http://[2001:db8::1]/x'],
            '4FA1C2D9E0B34A7D4FA1C2D9E0B34A7D' => ['request', '4fa1c2d9e0b34a7d4fa1c2d9e0b34a7d'],
        ] as $input => [$type, $value]) {
            $subject = Subject::parse((string) $input);
            $this->assertSame([$type, $value], [$subject->type, $subject->value], (string) $input);
        }
    }

    /** @return array<string, array{0: mixed}> */
    public static function hostileValues(): array
    {
        return collect([
            'empty' => '', 'array' => ['203.0.113.9'], 'long' => str_repeat('a', 2100).'.com', 'control' => "example.com\n.evil", 'all v4' => '0.0.0.0/0', 'wide v6' => '::/8',
            'bad prefix' => '203.0.113.0/99', 'zone id' => 'fe80::1%eth0', 'sql' => "' OR 1=1 --", 'scheme' => 'javascript://example.com/%0aalert(1)', 'file' => 'file:///etc/passwd',
            'credentials' => 'https://user:pass@example.com/', 'spaces' => 'https://example.com/a b', 'one label' => 'localhost', 'suffix' => 'co.uk', 'asn zero' => 'AS0', 'asn large' => 'AS99999999999',
            'null byte' => "example.com\0",
        ])->map(fn (mixed $value): array => [$value])->all();
    }

    #[DataProvider('hostileValues')]
    public function test_hostile_values_are_refused(mixed $value): void
    {
        $this->expectException(ValidationException::class);
        Subject::parse($value);
    }

    public function test_an_administrator_full_address_search_covers_the_platform_and_is_audited(): void
    {
        [$admin, , $mine] = $this->accounts();
        $this->enable();

        $response = $this->actingAs($admin)->getJson('/api/investigate?q=198.51.100.7')->assertOk()
            ->assertJsonPath('data.subject.value', '198.51.100.7')->assertJsonPath('data.subject.widened_from', null)
            ->assertJsonPath('data.traffic.state', 'ok')->assertJsonPath('data.traffic.totals.requests', 3);

        $this->assertNotSame([], $this->queries);
        $this->assertSame('198.51.100.7', $this->queries[0]['query']['param_subject_address']);
        $this->assertArrayNotHasKey('param_domain_ids', $this->queries[0]['query']);
        $this->assertStringContainsString('occurred_at >= {from:DateTime64}', $this->queries[0]['sql']);
        // Client addresses stay masked and one network's addresses are added together.
        $this->assertSame([], $response->json('data.traffic.addresses'));
        $audit = AuditLog::query()->where('action', 'investigate.address_searched')->sole();
        $this->assertSame([$admin->id, '198.51.100.7'], [$audit->actor_id, $audit->metadata['value']]);

        // A masked network is what every viewer sees, so searching one is not a full-address search.
        $this->getJson('/api/investigate?q=198.51.100.0/24')->assertOk();
        $this->assertSame(1, AuditLog::query()->where('action', 'investigate.address_searched')->count());
        $this->assertSame([['value' => '198.51.100.0/24', 'requests' => 3, 'blocked' => 1]], $this->getJson('/api/investigate?q=AS64500')->json('data.traffic.addresses'));
    }

    public function test_a_network_or_as_number_over_all_domains_is_cut_to_a_day_and_says_why(): void
    {
        [$admin, $user] = $this->accounts();
        $this->enable();
        $this->actingAs($admin);

        foreach (['198.51.100.0/24', 'AS64500'] as $value) {
            $this->queries = [];
            $this->getJson("/api/investigate?q={$value}&window=7d")->assertOk()->assertJsonPath('data.window', '24h')
                ->assertJsonPath('data.window_note', Investigation::SHORTENED);
            $query = $this->queries[0]['query'];
            $this->assertEqualsWithDelta(86400, strtotime($query['param_to']) - strtotime($query['param_from']), 2, $value);
        }
        // A day or less needs no note, and one address or request ID keeps its week.
        $this->getJson('/api/investigate?q=AS64500&window=24h')->assertJsonPath('data.window_note', null);
        foreach (['198.51.100.7', '0123456789abcdef0123'] as $value) {
            $this->getJson("/api/investigate?q={$value}&window=7d")->assertJsonPath('data.window', '7d')->assertJsonPath('data.window_note', null);
        }
        // A domain user reads only their own domains, so the week stays, also for the network one address widens to.
        foreach (['198.51.100.0/24', 'AS64500', '198.51.100.7'] as $value) {
            $this->actingAs($user)->getJson("/api/investigate?q={$value}&window=7d")->assertJsonPath('data.window', '7d')->assertJsonPath('data.window_note', null);
        }
    }

    public function test_one_read_gives_the_totals_and_only_the_breakdowns_that_say_something(): void
    {
        [$admin] = $this->accounts();
        $this->enable();
        $this->actingAs($admin);

        foreach ([
            '198.51.100.7' => ['domain_id', 'country', 'asn', 'path'],
            '0123456789abcdef0123' => ['domain_id', 'country', 'asn', 'path', 'client_ip'],
            '198.51.100.0/24' => ['domain_id', 'country', 'asn', 'path'],
            'AS64500' => ['domain_id', 'country', 'path', 'client_ip'],
            'https://mine.example.test/a' => ['country', 'asn', 'client_ip'],
        ] as $value => $columns) {
            $this->queries = [];
            $this->getJson('/api/investigate?q='.urlencode((string) $value))->assertOk()->assertJsonPath('data.traffic.totals.requests', 3);
            $reads = array_values(array_filter($this->queries, fn (array $query): bool => str_contains($query['sql'], 'AS kind')));
            $this->assertCount(1, $reads, (string) $value);
            preg_match_all("/\('([a-z_]+)', toString/", $reads[0]['sql'], $asked);
            $this->assertSame($columns, $asked[1], (string) $value);
            // A group-by on many addresses and paths spills instead of running out of the query's memory.
            $this->assertLessThan((int) $reads[0]['query']['max_memory_usage'], (int) $reads[0]['query']['max_bytes_before_external_group_by']);
        }
    }

    public function test_a_domain_user_searches_only_their_domains_and_only_the_masked_network(): void
    {
        [, $user, $mine, $other] = $this->accounts();
        $this->enable();
        ClientReputation::query()->create(['client_key' => '198.51.100.7', 'score' => 900, 'band' => 'high', 'events' => 1, 'requests' => 1, 'domain_count' => 2, 'cell_count' => 2, 'edge_count' => 1, 'first_seen_at' => now(), 'last_seen_at' => now()]);
        $mine->ipLists()->create(['name' => 'office', 'entries' => ['198.51.100.200/32'], 'entry_count' => 1]);
        $other->ipLists()->create(['name' => 'secret', 'entries' => ['198.51.100.7/32'], 'entry_count' => 1]);
        $mine->securityRules()->create(['conditions' => [['field' => 'client_ip', 'operator' => 'equals', 'value' => '198.51.100.7']], 'action' => 'block', 'priority' => 1, 'enabled' => true, 'fingerprint' => str_repeat('a', 64), 'mode' => 'enforce']);
        $other->securityRules()->create(['conditions' => [['field' => 'client_ip', 'operator' => 'equals', 'value' => '198.51.100.7']], 'action' => 'block', 'priority' => 1, 'enabled' => true, 'fingerprint' => str_repeat('b', 64), 'mode' => 'enforce']);

        $report = $this->actingAs($user)->getJson('/api/investigate?q=198.51.100.7')->assertOk()
            ->assertJsonPath('data.subject.value', '198.51.100.0/24')->assertJsonPath('data.subject.widened_from', '198.51.100.7')
            ->assertJsonPath('data.reputation', null)->json('data');

        foreach ($this->queries as $query) {
            $this->assertSame('['.$mine->id.']', $query['query']['param_domain_ids']);
            $this->assertArrayNotHasKey('param_subject_address', $query['query']);
            $this->assertSame('198.51.100.', $query['query']['param_subject_start']);
        }
        $this->assertSame([$mine->name], array_column($report['ip_lists']['items'], 'domain'));
        $this->assertSame([$mine->name], array_column($report['rules']['items'], 'domain'));
        $this->assertStringNotContainsString($other->name, json_encode($report));
        $this->assertStringNotContainsString('secret', json_encode($report));
        $this->assertSame(0, AuditLog::query()->where('action', 'investigate.address_searched')->count());

        $this->getJson('/api/investigate?q=2001:db8:abcd:1::9')->assertOk()->assertJsonPath('data.subject.value', '2001:db8:abcd::/48');
    }

    public function test_an_ipv4_network_is_found_by_its_first_numbers_and_compared_as_numbers_only_when_it_ends_inside_one(): void
    {
        $match = new \ReflectionMethod(AnalyticsStore::class, 'subjectMatch');
        $store = app(AnalyticsStore::class);

        foreach (['10.0.0.0/8' => '10.', '198.51.0.0/16' => '198.51.', '198.51.100.0/24' => '198.51.100.'] as $network => $start) {
            $this->assertSame(['startsWith(client_ip, {subject_start:String})', ['subject_start' => $start]], $match->invoke($store, Subject::parse($network)));
        }
        [$sql, $parameters] = $match->invoke($store, Subject::parse('198.51.96.0/20'));
        $this->assertStringContainsString('startsWith(client_ip, {subject_start:String}) AND ifNull(toIPv4OrNull(client_ip) BETWEEN', $sql);
        $this->assertSame(['subject_start' => '198.51.', 'subject_first' => '198.51.96.0', 'subject_last' => '198.51.111.255'], $parameters);
        [$sql, $parameters] = $match->invoke($store, Subject::parse('2001:db8:abcd::/48'));
        $this->assertStringContainsString("position(client_ip, ':') > 0", $sql);
        $this->assertArrayNotHasKey('subject_start', $parameters);
    }

    public function test_another_tenants_domain_answers_exactly_like_one_that_does_not_exist(): void
    {
        [, $user, , $other] = $this->accounts();
        $this->enable();

        foreach (['%s', 'www.%s', 'https://%s/admin'] as $form) {
            $this->queries = [];
            $theirs = $this->actingAs($user)->getJson('/api/investigate?q='.urlencode(sprintf($form, $other->name)))->assertOk()->json('data');
            $missing = $this->getJson('/api/investigate?q='.urlencode(sprintf($form, 'nobody.example.test')))->assertOk()->json('data');
            $strip = fn (array $report): string => str_replace([$other->name, 'nobody.example.test'], 'X', json_encode(array_diff_key($report, ['from' => 1, 'to' => 1])));
            $this->assertSame($strip($missing), $strip($theirs));
            $this->assertSame('none', $theirs['traffic']['state']);
            $this->assertSame([], $this->queries);
        }
    }

    public function test_a_token_limited_to_a_domain_sees_that_domain_only(): void
    {
        [$admin, , $mine] = $this->accounts();
        $this->enable();
        $token = $admin->createToken('scoped', ['read'], now()->addDay());
        $token->accessToken->domains()->attach($mine);

        $this->withToken($token->plainTextToken)->getJson('/api/investigate?q=198.51.100.7')->assertOk()->assertJsonPath('data.subject.value', '198.51.100.0/24')->assertJsonPath('data.reputation', null);
        $this->assertSame('['.$mine->id.']', $this->queries[0]['query']['param_domain_ids']);
    }

    public function test_a_searched_url_is_compared_and_never_requested(): void
    {
        [$admin] = $this->accounts();
        $this->enable();
        $server = stream_socket_server('tcp://127.0.0.1:0');
        $port = (int) substr((string) strrchr((string) stream_socket_get_name($server, false), ':'), 1);
        $domain = Domain::query()->where('name', 'mine.example.test')->sole();
        Http::preventStrayRequests();

        $this->actingAs($admin)->getJson('/api/investigate?q='.urlencode("http://127.0.0.1:{$port}/drop"))->assertOk();
        $this->getJson('/api/investigate?q='.urlencode('https://'.$domain->name.'/wp-login.php?key=secret'))->assertOk()->assertJsonPath('data.domain.name', $domain->name);

        $this->assertFalse(@stream_socket_accept($server, 0.2), 'The searched URL was connected to.');
        fclose($server);
        Http::assertSent(fn (Request $request): bool => str_starts_with($request->url(), rtrim((string) config('services.clickhouse.url'), '/')));
        Http::assertNotSent(fn (Request $request): bool => ! str_starts_with($request->url(), rtrim((string) config('services.clickhouse.url'), '/')));
        foreach ($this->queries as $query) {
            $this->assertSame(['/wp-login.php', $domain->name, (string) $domain->id], [$query['query']['param_subject_path'], $query['query']['param_subject_host'], $query['query']['param_domain_id']]);
        }
        $this->assertStringNotContainsString('secret', json_encode($this->queries));
    }

    public function test_searches_are_rate_limited_for_each_user(): void
    {
        [$admin, $user] = $this->accounts();
        $this->enable(['searches_per_minute' => 2]);

        $this->actingAs($admin)->getJson('/api/investigate?q=AS1')->assertOk();
        $this->getJson('/api/investigate?q=AS1')->assertOk();
        $this->getJson('/api/investigate?q=AS1')->assertStatus(429)->assertJsonPath('code', 'too_many_requests')->assertHeader('Retry-After');
        $this->actingAs($user)->getJson('/api/investigate?q=AS1')->assertOk();
    }

    /** The one answer that carries the totals and every asked breakdown, as ClickHouse returns it. */
    private function traffic(string $sql): string
    {
        $row = fn (string $kind, string $value, int $requests, int $blocked): string => json_encode(['kind' => $kind, 'value' => $value, 'requests' => (string) $requests, 'blocked' => (string) $blocked,
            'errors' => '0', 'sent_bytes' => '10', 'addresses' => '1', 'first_seen' => '2026-01-01 00:00:00.000', 'last_seen' => '2026-01-01 00:01:00.000']);
        $rows = [$row('', '', 3, 1)];
        if (str_contains($sql, "('client_ip',")) {
            array_push($rows, $row('client_ip', '198.51.100.7', 2, 0), $row('client_ip', '198.51.100.9', 1, 1));
        }

        return implode("\n", $rows);
    }

    private function enable(array $values = []): void
    {
        app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => true, 'searches_per_minute' => 100, ...$values]]);
    }

    /** @return array{0: User, 1: User, 2: Domain, 3: Domain} */
    private function accounts(): array
    {
        $admin = User::factory()->admin()->create();
        $user = User::factory()->create();
        $domain = fn (string $name): Domain => Domain::query()->create(['name' => $name, 'display_name' => $name, 'lifecycle_state' => DomainLifecycleState::Active, 'revision' => 1, 'nameservers_verified_at' => now()]);
        $mine = $domain('mine.example.test');
        $other = $domain('theirs.example.test');
        $mine->users()->attach($user, ['created_at' => now()]);

        return [$admin, $user, $mine, $other];
    }
}
