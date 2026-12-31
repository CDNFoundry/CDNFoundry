<?php

namespace App\Support\Crawlers;

use App\Support\IpListData;
use App\Support\NetworkAddress;
use Illuminate\Support\Facades\Http;
use Throwable;

/**
 * Downloads one operator's address file and accepts it only when it is a bounded, well-formed list of public networks. Every
 * refusal is a stable code, and the caller keeps the list it had.
 */
final class CrawlerListDownload
{
    /**
     * @return list<string> canonical, unique, sorted networks
     *
     * @throws CrawlerListRejected
     */
    public function fetch(string $url): array
    {
        $maximum = (int) config('crawlers.maximum_bytes');
        try {
            // Only the documented address is read: a redirect is a change of source that a person must look at.
            $response = Http::withUserAgent('CDNFoundry')->withOptions(['allow_redirects' => false, 'stream' => true])
                ->connectTimeout(5)->timeout((int) config('crawlers.timeout_seconds'))->get($url);
            $status = $response->status();
            $body = '';
            if ($status === 200) {
                $stream = $response->toPsrResponse()->getBody();
                while (strlen($body) <= $maximum && ! $stream->eof()) {
                    $body .= $stream->read(65536);
                }
            }
        } catch (Throwable) {
            throw new CrawlerListRejected('unreachable');
        }
        if ($status !== 200) {
            throw new CrawlerListRejected('http_status');
        }
        if (strlen($body) > $maximum) {
            throw new CrawlerListRejected('too_large');
        }

        return $this->parse($body);
    }

    /** @return list<string> */
    public function parse(string $body): array
    {
        $document = json_decode($body, true, 8);
        $items = is_array($document) ? ($document['prefixes'] ?? null) : null;
        if (! is_array($items) || ! array_is_list($items)) {
            throw new CrawlerListRejected('malformed');
        }
        if ($items === []) {
            throw new CrawlerListRejected('empty');
        }
        if (count($items) > (int) config('crawlers.maximum_prefixes')) {
            throw new CrawlerListRejected('too_many');
        }
        $prefixes = [];
        foreach ($items as $item) {
            $family = is_array($item) && count($item) === 1 ? array_key_first($item) : null;
            $canonical = in_array($family, ['ipv4Prefix', 'ipv6Prefix'], true) ? IpListData::canonical($item[$family]) : null;
            if ($canonical === null || str_contains($canonical, ':') !== ($family === 'ipv6Prefix')) {
                throw new CrawlerListRejected('malformed');
            }
            [, $length] = explode('/', $canonical);
            if ((int) $length < (int) config($family === 'ipv6Prefix' ? 'crawlers.minimum_prefix_ipv6' : 'crawlers.minimum_prefix_ipv4')) {
                throw new CrawlerListRejected('too_broad');
            }
            if (NetworkAddress::overlapsUnsafe($canonical)) {
                throw new CrawlerListRejected('unsafe_network');
            }
            $prefixes[$canonical] = true;
        }
        $prefixes = array_keys($prefixes);
        sort($prefixes, SORT_STRING);

        return $prefixes;
    }

    /**
     * Whether a new list is so much smaller or larger than the one held that a person must accept it first: under half or over
     * twice the networks (by more than ten), or under a quarter or over four times the IPv4 addresses.
     *
     * @param  list<string>  $held
     * @param  list<string>  $new
     */
    public static function sizeChangedSuddenly(array $held, array $new): bool
    {
        if ($held === []) {
            return false;
        }
        $before = count($held);
        $after = count($new);
        if (abs($after - $before) > 10 && ($after * 2 < $before || $after > $before * 2)) {
            return true;
        }
        $addresses = static function (array $prefixes): int {
            $ranges = IpListData::compile($prefixes)['v4'];
            $total = 0;
            for ($index = 0; $index < count($ranges); $index += 2) {
                $total += $ranges[$index + 1] - $ranges[$index] + 1;
            }

            return $total;
        };
        $before = $addresses($held);
        $after = $addresses($new);

        return $before > 0 && ($after * 4 < $before || $after > $before * 4);
    }
}
