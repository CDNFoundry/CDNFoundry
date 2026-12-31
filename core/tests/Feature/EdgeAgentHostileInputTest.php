<?php

namespace Tests\Feature;

use App\Models\Edge;
use Closure;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

/** An edge agent that sends broken or hostile payloads gets a client error, never a server error. */
class EdgeAgentHostileInputTest extends TestCase
{
    use RefreshDatabase;

    public static Edge $edge;

    private const ROUTES = [
        ['POST', '/edge/v1/register'], ['POST', '/edge/v1/identity/renew'], ['POST', '/edge/v1/heartbeat'], ['POST', '/edge/v1/usage/reports'],
        ['POST', '/edge/v1/probes'], ['POST', '/edge/v1/config/applied'], ['POST', '/edge/v1/config/rejected'],
        ['GET', '/edge/v1/config/manifest'], ['GET', '/edge/v1/dns/changes'], ['GET', '/edge/v1/config/artifacts/abc'],
        ['GET', '/edge/v1/origin-policy'], ['GET', '/edge/v1/control-addresses'], ['GET', '/edge/v1/tasks'], ['GET', '/edge/v1/probes/targets'],
    ];

    public function test_broken_payloads_answer_with_client_errors(): void
    {
        Queue::fake();
        self::$edge = Edge::query()->create(['name' => 'hostile-agent', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now()]);
        app('router')->aliasMiddleware('edge.auth', HostileInputEdgeAuth::class);
        $this->withoutMiddleware(['throttle:edge-agent', 'throttle:edge-register']);

        $values = ['', 'x', -1, 0, PHP_INT_MAX, '99999999999999999999', 1.5e308, true, null, [], ['a' => ['b' => ['c' => []]]], array_fill(0, 50, 'x'), str_repeat('a', 20000), "\0", '💥', "' or 1=1--"];
        $fields = ['sequence', 'agent_version', 'runtime_versions', 'cells', 'noisy_domains', 'passive_origins', 'upload_scanner', 'long_rate', 'client_offenders',
            'results', 'reports', 'rejection', 'checksum', 'reason', 'status', 'result', 'certificate_request', 'name', 'token', 'bootstrap_token', 'windows', 'cursor'];
        mt_srand(11);
        $failures = [];
        foreach (self::ROUTES as [$method, $uri]) {
            for ($round = 0; $round < 25; $round++) {
                $body = [];
                foreach ((array) array_rand(array_flip($fields), mt_rand(1, 6)) as $field) {
                    $body[$field] = $values[mt_rand(0, count($values) - 1)];
                }
                $response = $method === 'GET' ? $this->getJson($uri.'?'.http_build_query($body)) : $this->json($method, $uri, $body);
                if ($response->status() >= 500) {
                    $failures[] = "{$method} {$uri} ".json_encode($body, JSON_PARTIAL_OUTPUT_ON_ERROR | JSON_INVALID_UTF8_SUBSTITUTE).' -> '.$response->status().' '.substr((string) $response->getContent(), 0, 300);
                }
            }
        }

        $this->assertSame([], array_slice($failures, 0, 15));
    }

    public function test_a_list_in_place_of_the_known_checksum_is_read_as_none(): void
    {
        self::$edge = Edge::query()->create(['name' => 'hostile-agent', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now()]);
        app('router')->aliasMiddleware('edge.auth', HostileInputEdgeAuth::class);
        foreach (['origin-policy', 'control-addresses'] as $document) {
            $this->getJson("/edge/v1/{$document}?checksum[]=x")->assertOk()->assertJsonMissingPath('unchanged');
        }
    }

    public function test_a_valid_heartbeat_with_one_broken_field_is_refused_or_accepted_but_never_fails(): void
    {
        Queue::fake();
        self::$edge = Edge::query()->create(['name' => 'hostile-heartbeat', 'country_code' => 'SG', 'continent_code' => 'AS', 'enabled' => true, 'registered_at' => now(), 'last_heartbeat_at' => now(), 'active_sequence' => 0, 'capacity' => ['listener_ready' => true]]);
        self::$edge->cells()->create(['slot' => 1, 'status' => 'unassigned']);
        app('router')->aliasMiddleware('edge.auth', HostileInputEdgeAuth::class);
        $this->withoutMiddleware(['throttle:edge-agent']);
        $entry = ['domain_id' => 1, 'hostname' => 'busy.test', 'reason_code' => 'client_rate_exceeded', 'count' => 3, 'occurred_at' => now()->timestamp, 'clients' => 2];
        $base = ['agent_version' => '1.2.0', 'listener_ready' => false, 'active_sequence' => 0, 'cells' => [['name' => 'cell-01', 'status' => 'stopped', 'capacity' => ['active_connections' => 0]]], 'noisy_domains' => [$entry]];
        $values = ['', 'x', -1, PHP_INT_MAX, '99999999999999999999', 1.5e308, true, null, [], [[]], [['a' => ['b' => []]]], array_fill(0, 3, 'x'), str_repeat('a', 20000), "\0", '💥'];
        $paths = ['agent_version', 'listener_ready', 'active_sequence', 'cells', 'cells.0.name', 'cells.0.status', 'cells.0.capacity', 'cells.0.capacity.active_connections',
            'noisy_domains', 'noisy_domains.0.domain_id', 'noisy_domains.0.hostname', 'noisy_domains.0.count', 'noisy_domains.0.occurred_at', 'noisy_domains.0.clients',
            'passive_origins', 'upload_scanner', 'long_rate', 'client_offenders', 'runtime_versions', 'gateway', 'capacity'];
        $failures = [];
        foreach ($paths as $path) {
            foreach ($values as $value) {
                $body = $base;
                data_set($body, $path, $value);
                $response = $this->postJson('/edge/v1/heartbeat', $body);
                if ($response->status() >= 500) {
                    $failures[] = "{$path}=".json_encode($value, JSON_PARTIAL_OUTPUT_ON_ERROR | JSON_INVALID_UTF8_SUBSTITUTE).' -> '.$response->status().' '.substr((string) $response->getContent(), 0, 300);
                }
            }
        }

        $this->assertSame([], array_slice($failures, 0, 15));
    }
}

class HostileInputEdgeAuth
{
    public function handle(Request $request, Closure $next): mixed
    {
        $request->attributes->set('edge', EdgeAgentHostileInputTest::$edge->refresh());

        return $next($request);
    }
}
