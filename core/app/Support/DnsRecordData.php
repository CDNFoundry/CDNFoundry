<?php

namespace App\Support;

use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\ValidationException;

final class DnsRecordData
{
    /** Service names such as _dmarc and selector._domainkey belong to these types. Host names cannot have an underscore. */
    private const UNDERSCORE_TYPES = ['CNAME', 'NS', 'SRV', 'TXT'];

    public const TYPES = ['A', 'AAAA', 'CNAME', 'MX', 'TXT', 'NS', 'CAA', 'SRV', 'PTR'];

    /** @return array<string,mixed> */
    public static function validate(array $input, string $zone, bool $verified = true, ?array $existingOrigin = null): array
    {
        if (isset($input['type']) && is_string($input['type'])) {
            $input['type'] = strtoupper($input['type']);
        }
        $validator = Validator::make($input, [
            'type' => ['required', 'string', 'in:'.implode(',', self::TYPES)],
            'name' => ['required', 'string', 'max:253'],
            'content' => ['required_unless:mode,geo_dns,proxied', 'nullable', 'string', 'max:4096'],
            'ttl' => ['required', 'integer', 'between:30,2147483647'],
            'priority' => ['nullable', 'integer', 'between:0,65535'],
            'weight' => ['nullable', 'integer', 'between:0,65535'],
            'port' => ['nullable', 'integer', 'between:0,65535'],
            'mode' => ['nullable', 'in:dns_only,geo_dns,proxied'],
            'geo' => ['required_if:mode,geo_dns', 'nullable', 'array'],
            'origin' => ['required_if:mode,proxied', 'nullable', 'array'],
        ]);
        $validator->after(function ($validator) use ($input, $zone, $verified, $existingOrigin): void {
            if (! $verified && in_array($input['mode'] ?? 'dns_only', ['geo_dns', 'proxied'], true)) {
                $validator->errors()->add('mode', 'Geo-DNS and proxied records become available after the nameservers are verified. Until then, records are DNS only.');

                return;
            }
            try {
                $type = strtoupper((string) ($input['type'] ?? ''));
                $name = self::normalizeOwner((string) ($input['name'] ?? ''), $zone);
                if (self::isWildcard($name) && ($refusal = self::wildcardRefusal($type, (string) ($input['mode'] ?? 'dns_only'))) !== null) {
                    $validator->errors()->add('name', $refusal);

                    return;
                }
                if (str_contains($name, '_') && (! in_array($type, self::UNDERSCORE_TYPES, true) || ($input['mode'] ?? 'dns_only') === 'proxied')) {
                    $validator->errors()->add('name', 'Underscores are allowed only in the names of CNAME, NS, SRV, and TXT records that are not proxied.');

                    return;
                }
                if (($input['mode'] ?? 'dns_only') === 'geo_dns') {
                    if (is_array($input['geo'] ?? null)) {
                        GeoDnsConfig::validate($input['geo'], $type, $zone);
                    }
                } elseif (($input['mode'] ?? 'dns_only') === 'proxied') {
                    if (! in_array($type, ['A', 'AAAA', 'CNAME'], true)) {
                        $validator->errors()->add('mode', 'Proxy is supported only for A, AAAA, and CNAME records.');
                    } elseif (is_array($input['origin'] ?? null)) {
                        OriginData::validate($input['origin'], $existingOrigin, self::isWildcard($name) ? $name : null);
                    }
                } else {
                    self::normalizeContent($type, (string) ($input['content'] ?? ''), $zone);
                }
                if ($type === 'MX' && ! array_key_exists('priority', $input)) {
                    $validator->errors()->add('priority', 'MX records require a priority.');
                }
                if ($type === 'SRV' && (! array_key_exists('priority', $input) || ! array_key_exists('weight', $input) || ! array_key_exists('port', $input))) {
                    $validator->errors()->add('priority', 'SRV records require priority, weight, and port.');
                }
                if ($type === 'SRV' && preg_match('/^_[a-z0-9-]+\._(?:tcp|udp|sctp)\./', $name) !== 1) {
                    $validator->errors()->add('name', 'SRV owners must begin with _service._protocol.');
                }
                if (str_starts_with($name, '_acme-challenge.') && $type !== 'TXT') {
                    $validator->errors()->add('name', 'Only TXT records can use this name. The platform publishes its certificate checks here.');
                }
                if ($type === 'NS' && $name === $zone) {
                    $validator->errors()->add('name', 'The platform publishes the NS records of the domain itself. Add NS records only for a subdomain.');
                }
                if ($type === 'PTR' && ! str_ends_with($zone, '.in-addr.arpa') && ! str_ends_with($zone, '.ip6.arpa')) {
                    $validator->errors()->add('type', 'PTR records are allowed only in managed reverse zones.');
                }
            } catch (\InvalidArgumentException $exception) {
                $validator->errors()->add('content', $exception->getMessage());
            }
        });

        if ($validator->fails()) {
            throw new ValidationException($validator);
        }

        $type = strtoupper((string) $input['type']);
        $mode = in_array(($input['mode'] ?? 'dns_only'), ['geo_dns', 'proxied'], true) ? $input['mode'] : 'dns_only';
        $geo = $mode === 'geo_dns' ? GeoDnsConfig::validate($input['geo'], $type, $zone) : null;
        $owner = self::normalizeOwner((string) $input['name'], $zone);
        $origin = $mode === 'proxied' ? OriginData::validate($input['origin'], $existingOrigin, self::isWildcard($owner) ? $owner : null) : null;
        if ($origin !== null) {
            OriginData::resolveAndValidate($origin['host']);
            if (is_array($origin['backup'] ?? null)) {
                OriginData::resolveAndValidate($origin['backup']['host']);
            }
        }
        $content = $mode === 'geo_dns' ? $geo['default'][0] : ($mode === 'proxied' ? $origin['host'] : self::normalizeContent($type, (string) $input['content'], $zone));

        return [
            'type' => $type,
            'name' => $owner,
            'content' => $content,
            'content_hash' => hash('sha256', $mode === 'geo_dns' ? json_encode($geo, JSON_THROW_ON_ERROR) : ($mode === 'proxied' ? json_encode($origin, JSON_THROW_ON_ERROR) : $content)),
            'ttl' => (int) $input['ttl'],
            'priority' => (int) ($input['priority'] ?? 0),
            'weight' => (int) ($input['weight'] ?? 0),
            'port' => (int) ($input['port'] ?? 0),
            'mode' => $mode,
            'geo_config' => $geo,
            'origin' => $origin,
        ];
    }

