<?php

namespace App\Support\Investigate;

use App\Support\DomainName;
use App\Support\IpListData;
use App\Support\PlatformSettings;
use Illuminate\Validation\ValidationException;
use InvalidArgumentException;

/**
 * What the Investigate search box was given: an address, a network, a network number (ASN), a domain, a URL or a request ID.
 * Parsing only reads the text. Nothing is resolved or fetched, and a URL is reduced to its host and path.
 */
final class Subject
{
    public const MAXIMUM_INPUT = 2048;

    private const MAXIMUM_PATH = 1024;

    /** The shortest prefixes a search accepts; anything wider is close to "all traffic". */
    private const WIDEST = [4 => 8, 6 => 16];

    public const LABELS = ['address' => 'Address', 'network' => 'Network', 'asn' => 'Network number', 'domain' => 'Domain', 'url' => 'URL', 'request' => 'Request ID'];

    private function __construct(
        public readonly string $type,
        public readonly string $value,
        public readonly ?string $host = null,
        public readonly ?string $path = null,
        public readonly ?int $asn = null,
        // The query string of a URL: compared with public lists, never shown, stored or logged.
        public readonly ?string $query = null,
    ) {}

    public static function parse(mixed $input): self
    {
        $text = is_string($input) ? trim($input, " \t\r\n") : '';
        if ($text === '' || strlen($text) > self::MAXIMUM_INPUT || ! mb_check_encoding($text, 'UTF-8') || preg_match('/[\x00-\x1f\x7f]/', $text) === 1) {
            self::fail('Enter an IP address or network, an AS number, a domain, a URL or a request ID.');
        }
        if (preg_match('/^AS ?(\d{1,10})$/i', $text, $match) === 1) {
            $asn = (int) $match[1];
            if ($asn < 1 || $asn > 4294967295) {
                self::fail('An AS number is from 1 to 4294967295.');
            }

            return new self('asn', "AS{$asn}", asn: $asn);
        }
        if (preg_match('#^([0-9a-fA-F.:]+)(/\d{1,3})?$#', $text, $match) === 1 && filter_var($match[1], FILTER_VALIDATE_IP) !== false) {
            return self::address($text);
        }
        if (preg_match('#^[a-z][a-z0-9+.-]*://#i', $text) === 1 || str_contains($text, '/')) {
            return self::url($text);
        }
        if (preg_match('/^[0-9a-f]{16,64}$/i', $text) === 1) {
            return new self('request', strtolower($text));
        }

        $name = self::hostName($text);

        return new self('domain', $name, host: $name);
    }

    /** True for an address or a network. */
    public function isNetwork(): bool
    {
        return $this->type === 'address' || $this->type === 'network';
    }

    public function family(): int
    {
        return str_contains($this->value, ':') ? 6 : 4;
    }

    public function prefix(): int
    {
        return str_contains($this->value, '/') ? (int) substr($this->value, strpos($this->value, '/') + 1) : ($this->family() === 4 ? 32 : 128);
    }

    /** True when the value names fewer addresses than the logs show, which only an administrator may search for. */
    public function narrowerThanMask(): bool
    {
        return $this->isNetwork() && $this->prefix() > self::maskBits($this->family());
    }

    /** The same search widened to the network the logs show, so that a viewer of masked logs cannot probe single addresses. */
    public function masked(): self
    {
        if (! $this->narrowerThanMask()) {
            return $this;
        }
        $bits = self::maskBits($this->family());

        return new self('network', (string) IpListData::canonical(explode('/', $this->value)[0]."/{$bits}"));
    }

    /** @return array{0: string, 1: string} the first and last address of the value */
    public function bounds(): array
    {
        $packed = (string) inet_pton(explode('/', $this->value)[0]);
        $first = $last = $packed;
        for ($bit = $this->prefix(); $bit < strlen($packed) * 8; $bit++) {
            $byte = intdiv($bit, 8);
            $flag = 1 << (7 - ($bit % 8));
            $first[$byte] = chr(ord($first[$byte]) & ~$flag);
            $last[$byte] = chr(ord($last[$byte]) | $flag);
        }

        return [(string) inet_ntop($first), (string) inet_ntop($last)];
    }

    private static function maskBits(int $family): int
    {
        return app(PlatformSettings::class)->integer('telemetry', $family === 4 ? 'ipv4_mask_bits' : 'ipv6_mask_bits');
    }

    private static function address(string $text): self
    {
        $canonical = IpListData::canonical($text);
        if ($canonical === null) {
            self::fail('Enter a valid IPv4 or IPv6 address or network.');
        }
        [$address, $prefix] = explode('/', $canonical);
        $family = str_contains($address, ':') ? 6 : 4;
        if ((int) $prefix < self::WIDEST[$family]) {
            self::fail('The widest network a search accepts is /'.self::WIDEST[$family].' for IPv'.$family.'.');
        }

        return (int) $prefix === ($family === 4 ? 32 : 128) ? new self('address', $address) : new self('network', $canonical);
    }

    private static function url(string $text): self
    {
        $text = preg_match('#^[a-z][a-z0-9+.-]*://#i', $text) === 1 ? $text : "http://{$text}";
        // parse_url replaces bytes it does not like, so the text is checked for spaces before it is split.
        $parts = str_contains($text, ' ') ? false : parse_url($text);
        $scheme = strtolower((string) ($parts['scheme'] ?? ''));
        if ($parts === false || ! in_array($scheme, ['http', 'https'], true) || ($parts['host'] ?? '') === '') {
            self::fail('Enter a web address that starts with http:// or https://.');
        }
        if (isset($parts['user']) || isset($parts['pass'])) {
            self::fail('Remove the user name and password from the URL.');
        }
        $host = trim($parts['host'], '[]');
        $host = filter_var($host, FILTER_VALIDATE_IP) !== false ? (string) inet_ntop((string) inet_pton($host)) : self::hostName($host);
        // Events hold the path as the client sent it, so typed non-ASCII text is percent-encoded the way a browser sends it.
        $path = (string) preg_replace_callback('/[^\x21-\x7e]+/', fn (array $match): string => rawurlencode($match[0]), $parts['path'] ?? '/');
        if (strlen($path) > self::MAXIMUM_PATH) {
            self::fail('The path of the URL is longer than '.self::MAXIMUM_PATH.' characters.');
        }
        $shown = str_contains($host, ':') ? "[{$host}]" : $host;

        // The query string and fragment are dropped: request events store no query string, and it may hold a secret.
        return new self('url', "{$scheme}://{$shown}{$path}", host: $host, path: $path, query: $parts['query'] ?? null);
    }

    private static function hostName(string $text): string
    {
        try {
            return DomainName::normalize($text);
        } catch (InvalidArgumentException) {
            self::fail('Enter an IP address or network, an AS number, a domain, a URL or a request ID.');
        }
    }

    private static function fail(string $message): never
    {
        throw ValidationException::withMessages(['q' => $message]);
    }
}
