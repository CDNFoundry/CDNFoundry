<?php

namespace Tests\Feature;

use App\Jobs\PushDomainLogs;
use App\Jobs\TestLogPushDestination;
use App\Models\Domain;
use App\Models\LogPushDestination;
use App\Models\Operation;
use App\Models\SystemSetting;
use App\Models\User;
use App\Support\LogPush\LogPushSender;
use App\Support\LogPush\LogRowReader;
use App\Support\PlatformSettings;
use Carbon\CarbonImmutable;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Http\Client\Factory;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Tests\TestCase;

class LogPushOtlpTest extends TestCase
{
    use RefreshDatabase;

    private const OTLP = ['kind' => 'otlp', 'name' => 'Collector', 'datasets' => ['http_requests'], 'url' => 'https://93.184.216.34:4318',
        'headers' => [['name' => 'X-Api-Key', 'value' => 'key-value-1234567890']]];

    private function setting(array $values): void
    {
        $row = SystemSetting::query()->findOrFail('log_push');
        $row->update(['values' => [...$row->values, ...$values]]);
        app()->forgetInstance(PlatformSettings::class);
    }

    private function domain(): Domain
    {
        $user = User::factory()->create();
        $domain = Domain::query()->create(['name' => 'otlp.example', 'display_name' => 'otlp.example', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
        $domain->users()->attach($user->id);
        $this->actingAs($user);

        return $domain;
    }

    private function destination(Domain $domain): LogPushDestination
    {
        $this->setting(['domain_user_log_push' => true, 'otlp_export' => true]);
        $id = $this->postJson("/api/domains/{$domain->id}/log-push", self::OTLP)->assertCreated()->json('data.id');

        return LogPushDestination::query()->findOrFail($id);
    }

    private function push(LogPushDestination $destination, int $rows = 2): LogPushDestination
    {
        $store = new class($rows) extends LogRowReader
        {
            public function __construct(private int $rows) {}

            public function after(string $dataset, int $domainId, string $afterAt, string $afterId, CarbonImmutable $mark, int $limit): array
            {
                [$rows, $this->rows] = [$this->rows, 0];

                return array_map(fn (int $i): array => ['event_id' => "00000000-0000-0000-0000-00000000000{$i}", 'occurred_at' => "2026-12-24 10:00:0{$i}.250",
                    'request_id' => "r{$i}", 'hostname' => 'www.otlp.example', 'method' => 'GET', 'path' => '/a', 'status' => '200', 'bytes_sent' => '512',
                    'client_ip' => '203.0.113.77', 'referrer' => ''], $rows > 0 ? range(1, $rows) : []);
            }

            public function late(string $dataset, int $domainId, array $window, string $afterAt, string $afterId, int $limit): array
            {
                return [];
            }

            public function missedLate(string $dataset, int $domainId, array $window, ?string $afterAt, ?string $afterId): int
            {
                return 0;
            }
        };
        (new PushDomainLogs($destination->id))->handle($store, new LogPushSender, app(PlatformSettings::class));

        return $destination->refresh();
    }

    public function test_it_is_off_by_default_and_needs_both_switches(): void
    {
        $domain = $this->domain();
        $this->setting(['domain_user_log_push' => true]);
        $this->assertFalse(app(PlatformSettings::class)->get('log_push', 'otlp_export'));
        $this->postJson("/api/domains/{$domain->id}/log-push", self::OTLP)->assertForbidden();
        $destination = $this->destination($domain);
        $this->setting(['otlp_export' => false]);
        Http::fake();
        $this->assertSame(0, $this->push($destination)->rows_pushed);
        $this->postJson("/api/domains/{$domain->id}/log-push/{$destination->id}/test")->assertForbidden();
        Http::assertNothingSent();
    }

    public function test_headers_are_bounded_checked_encrypted_and_never_returned(): void
    {
        $domain = $this->domain();
        $this->setting(['domain_user_log_push' => true, 'otlp_export' => true, 'max_destinations_per_domain' => 5]);
        $url = "/api/domains/{$domain->id}/log-push";
        $eleven = array_map(fn (int $i): array => ['name' => "x-h{$i}", 'value' => 'v'], range(1, 11));
        $this->postJson($url, [...self::OTLP, 'headers' => $eleven])->assertUnprocessable()->assertJsonValidationErrors('headers');
        foreach ([['name' => 'Host', 'value' => 'a'], ['name' => 'Content-Type', 'value' => 'a'], ['name' => 'Proxy-Authorization', 'value' => 'a'], ['name' => 'bad name', 'value' => 'a'],
            ['name' => 'x-a', 'value' => "a\r\nHost: b"], ['name' => 'x-a', 'value' => ''], ['name' => "x-a\nb", 'value' => 'a']] as $header) {
            $this->postJson($url, [...self::OTLP, 'headers' => [$header]])->assertUnprocessable()->assertJsonValidationErrors('headers');
        }
        $this->postJson($url, [...self::OTLP, 'headers' => [['name' => 'x-a', 'value' => '1'], ['name' => 'X-A', 'value' => '2']]])->assertUnprocessable();
        foreach (['http://93.184.216.34:4318', 'https://127.0.0.1:4318', 'https://[::1]:4318', 'https://93.184.216.34/?key=1'] as $endpoint) {
            $this->postJson($url, [...self::OTLP, 'url' => $endpoint])->assertUnprocessable()->assertJsonValidationErrors('url');
        }
        $created = $this->postJson($url, self::OTLP)->assertCreated()->assertJsonPath('data.destination', 'OTLP to 93.184.216.34');
        foreach ([$created->getContent(), $this->getJson($url)->getContent(), LogPushDestination::query()->firstOrFail()->secret_ciphertext] as $seen) {
            $this->assertStringNotContainsString('key-value-1234567890', $seen);
            $this->assertStringNotContainsStringIgnoringCase('x-api-key', $seen);
        }
        $this->assertSame('https://93.184.216.34:4318/v1/logs', LogPushDestination::query()->firstOrFail()->secrets()['url']);
    }

    public function test_a_batch_is_sent_as_otlp_json_with_the_headers(): void
    {
        $destination = $this->destination($this->domain());
        $destination->update(['truncate_client_ip' => true]);
        Http::fake(['*' => Http::response('{"partialSuccess":{}}')]);
        $destination = $this->push($destination);
        $this->assertSame(2, $destination->rows_pushed);
        $this->assertSame(0, $destination->rejected_rows);
        $this->assertNull($destination->last_error);
        Http::assertSent(function (Request $request): bool {
            $body = json_decode($request->body(), true);
            $record = $body['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0];
            $attributes = array_column($record['attributes'], 'value', 'key');

            return $request->url() === 'https://93.184.216.34:4318/v1/logs' && $request->hasHeader('X-Api-Key', 'key-value-1234567890') && $request->hasHeader('Content-Type', 'application/json')
                && $record['timeUnixNano'] === '1798106401250000000' && $record['severityNumber'] === 9 && $record['body']['stringValue'] === 'GET /a 200'
                && $attributes['status'] === ['intValue' => '200'] && $attributes['client_ip'] === ['stringValue' => '203.0.113.0']
                && ! isset($attributes['referrer']) && ! isset($record['traceId']);
        });
    }

    public function test_partial_success_is_counted_and_not_sent_again(): void
    {
        $destination = $this->destination($this->domain());
        Http::fake(['*' => Http::response('{"partialSuccess":{"rejectedLogRecords":"1","errorMessage":"too old, key-value-1234567890"}}')]);
        $destination = $this->push($destination);
        $this->assertSame([1, 1, 0], [$destination->rows_pushed, $destination->rejected_rows, $destination->consecutive_failures]);
        $this->assertSame('The receiver rejected 1 rows: too old, ***', $destination->last_error);
        $this->assertSame('00000000-0000-0000-0000-000000000002', $destination->cursors['http_requests']['id']);
        $this->assertNotNull($destination->last_gap_at);
    }

    public function test_a_retryable_answer_keeps_the_rows_and_honours_retry_after(): void
    {
        $destination = $this->destination($this->domain());
        foreach ([408, 429, 502, 503, 504] as $status) {
            Http::swap(new Factory);
            Http::fake(['*' => Http::response('{"message":"busy"}', $status, ['Retry-After' => '900'])]);
            $destination->forceFill(['consecutive_failures' => 0, 'cursors' => []])->save();
            $destination = $this->push($destination);
            $this->assertSame([0, 0, 1], [$destination->rows_pushed, $destination->rejected_rows, $destination->consecutive_failures], (string) $status);
            $this->assertArrayNotHasKey('id', array_filter($destination->cursors['http_requests'], fn (string $v): bool => str_ends_with($v, '2')));
            $this->assertEqualsWithDelta(900, now()->diffInSeconds($destination->next_run_at), 5);
        }
    }

    public function test_an_answer_that_forbids_a_retry_drops_the_batch_and_backs_off(): void
    {
        $destination = $this->destination($this->domain());
        Http::fake(['*' => Http::response('{"message":"unknown key key-value-1234567890"}', 401)]);
        $destination = $this->push($destination);
        $this->assertSame([0, 2, 1], [$destination->rows_pushed, $destination->rejected_rows, $destination->consecutive_failures]);
        $this->assertSame('The receiver answered HTTP 401: unknown key ***', $destination->last_error);
        $this->assertSame('00000000-0000-0000-0000-000000000002', $destination->cursors['http_requests']['id']);
        $this->assertNotNull($destination->next_run_at);
    }

    public function test_the_test_message_is_one_otlp_record(): void
    {
        $destination = $this->destination($this->domain());
        Http::fake(['*' => Http::response('{}')]);
        $operation = Operation::query()->create(['domain_id' => $destination->domain_id, 'type' => 'log_push.test', 'status' => 'pending', 'input' => ['destination_id' => $destination->id]]);
        (new TestLogPushDestination($operation->id))->handle(new LogPushSender);
        $this->assertSame('succeeded', $operation->refresh()->status);
        Http::assertSent(fn (Request $request): bool => count(json_decode($request->body(), true)['resourceLogs'][0]['scopeLogs'][0]['logRecords']) === 1);
    }
}
