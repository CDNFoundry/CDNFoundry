<?php

namespace Tests\Feature;

use App\Ai\AssistantConversations;
use App\Ai\AssistantProviderEndpoint;
use App\Ai\AssistantScope;
use App\Ai\Tools\InspectAssistantDomainTrafficByHour;
use App\Ai\Tools\InspectAssistantRequestLogs;
use App\Enums\AssistantTopic;
use App\Jobs\GenerateAssistantReply;
use App\Models\AssistantSetting;
use App\Models\Domain;
use App\Models\User;
use App\Support\AnalyticsStore;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Http\Client\Request as HttpRequest;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Queue;
use Illuminate\Support\Facades\Storage;
use Illuminate\Support\Str;
use Illuminate\Validation\ValidationException;
use Laravel\Ai\Tools\Request;
use Tests\TestCase;

class AssistantInvestigationTest extends TestCase
{
    use RefreshDatabase;

    private const INFERENCE = 'https://inference.test/v1/chat/completions';

    protected function setUp(): void
    {
        parent::setUp();
        $docs = Storage::fake('assistant-docs');
        $docs->put('guides/origins.md', "# Origins\n\nA 502 means the edge could not get a valid response from the origin.\n");
        config(['assistant.documentation_path' => $docs->path(''), 'assistant.documentation_version' => '2.9.0-fixture']);
        AssistantSetting::query()->findOrFail(AssistantSetting::ID)->forceFill([
            'provider' => 'private', 'model' => 'test-model', 'credential' => 'fixture-key', 'enabled' => true,
            'domain_enabled' => true, 'admin_enabled' => true,
            'endpoint_url' => 'https://inference.test/v1', 'endpoint_address' => '10.12.0.4',
            'endpoint_fingerprint' => AssistantProviderEndpoint::fromUrl('https://inference.test/v1', '10.12.0.4')->fingerprint(),
        ])->save();
        Queue::fake();
        Http::preventStrayRequests();
    }

