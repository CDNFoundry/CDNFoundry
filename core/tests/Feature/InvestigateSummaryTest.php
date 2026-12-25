<?php

namespace Tests\Feature;

use App\Enums\DomainLifecycleState;
use App\Filament\Shared\Widgets\InvestigateSummary;
use App\Models\Domain;
use App\Models\User;
use App\Support\Investigate\RefusalSummary;
use App\Support\PlatformSettings;
use App\Support\ThreatLists\ThreatLists;
use Carbon\CarbonImmutable;
use Filament\Facades\Filament;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Livewire\Livewire;
use Symfony\Component\HttpKernel\Exception\HttpException;
use Tests\TestCase;

/** The summary the Investigate page opens with: whose data it reads, how it is masked and kept, and what it says without data. */
class InvestigateSummaryTest extends TestCase
{
    use RefreshDatabase;

    /** @var list<array{sql: string, query: array<string, mixed>}> */
    private array $queries = [];

    /** @var array<string, string> the answer to a query that holds the key */
    private array $answers = [];

    protected function setUp(): void
    {
        parent::setUp();
        Queue::fake();
        $this->travelTo(CarbonImmutable::parse('2026-03-10 10:15:00', 'UTC'));
        app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => true, 'searches_per_minute' => 1]]);
        $this->answers = [
            'AS outcome' => '{"outcome":"passed","shown":"1000","earlier":"900","partial":"400"}'."\n".'{"outcome":"blocked","shown":"90","earlier":"30","partial":"0"}'."\n".'{"outcome":"challenged","shown":"10","earlier":"0","partial":"40"}',
            'AS is_challenge' => '{"kind":"asn","value":"64500","blocked":"70","challenged":"3","owner":"1"}',
        ];
        Http::fake(function (Request $request) {
            parse_str((string) parse_url($request->url(), PHP_URL_QUERY), $query);
            $this->queries[] = ['sql' => $request->body(), 'query' => $query];
            foreach ($this->answers as $marker => $answer) {
                if (str_contains($request->body(), $marker)) {
                    return $answer === 'refused' ? Http::response('Code: 158. DB::Exception', 500) : Http::response($answer);
                }
            }

            return Http::response('');
        });
    }

    public function test_the_totals_compare_the_same_clock_hours_of_both_days(): void
    {
        [$admin] = $this->accounts();

        $totals = $this->summary($admin)['totals'];

        // A quarter of the running hour has passed, so a quarter of that hour counts for the day before.
        $this->assertSame(['now' => 1100, 'before' => 900 + 100 + 30 + 10], $totals['requests']);
        $this->assertSame(['now' => 90, 'before' => 30], $totals['blocked']);
        $this->assertSame(['now' => 10, 'before' => 10], $totals['challenged']);
        $query = $this->sent('AS outcome');
        $this->assertStringContainsString('cdnf.edge_usage_hourly', $query['sql']);
        $this->assertStringContainsString('cdnf.refused_hourly', $query['sql']);
        $this->assertSame(['2026-03-08 10:00:00.000000', '2026-03-09 10:00:00.000000', '2026-03-10 11:00:00.000000'], [$query['query']['param_day_before'], $query['query']['param_from'], $query['query']['param_to']]);
    }

    public function test_an_administrator_reads_the_platform_and_a_domain_user_only_assigned_domains(): void
    {
        [$admin, $user, $mine, $other] = $this->accounts();

        $this->summary($admin);
        $this->assertCount(2, $this->queries);
        foreach ($this->queries as $query) {
            $this->assertStringContainsString('WHERE 1 AND', $query['sql']);
        }

        $this->queries = [];
        $this->summary($user);
        $this->assertCount(2, $this->queries);
        foreach ($this->queries as $query) {
            $this->assertStringContainsString('domain_id IN {domain_ids:Array(UInt64)}', $query['sql']);
            $this->assertSame("[{$mine->id}]", $query['query']['param_domain_ids']);
        }
    }

    public function test_addresses_are_masked_in_the_query_and_in_the_answer_for_every_viewer(): void
    {
        [$admin, $user] = $this->accounts();
        $this->answers['AS is_challenge'] = '{"kind":"network","value":"198.51.100.0","blocked":"40","challenged":"1","owner":"1"}'."\n".'{"kind":"network","value":"2001:db8:4f::1c","blocked":"9","challenged":"0","owner":"1"}';

        foreach ([$admin, $user] as $viewer) {
            $this->assertSame(['198.51.100.0/24', '2001:db8:4f::/48'], array_column($this->summary($viewer)['networks']['items'], 'value'));
        }
        $query = $this->sent('AS is_challenge');
        $this->assertSame(['24', '48'], [$query['query']['param_bits4'], $query['query']['param_bits6']]);
    }

    public function test_an_answer_is_kept_for_a_minute_and_never_outlives_the_right_to_see_a_domain(): void
    {
        [, $user, $mine, $other] = $this->accounts();
        $other->users()->attach($user, ['created_at' => now()]);

        $this->summary($user);
        $this->summary($user);
        $this->assertCount(2, $this->queries);

        $other->users()->detach($user);
        $this->summary($user->fresh());
        $this->assertCount(4, $this->queries);
        $this->assertSame("[{$mine->id}]", $this->queries[3]['query']['param_domain_ids']);

        $this->travel(61)->seconds();
        $this->summary($user);
        $this->assertCount(6, $this->queries);
    }

    public function test_opening_the_page_does_not_use_up_the_searches_of_a_user(): void
    {
        [$admin] = $this->accounts();

        foreach (range(1, 3) as $ignored) {
            $this->summary($admin);
        }

        $this->actingAs($admin)->getJson('/api/investigate?q=AS1')->assertOk();
    }

    public function test_rules_and_protections_are_named_and_a_rule_opens_its_domain(): void
    {
        [$admin, , $mine] = $this->accounts();
        $rule = $mine->securityRules()->create(['name' => 'Block old login path', 'conditions' => [['field' => 'path', 'operator' => 'equals', 'value' => '/login']], 'action' => 'block', 'priority' => 100, 'enabled' => true, 'fingerprint' => str_repeat('a', 64)]);
        $row = fn (string $value, int $blocked, int $domain = 0): string => json_encode(['kind' => 'rule', 'value' => $value, 'blocked' => (string) $blocked, 'challenged' => '0', 'owner' => (string) $domain]);
        $this->answers['AS is_challenge'] = implode("\n", [$row('waf', 50), $row("r{$rule->id}", 40, $mine->id), $row('rate_limit', 30), $row('r999', 20, $mine->id), $row('body_too_large', 10)]);

        $rules = $this->summary($admin)['rules']['items'];

        $this->assertSame(['Managed WAF', 'Block old login path', 'Rate limit', 'A rule that no longer exists', 'Body too large'], array_column($rules, 'label'));
        $this->assertSame([null, $mine->id, null, null, null], array_column($rules, 'domain_id'));

        $this->panel('admin', $admin)->assertSee('Block old login path')->assertSee("/admin/domains/{$mine->id}?relation=firewall", false);
    }

    public function test_a_network_on_a_public_list_is_marked(): void
    {
        [$admin] = $this->accounts();
        $this->answers['AS is_challenge'] = '{"kind":"network","value":"198.51.100.0","blocked":"40","challenged":"1","owner":"1"}'."\n".'{"kind":"network","value":"203.0.113.0","blocked":"9","challenged":"0","owner":"1"}';
        app(PlatformSettings::class)->row('threat_lists')->update(['values' => ['spamhaus_drop' => true, 'stale_after_hours' => 72]]);
        DB::table('threat_list_sources')->insert(['source' => 'spamhaus_drop', 'version' => 1, 'entry_count' => 1, 'succeeded_at' => now(), 'checked_at' => now()]);
        DB::table('threat_list_entries')->insert(['source' => 'spamhaus_drop', 'version' => 1, 'lookup_key' => str_repeat('a', 64), 'value' => '198.51.100.0/24',
            'range_first' => ThreatLists::number('198.51.100.0'), 'range_last' => ThreatLists::number('198.51.100.255')]);

        $networks = $this->summary($admin)['networks']['items'];

        $this->assertCount(1, $networks[0]['lists']);
        $this->assertSame([], $networks[1]['lists']);
    }

    public function test_a_quiet_day_shows_its_totals_and_three_examples_and_ranks_nothing(): void
    {
        [, $user] = $this->accounts();
        $this->answers['AS outcome'] = '{"outcome":"passed","shown":"1200","earlier":"1000","partial":"0"}';

        $this->panel('app', $user)->assertSee('Nothing was blocked or challenged')->assertSee('1,200')->assertSee('20% more than the day before')
            ->assertSee('/app/investigate?q=mine.example.test', false)->assertSee('/app/investigate?q=AS64500', false)->assertDontSee('Select a value');
        $this->assertCount(1, $this->queries);
    }

    public function test_a_user_without_a_domain_reads_nothing(): void
    {
        $this->panel('app', User::factory()->create())->assertSee('No domain is assigned to you');
        $this->assertSame([], $this->queries);
    }

    public function test_tables_that_fail_leave_the_totals_and_are_tried_again_sooner(): void
    {
        [$admin] = $this->accounts();
        $this->answers['AS is_challenge'] = 'refused';

        $this->panel('admin', $admin)->assertSee('Client network: unavailable')->assertSee('Hostname: unavailable')->assertSee('AS number: unavailable')->assertSee('3.0 times the day before');
        $this->travel(16)->seconds();
        $this->summary($admin);
        $this->assertCount(4, $this->queries);
    }

    public function test_the_change_is_said_in_words(): void
    {
        foreach ([[106, 100, '6% more than the day before'], [96, 100, '4% fewer than the day before'], [310, 100, '3.1 times the day before'], [2500, 100, '25 times the day before'],
            [100, 100, 'About the same as the day before'], [5, 0, 'None the day before'], [0, 0, null]] as [$now, $before, $words]) {
            $this->assertSame($words, InvestigateSummary::change(['now' => $now, 'before' => $before]));
        }
    }

    public function test_it_is_refused_while_the_page_is_off(): void
    {
        [$admin] = $this->accounts();
        app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => false]]);

        $this->assertFalse(InvestigateSummary::canView());
        $this->expectException(HttpException::class);
        $this->summary($admin);
    }

    private function panel(string $panel, User $user)
    {
        Filament::setCurrentPanel(Filament::getPanel($panel));
        $this->actingAs($user);

        return Livewire::withoutLazyLoading()->test(InvestigateSummary::class, ['page' => url("/{$panel}/investigate")])->assertOk();
    }

    private function summary(User $user): array
    {
        return app(RefusalSummary::class)->for($user);
    }

    /** @return array{sql: string, query: array<string, mixed>} */
    private function sent(string $marker): array
    {
        return collect($this->queries)->first(fn (array $query): bool => str_contains($query['sql'], $marker));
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
