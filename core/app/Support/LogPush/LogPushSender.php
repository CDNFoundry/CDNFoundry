<?php

namespace App\Support\LogPush;

use App\Models\Domain;
use App\Models\LogPushDestination;
use App\Support\Notifications\OutboundDestination;
use GuzzleHttp\Psr7\FnStream;
use GuzzleHttp\Psr7\Utils;
use Illuminate\Http\Client\PendingRequest;
use Illuminate\Http\Client\Response;
use Illuminate\Support\Facades\Http;
use RuntimeException;

/**
 * Delivers one plain batch: NDJSON to HTTPS and S3, OTLP JSON to an OpenTelemetry receiver. Every connection resolves the destination again, refuses an unsafe address, and connects only to
 * the address that passed, so a changed DNS answer cannot redirect a push to an internal service.
 */
final class LogPushSender
{
    /** The status codes the OTLP specification allows a client to retry. */
    private const RETRYABLE = [408, 429, 502, 503, 504];

    private const ANSWER_BYTES = 65536;

    /** @return int bytes sent */
    public function send(LogPushDestination $destination, string $dataset, string $body, string $firstEventId): int
    {
        $secrets = $destination->secrets();

        return $destination->kind === 's3'
            ? $this->s3($secrets, $destination, $dataset, $body, $firstEventId)
            : $this->https($secrets, $dataset, $body);
    }

    /**
     * One OTLP/HTTP export request. A 200 answer may still reject a part of the records (partial success), which is not retried.
     *
     * @return array{bytes: int, rejected: int, message: ?string}
     *
     * @throws OtlpFailure
     */
    public function otlp(LogPushDestination $destination, string $signal, string $body): array
    {
        $secrets = $destination->secrets();
        $target = OutboundDestination::webhookTarget($secrets['url']);
        if (! str_starts_with(strtolower($secrets['url']), 'https://')) {
            throw new RuntimeException('The destination must use https://.');
        }
        $headers = $secrets['headers'] ?? [];
        $answer = Utils::streamFor('');
        // The answer is the receiver's own data, so only its first part is kept.
        $bounded = FnStream::decorate($answer, ['write' => function (string $data) use ($answer): int {
            if ($answer->getSize() < self::ANSWER_BYTES) {
                $answer->write(substr($data, 0, self::ANSWER_BYTES - $answer->getSize()));
            }

            return strlen($data);
        }]);
        $response = $this->pinned($this->client()->withOptions(['sink' => $bounded])->withBody($body, 'application/json')->withHeaders($headers), $target)->post($target['url']);
        $json = json_decode(substr($response->body(), 0, self::ANSWER_BYTES), true, 16);
        $json = is_array($json) ? $json : [];
        if ($response->status() !== 200 && $response->status() !== 204) {
            throw $this->refusal($response, self::redact((string) ($json['message'] ?? ''), $headers));
        }
        $partial = is_array($json['partialSuccess'] ?? null) ? $json['partialSuccess'] : [];
        $rejected = max(0, (int) ($partial[$signal === 'traces' ? 'rejectedSpans' : 'rejectedLogRecords'] ?? 0));

        return ['bytes' => strlen($body), 'rejected' => $rejected, 'message' => $rejected > 0 ? self::redact((string) ($partial['errorMessage'] ?? ''), $headers) : null];
    }

    private function refusal(Response $response, string $message): OtlpFailure
    {
        $status = $response->status();
        $text = 'The receiver answered HTTP '.$status.($message === '' ? '.' : ': '.$message);
        // Only an error answer may drop rows. A redirect or an unexpected 2xx keeps them until the address is right.
        $retryable = $status < 400 || in_array($status, self::RETRYABLE, true);
        $header = trim($response->header('Retry-After'));
        $after = ctype_digit($header) ? (int) $header : (($date = strtotime($header)) === false ? null : max(0, $date - time()));

        return new OtlpFailure($text, $retryable, $retryable ? $after : null);
    }

    /** A receiver can echo what it was sent; a header value never reaches the stored error. @param array<string, string> $headers */
    private static function redact(string $message, array $headers): string
    {
        $message = str_replace(array_values($headers), '***', mb_scrub($message));

        return mb_substr(trim((string) preg_replace('/[\x00-\x1F\x7F]+/', ' ', $message)), 0, 200);
    }

