<?php

namespace Tests\Feature;

use App\Actions\CompileDomainSnapshot;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use App\Models\LogPushDestination;
use App\Models\SystemSetting;
use App\Models\User;
use App\Support\LogPush\OtlpEncoder;
use App\Support\LogPush\TraceExport;
use App\Support\PlatformSettings;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Queue;
use Tests\TestCase;

class LogPushTraceTest extends TestCase
{
    use RefreshDatabase;

    private const TRACES = ['kind' => 'otlp', 'name' => 'Traces', 'signal' => 'traces', 'url' => 'https://93.184.216.34:4318'];

    private function setting(string $group, array $values): void
    {
        $row = SystemSetting::query()->findOrFail($group);
        $row->update(['values' => [...$row->values, ...$values]]);
        app()->forgetInstance(PlatformSettings::class);
    }

    private function domain(): Domain
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'trace.example', 'display_name' => 'trace.example', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user->id);
        $this->actingAs($user);
        $this->setting('log_push', ['domain_user_log_push' => true, 'otlp_export' => true]);

        return $domain;
    }

    /** @return array<string, mixed> */
    private function snapshot(Domain $domain): array
    {
        return CompileDomainSnapshot::execute($domain->refresh(), $domain->revision, null, [], collect());
    }

    public function test_traces_are_off_by_default_and_a_domain_without_them_has_an_unchanged_snapshot(): void
    {
        $domain = $this->domain();
        $before = $this->snapshot($domain);
        $this->assertArrayNotHasKey('tracing', $before);
        $this->assertFalse(app(PlatformSettings::class)->get('tracing', 'enabled'));
        $this->postJson("/api/domains/{$domain->id}/log-push", self::TRACES)->assertForbidden();
    }

    public function test_a_traces_destination_changes_the_edges_and_removing_it_stops_tracing(): void
    {
        Queue::fake();
        $domain = $this->domain();
        $this->setting('tracing', ['enabled' => true]);
        $url = "/api/domains/{$domain->id}/log-push";
        $this->postJson($url, [...self::TRACES, 'sample_percent' => 11])->assertUnprocessable()->assertJsonValidationErrors('sample_percent');
        $id = $this->postJson($url, self::TRACES)->assertCreated()->assertJsonPath('data.sample_percent', 1)->assertJsonPath('data.datasets', ['traces'])->json('data.id');
        $this->assertSame('https://93.184.216.34:4318/v1/traces', LogPushDestination::query()->findOrFail($id)->secrets()['url']);
        $this->assertSame(2, $domain->refresh()->revision);
        Queue::assertPushed(ReconcileEdgeDomain::class);
        $this->assertSame(['sample_percent' => 1, 'trust_visitor' => false], $this->snapshot($domain)['tracing']);
        $this->postJson($url, [...self::TRACES, 'name' => 'second'])->assertUnprocessable()->assertJsonValidationErrors('signal');

        $this->patchJson("{$url}/{$id}", ['status' => 'paused'])->assertOk();
        $this->assertArrayNotHasKey('tracing', $this->snapshot($domain));
        $this->patchJson("{$url}/{$id}", ['status' => 'active'])->assertOk();
        $this->setting('tracing', ['enabled' => false]);
        $this->assertArrayNotHasKey('tracing', $this->snapshot($domain));
        $this->deleteJson("{$url}/{$id}")->assertOk();
        $this->assertSame(5, $domain->refresh()->revision);
    }

    public function test_the_platform_maximum_caps_a_destination_that_asks_for_more(): void
    {
        Queue::fake();
        $domain = $this->domain();
        $this->setting('tracing', ['enabled' => true, 'max_sample_percent' => 50]);
        $this->postJson("/api/domains/{$domain->id}/log-push", [...self::TRACES, 'sample_percent' => 40, 'trust_visitor_traceparent' => true])->assertCreated();
        $this->setting('tracing', ['max_sample_percent' => 5]);
        $this->assertSame(['sample_percent' => 5, 'trust_visitor' => true], TraceExport::forDomain($domain->refresh()));
    }

    public function test_one_traced_miss_becomes_the_spans_of_the_measured_steps(): void
    {
        $row = ['trace_id' => str_repeat('a', 32), 'request_id' => str_repeat('b', 32), 'parent_span_id' => '', 'trace_start_ms' => '1798106400000', 'request_time_ms' => 120,
            'edge_ttfb_ms' => 100, 'upstream_header_ms' => 90, 'origin_connect_ms' => 30, 'waf_processing_us' => 2000, 'method' => 'GET', 'path' => '/a', 'hostname' => 'www.trace.example',
            'status' => 502, 'cache_status' => 'MISS', 'client_ip' => '2001:db8:1:2::9', 'user_agent' => 'ua', 'server_protocol' => 'HTTP/2.0', 'scheme' => 'https'];
        $spans = json_decode(OtlpEncoder::traces([$row], 'trace.example', true), true)['resourceSpans'][0]['scopeSpans'][0]['spans'];
        $named = array_column($spans, null, 'name');
        $this->assertSame(['GET', 'security', 'cache', 'origin', 'origin.connect', 'origin.response'], array_keys($named));
        [$root, $origin] = OtlpEncoder::spanIds(str_repeat('b', 32));
        $this->assertSame($root, $named['GET']['spanId']);
        $this->assertSame([2, 3], [$named['GET']['kind'], $named['origin']['kind']]);
        $this->assertArrayNotHasKey('parentSpanId', $named['GET']);
        $this->assertSame(['code' => 2], $named['GET']['status']);
        $this->assertSame($origin, $named['origin']['spanId']);
        $this->assertSame($named['cache']['spanId'], $named['origin']['parentSpanId']);
        $this->assertSame(['1798106400010000000', '1798106400100000000'], [$named['origin']['startTimeUnixNano'], $named['origin']['endTimeUnixNano']]);
        $this->assertSame('1798106400040000000', $named['origin.connect']['endTimeUnixNano']);
        $this->assertSame('2001:db8:1::', array_column($named['GET']['attributes'], 'value', 'key')['client.address']['stringValue']);

        $hit = json_decode(OtlpEncoder::traces([[...$row, 'cache_status' => 'HIT', 'upstream_header_ms' => null, 'origin_connect_ms' => null, 'waf_processing_us' => 0, 'status' => 200]], 'trace.example', false), true);
        $this->assertSame(['GET', 'cache'], array_column($hit['resourceSpans'][0]['scopeSpans'][0]['spans'], 'name'));
    }
}