    public static function isWildcard(string $name): bool
    {
        return str_starts_with($name, '*.');
    }

    public static function wildcardsEnabled(): bool
    {
        return app(PlatformSettings::class)->valueOrDefault('dns_records', 'wildcard_records') === true;
    }

    /** Why this wildcard record cannot be created or changed. The switch never removes records that already exist. */
    public static function wildcardRefusal(string $type, string $mode): ?string
    {
        return match (true) {
            ! self::wildcardsEnabled() => 'Wildcard records are turned off. An administrator can turn them on in Platform settings.',
            in_array($type, ['NS', 'SRV'], true) => 'NS and SRV records cannot use a wildcard name.',
            $mode === 'proxied' && ! WildcardHosts::edgesSupportProxied() => 'A proxied wildcard record needs every enabled edge to run a release that serves it. Upgrade the edges first.',
            default => null,
        };
    }

    public static function normalizeOwner(string $value, string $zone): string
    {
        $value = trim($value);
        if ($value === '@') {
            return $zone;
        }
        $bare = rtrim(mb_strtolower($value), '.');
        // A name that ends with a dot is complete, so it is never taken as relative to the zone.
        if (str_ends_with($value, '.') && $bare !== $zone && ! str_ends_with($bare, '.'.$zone)) {
            throw new \InvalidArgumentException('The record owner must be inside the managed zone.');
        }
        $fqdn = ($bare === $zone || str_ends_with($bare, '.'.$zone)) ? $bare : $bare.'.'.$zone;
        $ascii = idn_to_ascii(mb_strtolower($fqdn), IDNA_NONTRANSITIONAL_TO_ASCII, INTL_IDNA_VARIANT_UTS46);
        if ($ascii === false || strlen($ascii) > 253 || ($ascii !== $zone && ! str_ends_with($ascii, '.'.$zone))) {
            throw new \InvalidArgumentException('The record owner must be inside the managed zone.');
        }
        foreach (explode('.', $ascii) as $position => $label) {
            if ($label === '*' && $position === 0) {
                continue;
            }
            if (str_contains($label, '*')) {
                throw new \InvalidArgumentException('A * can only be the whole first label of a name, such as *.shop.');
            }
            if ($label === '' || strlen($label) > 63 || preg_match('/^(?!-)[a-z0-9_-]+(?<!-)$/', $label) !== 1) {
                throw new \InvalidArgumentException('The record owner is invalid.');
            }
        }

        return $ascii;
    }

