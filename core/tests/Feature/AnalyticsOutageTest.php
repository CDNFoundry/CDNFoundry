<?php

namespace Tests\Feature;

use App\Enums\DomainLifecycleState;
use App\Models\Domain;
use App\Models\User;
use App\Support\PlatformSettings;
use Filament\Facades\Filament;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Route;
use Livewire\Livewire;
use PHPUnit\Framework\Attributes\DataProvider;
use Tests\TestCase;

/**
 * The product rule: a ClickHouse outage never takes a panel down. Every screen of both panels is found from the registered
 * routes and relation managers, so a new screen is covered without being listed here.
 */
class AnalyticsOutageTest extends TestCase
{
    use RefreshDatabase;

    /** @return array<string, array{0: string}> */
    public static function outages(): array
    {
        return ['unreachable' => ['unreachable'], 'answering errors' => ['errors']];
    }

    #[DataProvider('outages')]
    public function test_every_panel_screen_loads_while_clickhouse_is_down(string $outage): void
    {
        [$admin, $user, $domain] = $this->accounts();
        $this->breakClickHouse($outage);
        // Widgets render with the page, so a failing one cannot hide behind lazy loading.
        Livewire::withoutLazyLoading();

        $visited = [];
        foreach (['admin' => $admin, 'app' => $user] as $panel => $account) {
            foreach (Route::getRoutes() as $route) {
                $name = (string) $route->getName();
                if (! str_starts_with($name, "filament.{$panel}.") || str_contains($name, '.auth.') || ! in_array('GET', $route->methods(), true)) {
                    continue;
                }
                $parameters = [];
                foreach ($route->parameterNames() as $parameter) {
                    $record = $this->record($route->getActionName(), $domain);
                    if ($parameter !== 'record' || $record === null) {
                        continue 2;
                    }
                    $parameters[$parameter] = $record->getRouteKey();
                }
                $response = $this->actingAs($account)->get(route($name, $parameters));
                $status = $response->getStatusCode();
                $this->assertLessThan(500, $status, "{$name} answered {$status} during a ClickHouse outage.");
                $visited[] = $name;
                if ($name === 'filament.app.pages.analytics') {
                    // The widgets really ran: the page says what is missing instead of leaving a placeholder.
                    $response->assertSee('Serving is not affected.');
                }
            }
        }

        foreach (['filament.admin.pages.telemetry', 'filament.admin.pages.topology', 'filament.admin.pages.admin-dashboard', 'filament.app.pages.analytics', 'filament.app.resources.domains.view'] as $name) {
            $this->assertContains($name, $visited);
        }
    }

    #[DataProvider('outages')]
    public function test_every_domain_tab_loads_while_clickhouse_is_down(string $outage): void
    {
        [$admin, $user, $domain] = $this->accounts();
        $this->breakClickHouse($outage);

        $opened = 0;
        foreach (['admin' => $admin, 'app' => $user] as $panel => $account) {
            $this->actingAs($account);
            Filament::setCurrentPanel(Filament::getPanel($panel));
            $resource = Filament::getPanel($panel)->getModelResource(Domain::class);
            $page = $resource::getPages()['view']->getPage();
            foreach ($resource::getRelations() as $manager) {
                if (! is_string($manager) || ! $manager::canViewForRecord($domain, $page)) {
                    continue;
                }
                Livewire::withoutLazyLoading()->actingAs($account)->test($manager, ['ownerRecord' => $domain, 'pageClass' => $page])->assertOk();
                $opened++;
            }
        }
        $this->assertGreaterThan(5, $opened);
    }

    #[DataProvider('outages')]
    public function test_the_investigate_page_keeps_its_search_box_and_says_that_the_summary_is_unavailable(string $outage): void
    {
        [$admin, $user] = $this->accounts();
        app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => true, 'searches_per_minute' => 100]]);
        $this->breakClickHouse($outage);
        Livewire::withoutLazyLoading();

        foreach (['admin' => $admin, 'app' => $user] as $panel => $account) {
            $this->actingAs($account)->get("/{$panel}/investigate")->assertOk()
                ->assertSee('investigate-query', false)->assertSee('Summary unavailable')->assertSee('Serving is not affected.');
        }
    }

    #[DataProvider('outages')]
    public function test_an_investigation_says_which_parts_are_unavailable(string $outage): void
    {
        [$admin, $user, $domain] = $this->accounts();
        app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => true, 'searches_per_minute' => 100]]);
        $this->breakClickHouse($outage);

        foreach (['admin' => $admin, 'app' => $user] as $panel => $account) {
            foreach (['203.0.113.9', 'AS64500', $domain->name, "https://{$domain->name}/a", '4fa1c2d9e0b34a7d'] as $value) {
                $this->actingAs($account)->get("/{$panel}/investigate?q=".urlencode($value))->assertOk()
                    ->assertSee('Traffic unavailable')->assertSee('Serving is not affected.');
            }
        }
        $this->actingAs($admin)->getJson('/api/investigate?q=203.0.113.9')->assertOk()
            ->assertJsonPath('data.traffic.state', 'unavailable')->assertJsonPath('data.requests.state', 'unavailable')
            ->assertJsonPath('data.decisions.state', 'unavailable')->assertJsonPath('data.dns.state', 'unavailable');
    }

    public function test_the_analytics_and_log_apis_answer_with_a_stable_error(): void
    {
        [$admin, $user, $domain] = $this->accounts();
        $this->breakClickHouse('errors');

        $checked = 0;
        foreach (Route::getRoutes() as $route) {
            $uri = $route->uri();
            if (! in_array('GET', $route->methods(), true) || preg_match('#^api/(admin/|domains/\{domain\}/)?(analytics|logs|security)(/|$)#', $uri) !== 1) {
                continue;
            }
            if (array_diff($route->parameterNames(), ['domain']) !== []) {
                continue;
            }
            $account = str_starts_with($uri, 'api/admin/') ? $admin : $user;
            $url = '/'.str_replace('{domain}', (string) $domain->id, $uri).(str_ends_with($uri, '/diagnosis') ? '?focus=cache' : '');
            $response = $this->actingAs($account)->getJson($url);
            $this->assertNotSame(500, $response->getStatusCode(), "{$url} answered 500 during a ClickHouse outage.");
            if ($response->getStatusCode() === 503) {
                $response->assertJsonPath('code', 'analytics_unavailable');
            }
            $checked++;
        }

        $this->assertGreaterThan(15, $checked);
    }

    private function breakClickHouse(string $outage): void
    {
        Http::fake($outage === 'errors'
            ? fn () => Http::response('Code: 241. Memory limit exceeded', 500)
            : fn () => throw new ConnectionException('Connection refused'));
    }

    private function record(string $action, Domain $domain): ?Model
    {
        $page = explode('@', $action)[0];
        if (! method_exists($page, 'getResource')) {
            return null;
        }
        $model = $page::getResource()::getModel();

        return $model === Domain::class ? $domain : $model::query()->first();
    }

    /** @return array{0: User, 1: User, 2: Domain} */
    private function accounts(): array
    {
        $admin = User::factory()->admin()->create();
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'outage.example.test', 'display_name' => 'Outage', 'lifecycle_state' => DomainLifecycleState::Active, 'revision' => 1, 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user, ['created_at' => now()]);

        return [$admin, $user, $domain];
    }
}