    /** @param array<string, string> $secrets */
    private function https(array $secrets, string $dataset, string $body): int
    {
        $target = OutboundDestination::webhookTarget($secrets['url']);
        if (! str_starts_with(strtolower($secrets['url']), 'https://')) {
            throw new RuntimeException('The destination must use https://.');
        }
        $headers = ['X-CDNFoundry-Dataset' => $dataset];
        if (($secrets['auth'] ?? 'hmac') === 'bearer') {
            $headers['Authorization'] = 'Bearer '.$secrets['bearer_token'];
        } else {
            $headers['X-CDNFoundry-Signature'] = 'sha256='.hash_hmac('sha256', $body, $secrets['signing_secret']);
        }
        $response = $this->pinned($this->client()->withBody($body, 'application/x-ndjson')->withHeaders($headers), $target)->post($target['url']);
        if (! $response->successful()) {
            throw new RuntimeException('The destination answered HTTP '.$response->status().'.');
        }

        return strlen($body);
    }

    /** @param array<string, string> $secrets */
    private function s3(array $secrets, LogPushDestination $destination, string $dataset, string $body, string $firstEventId): int
    {
        $target = OutboundDestination::webhookTarget($secrets['endpoint']);
        $now = gmdate('Ymd\THis\Z');
        $day = substr($now, 0, 8);
        $key = ltrim(($secrets['prefix'] !== '' ? $secrets['prefix'].'/' : '').self::domainFolder($destination).'/'.$dataset.'/'.substr($day, 0, 4).'/'.substr($day, 4, 2).'/'.substr($day, 6, 2).'/'.$now.'-'.substr($firstEventId, 0, 8).'.ndjson', '/');
        $path = '/'.$secrets['bucket'].'/'.implode('/', array_map('rawurlencode', explode('/', $key)));
        $host = parse_url($secrets['endpoint'], PHP_URL_HOST).(parse_url($secrets['endpoint'], PHP_URL_PORT) ? ':'.parse_url($secrets['endpoint'], PHP_URL_PORT) : '');
        $payloadHash = hash('sha256', $body);
        $canonical = "PUT\n{$path}\n\nhost:{$host}\nx-amz-content-sha256:{$payloadHash}\nx-amz-date:{$now}\n\nhost;x-amz-content-sha256;x-amz-date\n{$payloadHash}";
        $scope = "{$day}/{$secrets['region']}/s3/aws4_request";
        $toSign = "AWS4-HMAC-SHA256\n{$now}\n{$scope}\n".hash('sha256', $canonical);
        $signingKey = hash_hmac('sha256', 'aws4_request', hash_hmac('sha256', 's3', hash_hmac('sha256', $secrets['region'], hash_hmac('sha256', $day, 'AWS4'.$secrets['secret_key'], true), true), true), true);
        $authorization = "AWS4-HMAC-SHA256 Credential={$secrets['access_key']}/{$scope}, SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=".hash_hmac('sha256', $toSign, $signingKey);
        $request = $this->client()->withBody($body, 'application/x-ndjson')->withHeaders([
            'x-amz-content-sha256' => $payloadHash, 'x-amz-date' => $now, 'Authorization' => $authorization,
        ]);
        $url = rtrim($secrets['endpoint'], '/').$path;
        $response = $this->pinned($request, $target)->put($url);
        if (! $response->successful()) {
            throw new RuntimeException('The object store answered HTTP '.$response->status().'.');
        }

        return strlen($body);
    }

    /** One folder per domain, named by its hostname. Hostnames are validated lowercase ASCII labels, so the name is safe in an object key. */
    private static function domainFolder(LogPushDestination $destination): string
    {
        $name = Domain::nameFor($destination->domain_id);
        if (! is_string($name) || preg_match('/^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$/', $name) !== 1) {
            throw new RuntimeException('The domain name is not usable as a storage folder.');
        }

        return $name;
    }

    private function client(): PendingRequest
    {
        $request = Http::connectTimeout(5)->timeout(20)->withoutRedirecting()->withUserAgent('CDNFoundry-LogPush');
        $ca = config('services.log_push.test_ca_file');

        return is_string($ca) && $ca !== '' && ! app()->environment('production') ? $request->withOptions(['verify' => $ca]) : $request;
    }

    /** @param array{host: string, port: int, address: string, url: string} $target */
    private function pinned(PendingRequest $request, array $target): PendingRequest
    {
        if (filter_var($target['host'], FILTER_VALIDATE_IP)) {
            return $request;
        }
        $address = str_contains($target['address'], ':') ? "[{$target['address']}]" : $target['address'];

        return $request->withOptions(['curl' => [CURLOPT_RESOLVE => ["{$target['host']}:{$target['port']}:{$address}"]]]);
    }
}
