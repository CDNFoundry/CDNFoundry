<?php

namespace App\Support\ThreatLists;

use App\Support\IpListData;
use App\Support\Lists\PublicFileException;
use App\Support\NetworkAddress;
use Generator;
use JsonException;

/**
 * Reads a downloaded list file into entries. A file is untrusted: every value is validated, private and reserved
 * addresses are left out, and too many unreadable lines refuse the whole file.
 */
final class ThreatListFile
{
    /** Longer values are left out; no real host or link needs more. */
    private const MAXIMUM_VALUE = 1024;

    /** The widest networks a list may name; anything wider would mark large parts of the internet. */
    private const WIDEST = [4 => 8, 6 => 19];

    /**
     * @return Generator<int, array{type: 'network'|'domain'|'link', value: string}>
     *
     * @throws PublicFileException
     */
    public static function entries(string $path, string $format): Generator
    {
        $read = 0;
        $invalid = 0;
        foreach ($format === 'onionoo' ? self::onionoo($path) : self::lines($path) as $line) {
            if ($format === 'drop') {
                $row = json_decode($line, true);
                if (is_array($row) && ($row['type'] ?? null) === 'metadata') {
                    continue;
                }
                $line = is_array($row) && is_string($row['cidr'] ?? null) ? $row['cidr'] : '?';
            }
            if ($line === '' || str_starts_with($line, '#')) {
                continue;
            }
            $read++;
            $entry = match ($format) {
                'drop', 'onionoo' => self::network($line),
                'domains' => self::domain($line),
                'links' => self::link($line),
                default => throw new PublicFileException('list_invalid', 'Unknown list format.'),
            };
            if ($entry === null) {
                $invalid++;

                continue;
            }
            if ($entry !== false) {
                yield $entry;
            }
        }
        if ($read === 0 || $invalid > $read * (float) config('threat_lists.maximum_invalid_share')) {
            throw new PublicFileException('list_invalid', "The file has {$invalid} unreadable entries of {$read}.");
        }
    }

    /** The form a link is compared in: host, path and query, without scheme, fragment or a closing slash. */
    public static function linkKey(string $host, string $path, ?string $query = null): string
    {
        return strtolower(rtrim($host, '.')).rtrim($path, '/').($query === null || $query === '' ? '' : '?'.$query);
    }

    /** @return Generator<int, string> */
    private static function lines(string $path): Generator
    {
        $handle = fopen($path, 'rb');
        try {
            while (($line = fgets($handle, 8192)) !== false) {
                yield trim($line);
            }
        } finally {
            fclose($handle);
        }
    }

    /** @return Generator<int, string> the addresses of every relay in an Onionoo details document */
    private static function onionoo(string $path): Generator
    {
        try {
            $document = json_decode((string) file_get_contents($path), true, 16, JSON_THROW_ON_ERROR);
        } catch (JsonException $exception) {
            throw new PublicFileException('list_invalid', 'The file is not the expected JSON.', $exception);
        }
        if (! is_array($document['relays'] ?? null)) {
            throw new PublicFileException('list_invalid', 'The file holds no relay list.');
        }
        foreach ($document['relays'] as $relay) {
            $addresses = array_values((array) ($relay['exit_addresses'] ?? []));
            foreach ((array) ($relay['or_addresses'] ?? []) as $listener) {
                // "192.0.2.1:443" or "[2001:db8::1]:443"
                if (is_string($listener) && preg_match('/^\[?(.+?)\]?:[\d,-]+$/', $listener, $match) === 1) {
                    $addresses[] = $match[1];
                }
            }
            foreach (array_unique(array_filter($addresses, 'is_string')) as $address) {
                yield $address;
            }
        }
    }

    /** @return array{type: 'network', value: string}|false|null null is unreadable, false is left out */
    private static function network(string $line): array|false|null
    {
        $canonical = IpListData::canonical($line);
        if ($canonical === null) {
            return null;
        }
        [$address, $prefix] = explode('/', $canonical);
        if ((int) $prefix < self::WIDEST[str_contains($address, ':') ? 6 : 4]) {
            return null;
        }

        return NetworkAddress::isUnsafe($address) ? false : ['type' => 'network', 'value' => $canonical];
    }

    /** @return array{type: 'domain', value: string}|null */
    private static function domain(string $line): ?array
    {
        $name = self::host($line);

        return $name === null ? null : ['type' => 'domain', 'value' => $name];
    }

    /** @return array{type: 'link', value: string}|false|null */
    private static function link(string $line): array|false|null
    {
        $parts = parse_url($line);
        if (! is_array($parts) || ! in_array(strtolower((string) ($parts['scheme'] ?? '')), ['http', 'https'], true)) {
            return null;
        }
        $host = trim((string) ($parts['host'] ?? ''), '[]');
        $host = filter_var($host, FILTER_VALIDATE_IP) !== false ? $host : self::host($host);
        if ($host === null) {
            return null;
        }
        $value = self::linkKey($host, $parts['path'] ?? '', $parts['query'] ?? null);

        return strlen($value) > self::MAXIMUM_VALUE || ! mb_check_encoding($value, 'UTF-8') || preg_match('/[\x00-\x20\x7f]/', $value) === 1 ? false : ['type' => 'link', 'value' => $value];
    }

    private static function host(string $value): ?string
    {
        $value = strtolower(rtrim($value, '.'));
        if ($value === '' || strlen($value) > 253) {
            return null;
        }
        // Lists hold host names with underscores; anything else must be a DNS name.
        $ascii = preg_match('/^[a-z0-9._-]+$/', $value) === 1 ? $value : @idn_to_ascii($value, IDNA_NONTRANSITIONAL_TO_ASCII, INTL_IDNA_VARIANT_UTS46);

        return is_string($ascii) && preg_match('/^[a-z0-9_-]{1,63}(\.[a-z0-9_-]{1,63})+$/', $ascii) === 1 ? $ascii : null;
    }
}
