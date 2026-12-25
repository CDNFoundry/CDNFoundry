<?php

namespace Tests\Feature;

use App\Models\AuditLog;
use App\Models\Domain;
use App\Models\User;
use App\Octane\LimitRequestTime;
use App\Octane\ResetWorkerState;
use App\Support\Audit\AuditChain;
use App\Support\ControlPlane;
use App\Support\OriginData;
use App\Support\PlatformSettings;
use App\Support\RecordDetail;
use App\Support\UsageDatabase;
use Illuminate\Cookie\CookieValuePrefix;
use Illuminate\Foundation\Application;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Auth;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\File;
use Illuminate\Support\Facades\Route;
use Laravel\Octane\ApplicationFactory;
use Laravel\Octane\Contracts\OperationTerminated;
use Laravel\Octane\Events\RequestReceived;
use Laravel\Octane\Events\RequestTerminated;
use Laravel\Octane\OctaneServiceProvider;
use Laravel\Octane\RequestContext;
use Laravel\Octane\Testing\Fakes\FakeClient;
use Laravel\Octane\Testing\Fakes\FakeWorker;
use ReflectionProperty;
use Symfony\Component\Finder\Finder;
use Symfony\Component\HttpFoundation\Response;
use Tests\TestCase;

/**
 * Sends consecutive requests through one Octane worker, with the listeners the release configures, and asserts that
 * nothing of one request, its user or a setting reaches the next.
 */
class OctaneStateTest extends TestCase
{
    use RefreshDatabase;

    private FakeClient $client;

    private FakeWorker $worker;

    private string $sessions;

    protected function setUp(): void
    {
        parent::setUp();
        // A folder of its own: the session clean-up, which runs on some requests, reads the whole folder. Here it runs on every one.
        $this->sessions = sys_get_temp_dir().'/cdnf-octane-sessions-'.bin2hex(random_bytes(6));
        mkdir($this->sessions, 0700);
        config(['session.driver' => 'file', 'session.files' => $this->sessions, 'session.lottery' => [1, 1]]);
        $this->app->register(OctaneServiceProvider::class);
        $this->client = new FakeClient([]);
        $this->worker = new FakeWorker(new class($this->app) extends ApplicationFactory
        {
            public function __construct(private Application $application)
            {
                parent::__construct($application->basePath());
            }

            public function createApplication(array $initialInstances = []): Application
            {
                foreach ($initialInstances as $key => $value) {
                    $this->application->instance($key, $value);
                }

                return $this->application;
            }
        }, $this->client);
        $this->worker->boot();
    }

    protected function tearDown(): void
    {
        File::deleteDirectory($this->sessions);
        parent::tearDown();
    }

    public function test_php_fpm_does_not_load_the_octane_provider(): void
    {
        $this->assertSame('fpm', config('octane.application_server'));
        $this->assertContains('laravel/octane', json_decode((string) file_get_contents(base_path('composer.json')), true)['extra']['laravel']['dont-discover']);
    }

    public function test_every_listener_is_registered_for_an_event_octane_dispatches(): void
    {
        // A name that does not exist is silently never dispatched.
        foreach (array_keys(config('octane.listeners')) as $event) {
            $this->assertTrue(class_exists($event) || interface_exists($event), $event);
        }
        $this->assertContains(ResetWorkerState::class, config('octane.listeners.'.OperationTerminated::class));
        $this->assertContains(OperationTerminated::class, class_implements(RequestTerminated::class));
    }

    public function test_a_request_is_bounded_by_an_alarm_and_not_by_the_master_timer(): void
    {
        // Octane's own limit and its default task workers: one delays every stop, the other starts a worker per CPU.
        $this->assertSame(0, config('octane.max_execution_time'));
        $this->assertSame(0, config('octane.task_workers'));
        $limit = new LimitRequestTime;
        $request = Request::create('/');

        $limit->handle(new RequestReceived($this->app, $this->app, $request));
        $this->assertGreaterThan(50, pcntl_alarm(0));

        $limit->handle(new RequestReceived($this->app, $this->app, $request));
        $limit->handle(new RequestTerminated($this->app, $this->app, $request, new Response));
        $this->assertSame(0, pcntl_alarm(0));
    }