    public static function normalizeContent(string $type, string $value, string $zone): string
    {
        $value = trim($value);

        return match ($type) {
            'A' => filter_var($value, FILTER_VALIDATE_IP, FILTER_FLAG_IPV4) !== false ? $value : throw new \InvalidArgumentException('Content must be a valid IPv4 address.'),
            'AAAA' => filter_var($value, FILTER_VALIDATE_IP, FILTER_FLAG_IPV6) !== false ? strtolower($value) : throw new \InvalidArgumentException('Content must be a valid IPv6 address.'),
            'CNAME' => self::normalizeTarget($value, $zone, underscores: true),
            'NS', 'MX', 'PTR' => self::normalizeTarget($value, $zone),
            'TXT' => self::normalizeText($value),
            'CAA' => self::normalizeCaa($value),
            'SRV' => self::normalizeTarget($value, $zone),
            default => throw new \InvalidArgumentException('The record type is unsupported.'),
        };
    }

    /** The DNS servers refuse the whole zone for one character outside printable ASCII, so it never enters the zone. */
    private static function normalizeText(string $value): string
    {
        if ($value === '' || strlen($value) > 4096) {
            throw new \InvalidArgumentException('TXT content is invalid.');
        }
        if (preg_match('/^[\x20-\x7e]+$/D', $value) !== 1) {
            throw new \InvalidArgumentException('TXT content can have only printable ASCII characters: no line breaks, tabs, or accented letters.');
        }

        return $value;
    }

    private static function normalizeTarget(string $value, string $zone, bool $underscores = false): string
    {
        if ($value === '.') {
            return $value;
        }
        if ($value === '@') {
            return rtrim($zone, '.').'.';
        }
        $fqdn = str_ends_with($value, '.') || str_contains($value, '.')
            ? rtrim($value, '.')
            : $value.'.'.$zone;
        $ascii = $fqdn === '' ? false : idn_to_ascii(mb_strtolower($fqdn), IDNA_NONTRANSITIONAL_TO_ASCII, INTL_IDNA_VARIANT_UTS46);
        if ($ascii === false || strlen($ascii) > 253) {
            throw new \InvalidArgumentException('Content must be a valid DNS name.');
        }
        foreach (explode('.', $ascii) as $label) {
            if ($label === '' || strlen($label) > 63 || preg_match($underscores ? '/^(?!-)[a-z0-9_-]+(?<!-)$/' : '/^(?!-)[a-z0-9-]+(?<!-)$/', $label) !== 1) {
                throw new \InvalidArgumentException('Content must be a valid DNS name.');
            }
        }

        return $ascii.'.';
    }

    private static function normalizeCaa(string $value): string
    {
        if (preg_match('/^(\d{1,3})\s+(issue|issuewild|iodef)\s+(?:"([^"\r\n]+)"|([^\s"\r\n]+))$/', $value, $matches) !== 1
            || (int) $matches[1] > 255) {
            throw new \InvalidArgumentException('CAA content must contain flags (0-255), a supported tag, and a value.');
        }
        $content = $matches[3] !== '' ? $matches[3] : $matches[4];

        return ((int) $matches[1]).' '.strtolower($matches[2]).' "'.$content.'"';
    }
}
