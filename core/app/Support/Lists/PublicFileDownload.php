<?php

namespace App\Support\Lists;

use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Http;
use Throwable;

/**
 * Downloads one public file whose address is fixed in configuration, for background work only: HTTPS, no redirects, a
 * time limit and a size limit, written to a temporary file as it arrives so a large file never sits in memory. Nothing
 * about the installation is sent beyond the request itself.
 */
final class PublicFileDownload
{
    private const TIMEOUT_SECONDS = 60;

    /**
     * The caller deletes the returned file.
     *
     * @return array{path: string, sha256: string, bytes: int, modified_at: ?CarbonImmutable}
     *
     * @throws PublicFileException
     */
    public static function fetch(string $url, int $maximumBytes): array
    {
        if (! str_starts_with($url, 'https://')) {
            throw new PublicFileException('download_refused', 'Only HTTPS sources are read.');
        }
        $path = (string) tempnam(sys_get_temp_dir(), 'cdnf-list-');
        try {
            $response = Http::withoutRedirecting()->connectTimeout(10)->timeout(self::TIMEOUT_SECONDS)->withOptions(['stream' => true])
                ->withHeaders(['User-Agent' => 'CDNFoundry'])->get($url);
            if ($response->status() !== 200) {
                throw new PublicFileException('download_failed', "The source answered {$response->status()}.");
            }
            $body = $response->toPsrResponse()->getBody();
            $handle = fopen($path, 'wb');
            if ($handle === false) {
                throw self::notStored();
            }
            $hash = hash_init('sha256');
            $bytes = 0;
            $deadline = hrtime(true) + self::TIMEOUT_SECONDS * 1_000_000_000;
            try {
                while (! $body->eof()) {
                    $chunk = $body->read(65536);
                    $bytes += strlen($chunk);
                    if ($bytes > $maximumBytes) {
                        throw new PublicFileException('download_too_large', 'The file is larger than the source may be.');
                    }
                    if (hrtime(true) > $deadline) {
                        throw new PublicFileException('download_failed', 'The download took too long.');
                    }
                    hash_update($hash, $chunk);
                    self::write($handle, $chunk);
                }
                if (! fflush($handle)) {
                    throw self::notStored();
                }
            } finally {
                fclose($handle);
                $body->close();
            }
            // A stream that ends early is not a smaller list.
            $length = $response->header('Content-Length');
            if ($bytes === 0 || (ctype_digit($length) && $response->header('Content-Encoding') === '' && (int) $length !== $bytes)) {
                throw new PublicFileException('download_truncated', 'The download was empty or cut off.');
            }
            $sha = hash_final($hash);
            clearstatcache(true, $path);
            // The caller parses the file, so the file and not only the stream has to match.
            if (filesize($path) !== $bytes || hash_file('sha256', $path) !== $sha) {
                throw self::notStored();
            }
            $modified = strtotime($response->header('Last-Modified'));

            return ['path' => $path, 'sha256' => $sha, 'bytes' => $bytes, 'modified_at' => $modified === false ? null : CarbonImmutable::createFromTimestampUTC($modified)];
        } catch (PublicFileException $exception) {
            @unlink($path);
            throw $exception;
        } catch (Throwable $exception) {
            @unlink($path);
            throw new PublicFileException('download_failed', 'The source could not be reached.', previous: $exception);
        }
    }

    /**
     * A stream may take fewer bytes than it was given; none at all means the disk is full or failing.
     *
     * @param  resource  $handle
     */
    public static function write($handle, string $chunk): void
    {
        while ($chunk !== '') {
            $written = @fwrite($handle, $chunk);
            if ($written === false || $written === 0) {
                throw self::notStored();
            }
            $chunk = substr($chunk, $written);
        }
    }

    private static function notStored(): PublicFileException
    {
        return new PublicFileException('download_not_stored', 'The file could not be written completely to the local disk.');
    }
}