    public function test_an_api_user_never_sees_the_previous_users_domains(): void
    {
        [$first, $second] = $this->twoUsersWithDomains();
        $firstToken = $first->createToken('first')->plainTextToken;
        $secondToken = $second->createToken('second')->plainTextToken;

        $this->assertSame(['first.test'], $this->names($this->send('/api/domains', ['HTTP_AUTHORIZATION' => 'Bearer '.$firstToken])));
        $this->assertSame(['second.test'], $this->names($this->send('/api/domains', ['HTTP_AUTHORIZATION' => 'Bearer '.$secondToken])));
        $this->assertSame(['first.test'], $this->names($this->send('/api/domains', ['HTTP_AUTHORIZATION' => 'Bearer '.$firstToken])));
        // A request without credentials is nobody, whatever the worker served before.
        $this->assertSame(401, $this->send('/api/domains')->getStatusCode());
        $this->assertNull(Auth::user());
    }

    public function test_a_panel_session_never_carries_over_to_the_next_request(): void
    {
        [$first, $second] = $this->twoUsersWithDomains();
        $firstCookie = $this->sessionCookie($first);
        $secondCookie = $this->sessionCookie($second);

        $page = $this->send('/app/domains', cookies: $firstCookie)->getContent();
        $this->assertStringContainsString('first.test', $page);
        $this->assertStringNotContainsString('second.test', $page);

        $page = $this->send('/app/domains', cookies: $secondCookie)->getContent();
        $this->assertStringContainsString('second.test', $page);
        $this->assertStringNotContainsString('first.test', $page);
        $this->assertStringNotContainsString($first->email, $page);

        $this->assertSame(302, $this->send('/app/domains')->getStatusCode());
    }

    public function test_the_audit_chain_holds_across_requests_of_one_worker(): void
    {
        Route::get('/_octane/audit/{outcome}', function (string $outcome) {
            DB::transaction(function () use ($outcome): void {
                AuditLog::record(null, "test.$outcome");
                abort_if($outcome === 'refused', 409);
            });

            return response()->noContent();
        });

        foreach (['kept', 'refused', 'kept', 'refused', 'kept'] as $outcome) {
            $this->send("/_octane/audit/$outcome");
        }
        AuditChain::sealAll();

        $this->assertSame(3, AuditChain::status()['head_sequence']);
        $this->assertNull(AuditChain::verify(fromStart: true));
    }

    public function test_a_domain_user_after_an_administrator_has_no_administrator_access(): void
    {
        $admin = User::factory()->admin()->create();
        $user = User::factory()->create();

        $this->assertSame(200, $this->send('/api/admin/system/settings', ['HTTP_AUTHORIZATION' => 'Bearer '.$admin->createToken('a')->plainTextToken])->getStatusCode());
        $this->assertSame(403, $this->send('/api/admin/system/settings', ['HTTP_AUTHORIZATION' => 'Bearer '.$user->createToken('u')->plainTextToken])->getStatusCode());
        $this->assertSame(302, $this->send('/admin')->getStatusCode());
    }

    public function test_a_changed_platform_setting_is_visible_to_the_next_request(): void
    {
        Route::get('/_octane/timezone', fn () => app(PlatformSettings::class)->displayTimezone());
        $this->assertSame('UTC', $this->send('/_octane/timezone')->getContent());

        // Another worker, another node or an administrator writes the row; this worker holds nothing from before.
        DB::table('system_settings')->where('group', 'display')->update(['values' => json_encode(['timezone' => 'Asia/Singapore'])]);

        $this->assertSame('Asia/Singapore', $this->send('/_octane/timezone')->getContent());
    }

