<?php

namespace App\Support\Internet;

use Illuminate\Http\Client\Response;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use Throwable;

/**
 * Asks a public service one question, from a queue worker: HTTPS, a time limit, a size limit and a platform-wide number of
 * questions a day. Only the question itself leaves the platform. The host is always one named in the code, or a registry named
 * by IANA's list.
 */
class PublicSource
{
    private const MAXIMUM_BYTES = 4_000_000;

    private const SECONDS = 10;

    /**
     * @return array<mixed>|null null when the service says that it holds nothing about it
     *
     * @throws PublicSourceException
     */
    public function json(string $url): ?array
    {
        $this->count();
        try {
            $response = $this->get($url);
            // A registry that handed a number over names the new holder. It is followed once, and only to another known registry.
            if (in_array($response->status(), [301, 302, 303, 307, 308], true) && in_array(parse_url($response->header('Location'), PHP_URL_HOST), Registry::HOSTS, true) && str_starts_with($response->header('Location'), 'https://')) {
                $response = $this->get($response->header('Location'));
            }
            if ($response->status() === 404) {
                return null;
            }
            if ($response->status() !== 200) {
                throw new PublicSourceException('refused');
            }
            $stream = $response->toPsrResponse()->getBody();
            $body = '';
            $deadline = hrtime(true) + self::SECONDS * 1_000_000_000;
            while (! $stream->eof()) {
                $body .= $stream->read(65536);
                if (strlen($body) > self::MAXIMUM_BYTES) {
                    throw new PublicSourceException('too_large');
                }
                if (hrtime(true) > $deadline) {
                    throw new PublicSourceException('unreachable');
                }
            }
        } catch (PublicSourceException $exception) {
            throw $exception;
        } catch (Throwable) {
            throw new PublicSourceException('unreachable');
        }
        $data = json_decode($body, true, 64);
        if (! is_array($data)) {
            throw new PublicSourceException('not_readable');
        }

        return $data;
    }

    private function get(string $url): Response
    {
        return Http::connectTimeout(5)->timeout(self::SECONDS)->withoutRedirecting()->withOptions(['stream' => true])->withHeaders(['User-Agent' => 'CDNFoundry', 'Accept' => 'application/rdap+json, application/json'])->get($url);
    }

    public static function asked(): int
    {
        return (int) Cache::get(self::key(), 0);
    }

    private function count(): void
    {
        Cache::add(self::key(), 0, now()->addDays(2));
        if (Cache::increment(self::key()) > InternetIntelligence::setting('public_questions_per_day')) {
            Cache::decrement(self::key());
            throw new PublicSourceException('limit_reached');
        }
    }

    private static function key(): string
    {
        return 'internet-public-questions:'.now('UTC')->format('Y-m-d');
    }
}
