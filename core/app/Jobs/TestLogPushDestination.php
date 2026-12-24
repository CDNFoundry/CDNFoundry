<?php

namespace App\Jobs;

use App\Models\Domain;
use App\Models\LogPushDestination;
use App\Models\Operation;
use App\Support\LogPush\LogDatasets;
use App\Support\LogPush\LogPushSender;
use App\Support\LogPush\OtlpEncoder;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Queue\Queueable;
use Illuminate\Support\Str;
use RuntimeException;
use Throwable;

/** Sends one synthetic line to a destination and records the outcome on the operation the caller polls. The cursor and counters are untouched. */
class TestLogPushDestination implements ShouldQueue
{
    use Queueable;

    public int $tries = 1;

    public int $timeout = 60;

    public function __construct(public string $operationId)
    {
        $this->onQueue('log-push');
    }

    public function handle(LogPushSender $sender): void
    {
        $operation = Operation::query()->findOrFail($this->operationId);
        $operation->update(['status' => 'running', 'started_at' => now(), 'attempts' => $operation->attempts + 1]);
        $destination = LogPushDestination::query()->find($operation->input['destination_id'] ?? '');
        if ($destination === null) {
            $operation->update(['status' => 'failed', 'error' => 'The destination no longer exists.', 'finished_at' => now()]);

            return;
        }
        try {
            if ($destination->kind === 'otlp') {
                $row = ['event_id' => (string) Str::uuid(), 'occurred_at' => now('UTC')->format('Y-m-d H:i:s.v'), 'method' => 'TEST', 'path' => '/cdnfoundry-log-push-test'];
                $domain = (string) Domain::nameFor($destination->domain_id);
                [$signal, $body] = $destination->sample_percent === null
                    ? ['logs', OtlpEncoder::logs([$row], LogDatasets::HTTP_REQUESTS, $domain, false)]
                    : ['traces', OtlpEncoder::traces([$row + ['trace_id' => bin2hex(random_bytes(16)), 'request_id' => bin2hex(random_bytes(16)), 'hostname' => $domain, 'status' => 200,
                        'trace_start_ms' => now()->getTimestampMs(), 'request_time_ms' => 1, 'client_ip' => '']], $domain, false)];
                $result = $sender->otlp($destination, $signal, $body);
                if ($result['rejected'] > 0) {
                    throw new RuntimeException('The receiver rejected the test record. '.$result['message']);
                }
            } else {
                $line = json_encode(['dataset' => 'test', 'message' => 'CDNFoundry log push test', 'occurred_at' => now()->toIso8601String()])."\n";
                $sender->send($destination, 'test', $line, '00000000');
            }
            $operation->update(['status' => 'succeeded', 'result' => ['destination_id' => $destination->id, 'delivered' => true], 'error' => null, 'finished_at' => now()]);
        } catch (Throwable $exception) {
            $operation->update(['status' => 'failed', 'error' => mb_substr($exception->getMessage(), 0, 500), 'finished_at' => now()]);
        }
    }
}