    public function test_record_names_are_read_again_for_each_request(): void
    {
        $user = User::factory()->create(['name' => 'Before']);
        Route::get('/_octane/name', fn () => (string) RecordDetail::subjectName(User::class, $user->getKey()));
        $this->assertSame('Before', $this->send('/_octane/name')->getContent());

        $user->forceFill(['name' => 'After'])->save();

        $this->assertSame('After', $this->send('/_octane/name')->getContent());
    }

    public function test_static_memos_are_released_between_requests(): void
    {
        Route::get('/_octane/state', fn () => response()->json([
            'fence' => $this->staticValue(ControlPlane::class, 'fence'),
            'resolutions' => $this->staticValue(OriginData::class, 'resolutions') === null ? null : 'held',
            'failed' => $this->staticValue(UsageDatabase::class, 'failedAt'),
            'names' => $this->staticValue(RecordDetail::class, 'names'),
        ]));
        $this->setStatic(ControlPlane::class, 'fence', ['at' => time(), 'peers_at' => time(), 'reason' => 'left over']);
        $this->setStatic(OriginData::class, 'resolutions', ['origin.test' => ['192.0.2.1']]);
        $this->setStatic(UsageDatabase::class, 'failedAt', microtime(true));
        $this->setStatic(RecordDetail::class, 'names', ['x' => 'another user']);

        $this->assertSame(['fence' => null, 'resolutions' => null, 'failed' => null, 'names' => []], json_decode($this->send('/_octane/state')->getContent(), true));
    }

    public function test_locale_and_configuration_changes_of_one_request_do_not_reach_the_next(): void
    {
        Route::get('/_octane/change', function () {
            app()->setLocale('fr');
            config(['app.name' => 'changed']);

            return 'ok';
        });
        Route::get('/_octane/read', fn () => app()->getLocale().'|'.config('app.name'));
        $expected = app()->getLocale().'|'.config('app.name');

        $this->send('/_octane/change');

        $this->assertSame($expected, $this->send('/_octane/read')->getContent());
    }

    public function test_the_client_address_is_judged_as_it_is_under_php_fpm(): void
    {
        Route::get('/_octane/ip', fn (Request $request) => $request->ip().'|'.($request->headers->has('X-CDNF-Remote-Addr') ? 'header' : 'none'));
        // Behind the gateway: the web server's client is the trusted gateway, which names the real client.
        $this->assertSame('203.0.113.9|none', $this->send('/_octane/ip', [
            'HTTP_X_CDNF_REMOTE_ADDR' => '172.20.0.5', 'HTTP_X_FORWARDED_FOR' => '203.0.113.9', 'REMOTE_ADDR' => '172.20.0.9',
        ])->getContent());
        // A direct public client cannot choose its own address.
        $this->assertSame('198.51.100.7|none', $this->send('/_octane/ip', [
            'HTTP_X_CDNF_REMOTE_ADDR' => '198.51.100.7', 'HTTP_X_FORWARDED_FOR' => '10.0.0.1', 'REMOTE_ADDR' => '172.20.0.9',
        ])->getContent());
        $this->assertSame('2001:db8::7|none', $this->send('/_octane/ip', [
            'HTTP_X_CDNF_REMOTE_ADDR' => '2001:db8::7', 'REMOTE_ADDR' => '172.20.0.9',
        ])->getContent());
    }

    public function test_server_database_connections_are_released_and_sqlite_is_kept(): void
    {
        config(['database.connections.octane_probe' => ['driver' => 'pgsql', 'host' => '192.0.2.1', 'database' => 'x', 'username' => 'x', 'password' => 'x']]);
        DB::connection('octane_probe');
        DB::connection()->getPdo();

        ResetWorkerState::connections($this->app);

        $this->assertArrayNotHasKey('octane_probe', DB::getConnections());
        $this->assertArrayHasKey(config('database.default'), DB::getConnections());
    }