    /** @return array{0: User, 1: Domain} */
    private function domainUser(): array
    {
        $actor = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'shop.example.test', 'display_name' => 'Shop', 'lifecycle_state' => 'active']);
        $domain->users()->attach($actor);
        $domain->dnsRecords()->create([
            'name' => 'shop.example.test', 'type' => 'A', 'content' => '192.0.2.1',
            'content_hash' => hash('sha256', '192.0.2.1'), 'mode' => 'proxied', 'ttl' => 60,
        ]);

        return [$actor, $domain];
    }

    /** Every analytics query answers with one row carrying a hostname, a path and a client address. */
    private function fakeAnalytics(): void
    {
        Http::fake([config('services.clickhouse.url').'*' => Http::response(json_encode([
            'hostname' => 'checkout.shop.example.test', 'path' => '/checkout/pay', 'status' => 502, 'requests' => 5, 'cache_status' => 'MISS',
            'origin_error' => 'upstream timed out talking to 198.51.100.4', 'bucket' => '2026-12-18 06:00:00',
            'requests_4xx' => 1, 'requests_5xx' => 5, 'cache_hits' => 0, 'origin_errors' => 5, 'origin_latency_sum_ms' => 900, 'origin_latency_samples' => 3,
        ]))]);
    }

    private static function toolCall(string $name, array $arguments, string $id = 'call_1'): array
    {
        return ['model' => 'test-model', 'choices' => [['finish_reason' => 'tool_calls', 'message' => ['role' => 'assistant', 'content' => '', 'tool_calls' => [[
            'id' => $id, 'type' => 'function', 'function' => ['name' => $name, 'arguments' => json_encode($arguments)],
        ]]]]]];
    }

    private static function answer(string $text): array
    {
        return ['model' => 'test-model', 'choices' => [['finish_reason' => 'stop', 'message' => ['role' => 'assistant', 'content' => $text]]]];
    }

    /** @return list<HttpRequest> */
    private static function modelCalls(): array
    {
        return collect(Http::recorded())->map(fn (array $pair): HttpRequest => $pair[0])
            ->filter(fn (HttpRequest $request): bool => $request->url() === self::INFERENCE)->values()->all();
    }

    public function test_the_model_reads_request_log_aggregates_and_answers_from_their_redacted_result(): void
    {
        [$actor, $domain] = $this->domainUser();
        $this->fakeAnalytics();
        Http::fake([self::INFERENCE => Http::sequence()
            ->push(self::toolCall('InspectAssistantRequestLogs', ['view' => 'origin', 'hours' => 2]))
            ->push(self::answer('The origin timed out on **/checkout/pay** five times in the last two hours.'))]);
        $service = app(AssistantConversations::class);
        $turn = $service->send($actor, $service->start($actor, $domain), AssistantTopic::Traffic, 'Why do some pages fail with server errors?', (string) Str::uuid());

        app()->call([new GenerateAssistantReply($turn->id), 'handle']);

        $this->assertSame('succeeded', $turn->refresh()->status, (string) $turn->error);
        $this->assertStringContainsString('/checkout/pay', (string) $turn->answer);
        $calls = self::modelCalls();
        $this->assertCount(2, $calls);
        $offered = array_column(array_column($calls[0]['tools'] ?? [], 'function'), 'name');
        $this->assertContains('InspectAssistantRequestLogs', $offered);
        $this->assertContains('InspectAssistantDomainTrafficByHour', $offered);
        $this->assertNotContains('InspectAssistantPlatformHealth', $offered);
        $second = $calls[1]->body();
        $this->assertStringContainsString('/checkout/pay', $second);
        $this->assertStringContainsString('[address]', $second);
        foreach ($calls as $call) {
            $this->assertStringNotContainsString('shop.example.test', $call->body());
            $this->assertStringNotContainsString('198.51.100.4', $call->body());
            $this->assertStringNotContainsString('192.0.2.1', $call->body());
        }
    }

    public function test_the_loop_stops_offering_tools_after_its_last_tool_step_and_never_runs_a_tool_on_the_answering_call(): void
    {
        [$actor, $domain] = $this->domainUser();
        $this->fakeAnalytics();
        Http::fake([self::INFERENCE => Http::sequence()
            ->push(self::toolCall('InspectAssistantDomainTrafficByHour', ['hours' => 3]))
            ->push(self::toolCall('InspectAssistantRequestLogs', ['view' => 'everything'], 'call_2'))
            ->push(self::toolCall('InspectAssistantRequestLogs', ['view' => 'cache'], 'call_3'))]);
        $service = app(AssistantConversations::class);
        $turn = $service->send($actor, $service->start($actor, $domain), AssistantTopic::Traffic, 'Why did errors start this morning?', (string) Str::uuid());

        app()->call([new GenerateAssistantReply($turn->id), 'handle']);

        $calls = self::modelCalls();
        $this->assertCount(GenerateAssistantReply::MAX_STEPS, $calls);
        $this->assertNotEmpty($calls[0]['tools'] ?? []);
        $this->assertNotEmpty($calls[1]['tools'] ?? []);
        $this->assertEmpty($calls[2]['tools'] ?? []);
        $this->assertStringContainsString('tool_failed', $calls[2]->body(), 'invalid arguments come back as a note, not an exception');
        $this->assertSame('failed', $turn->refresh()->status);
        $this->assertSame('assistant_unexpected_response', $turn->error);
        $this->assertNull($turn->answer);
    }

    public function test_a_model_that_times_out_is_reported_as_a_timeout(): void
    {
        [$actor, $domain] = $this->domainUser();
        $this->fakeAnalytics();
        Http::fake([self::INFERENCE => fn () => throw new ConnectionException('cURL error 28: Operation timed out after 30001 milliseconds')]);
        $service = app(AssistantConversations::class);
        $turn = $service->send($actor, $service->start($actor, $domain), AssistantTopic::Traffic, 'Why do some pages fail with server errors?', (string) Str::uuid());

        app()->call([new GenerateAssistantReply($turn->id), 'handle']);

        $this->assertSame('failed', $turn->refresh()->status);
        $this->assertSame('assistant_provider_timeout', $turn->error);
    }

    public function test_a_model_that_cannot_be_reached_is_not_reported_as_a_timeout(): void
    {
        [$actor, $domain] = $this->domainUser();
        $this->fakeAnalytics();
        Http::fake([self::INFERENCE => fn () => throw new ConnectionException('cURL error 7: Failed to connect')]);
        $service = app(AssistantConversations::class);
        $turn = $service->send($actor, $service->start($actor, $domain), AssistantTopic::Traffic, 'Why do some pages fail with server errors?', (string) Str::uuid());

        app()->call([new GenerateAssistantReply($turn->id), 'handle']);

        $this->assertSame('assistant_provider_unavailable', $turn->refresh()->error);
    }

    public function test_the_request_log_tool_returns_paths_without_hostnames_and_validates_its_arguments(): void
    {
        [$actor, $domain] = $this->domainUser();
        $this->fakeAnalytics();
        $tool = new InspectAssistantRequestLogs(AssistantScope::forPanelUser($actor, $domain), app(AnalyticsStore::class));

        $data = json_decode($tool->handle(new Request(['view' => 'traffic', 'status' => '5xx'])), true);

        $this->assertSame('available', $data['availability']);
        $this->assertNotContains('Busiest hostnames', array_column($data['tables'], 'table'));
        $paths = collect($data['tables'])->firstWhere('table', 'Most requested paths');
        $this->assertSame('/checkout/pay', $paths['rows'][0]['path']);
        $this->assertArrayNotHasKey('hostname', $paths['rows'][0]);
        Http::assertSent(fn (HttpRequest $request): bool => str_contains(urldecode($request->url().$request->body()), 'status >= 500'));

        foreach ([[], ['view' => 'origin', 'hours' => 7], ['view' => 'origin', 'domain' => 'other.example.test'], ['view' => 'traffic', 'status' => '3xx']] as $arguments) {
            try {
                $tool->handle(new Request($arguments));
                $this->fail('accepted '.json_encode($arguments));
            } catch (ValidationException) {
                $this->addToAssertionCount(1);
            }
        }
    }

    public function test_the_hourly_tool_reads_at_most_a_day_and_says_when_analytics_is_unavailable(): void
    {
        [$actor, $domain] = $this->domainUser();
        $this->fakeAnalytics();
        $tool = new InspectAssistantDomainTrafficByHour(AssistantScope::forPanelUser($actor, $domain), app(AnalyticsStore::class));

        $data = json_decode($tool->handle(new Request(['hours' => 6])), true);

        $this->assertSame('2026-12-18 06:00 UTC', $data['hours'][0]['hour']);
        $this->assertSame(5, $data['hours'][0]['responses_5xx']);
        $this->assertEqualsWithDelta(300.0, $data['hours'][0]['origin_response_average_ms'], 0.01);
        $this->expectException(ValidationException::class);
        $tool->handle(new Request(['hours' => 25]));
    }

    public function test_the_hourly_tool_reports_an_analytics_outage(): void
    {
        [$actor, $domain] = $this->domainUser();
        Http::fake([config('services.clickhouse.url').'*' => Http::response('', 503)]);
        $tool = new InspectAssistantDomainTrafficByHour(AssistantScope::forPanelUser($actor, $domain), app(AnalyticsStore::class));

        $this->assertSame('{"availability":"unavailable","reason":"analytics_unavailable"}', $tool->handle(new Request([])));
    }
}
