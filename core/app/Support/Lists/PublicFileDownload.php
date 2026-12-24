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
                    fwrite($handle, $chunk);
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
            $modified = strtotime($response->header('Last-Modified'));

            return ['path' => $path, 'sha256' => hash_final($hash), 'bytes' => $bytes, 'modified_at' => $modified === false ? null : CarbonImmutable::createFromTimestampUTC($modified)];
        } catch (PublicFileException $exception) {
            @unlink($path);
            throw $exception;
        } catch (Throwable $exception) {
            @unlink($path);
            throw new PublicFileException('download_failed', 'The source could not be reached.', previous: $exception);
        }
    }
}