    /**
     * A static property an application class writes is kept by a long-lived worker. A new one must be released by
     * ResetWorkerState, or listed here because it only holds data read from the files of the release.
     */
    public function test_every_static_memo_in_the_application_is_released_or_listed(): void
    {
        $reviewed = [
            // Released between requests by ResetWorkerState.
            'Support/ControlPlane.php:fence', 'Support/OriginData.php:resolutions', 'Support/RecordDetail.php:names', 'Support/UsageDatabase.php:failedAt',
            // Read from files of the release, the same for every request.
            'Support/ManagedWafTuning.php:catalog', 'Support/ManagedWafTuning.php:rules', 'Support/PublicSuffix.php:rules', 'Support/RulesetPins.php:pins',
            'Support/SecurityConfig.php:reasons', 'Support/SecurityConfig.php:codes', 'Support/AssistantReplyMarkup.php:converter',
            'Support/VirtualPatches.php:catalog',
            // Tests only.
            'Support/EdgeCertificateAuthority.php:testingAuthority',
        ];
        $found = [];
        foreach (Finder::create()->files()->name('*.php')->in(app_path()) as $file) {
            $source = $file->getContents();
            // Writes to a class's static property, and static variables of a function.
            preg_match_all('/(?:self|static)::\$([A-Za-z_]+)\s*(?:\[[^\]]*\]\s*)*(?:\?\?=|=(?!=))/', $source, $written);
            preg_match_all('/^\s+static\s+\$([A-Za-z_]+)\s*(?:=[^;]*)?;/m', $source, $local);
            foreach ([...$written[1], ...$local[1]] as $name) {
                $found[$file->getRelativePathname().':'.$name] = true;
            }
        }
        $this->assertSame([], array_values(array_diff(array_keys($found), $reviewed)), 'Release the new static property in ResetWorkerState or list it above.');
    }

    /** @return array{0: User, 1: User} */
    private function twoUsersWithDomains(): array
    {
        $users = [User::factory()->create(['email' => 'first@example.com']), User::factory()->create(['email' => 'second@example.com'])];
        foreach ($users as $index => $user) {
            $name = ['first.test', 'second.test'][$index];
            $domain = Domain::query()->create(['name' => $name, 'display_name' => $name]);
            $domain->users()->attach($user);
        }

        return $users;
    }

    /** @return array<string, string> */
    private function sessionCookie(User $user): array
    {
        $session = $this->app->make('session')->driver();
        $session->setId(null);
        $session->regenerate();
        $session->flush();
        $session->put(Auth::guard('web')->getName(), $user->getKey());
        $session->save();
        $name = config('session.cookie');
        $value = encrypt(CookieValuePrefix::create($name, app('encrypter')->getKey()).$session->getId(), false);

        return [$name => $value];
    }

    /** @param array<string, string> $server @param array<string, string> $cookies */
    private function send(string $uri, array $server = [], array $cookies = []): Response
    {
        $request = Request::create($uri, 'GET', [], $cookies, [], ['HTTP_HOST' => 'localhost', ...(str_starts_with($uri, '/api/') ? ['HTTP_ACCEPT' => 'application/json'] : []), ...$server]);
        $this->client->responses = [];
        $this->client->errors = [];
        $this->worker->handle($request, new RequestContext(['request' => $request]));
        $this->assertSame([], $this->client->errors);
        // The worker gives the managers the next request's sandbox; the test itself writes through the base application.
        $this->app->make('db')->setApplication($this->app);
        $this->app->make('auth')->setApplication($this->app);

        return $this->client->responses[0];
    }

    /** @return list<string> */
    private function names(Response $response): array
    {
        $this->assertSame(200, $response->getStatusCode(), (string) $response->getContent());

        return array_column(json_decode((string) $response->getContent(), true)['data'], 'name');
    }

    private function staticValue(string $class, string $property): mixed
    {
        return (new ReflectionProperty($class, $property))->getValue();
    }

    private function setStatic(string $class, string $property, mixed $value): void
    {
        (new ReflectionProperty($class, $property))->setValue(null, $value);
    }
}
