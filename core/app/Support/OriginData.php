<?php

namespace App\Support;

use App\Models\DnsCluster;
use App\Models\EdgePoolEndpoint;
use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\Rule;
use Illuminate\Validation\ValidationException;

final class OriginData
{
    /**
     * Validate an origin. `$existing` is the stored origin on an update: an omitted `verify_tls`
     * keeps the stored value, and on create an omitted value is false. An omitted `key_exchange` keeps the stored
     * value too; `auto` is not stored, so an origin that never chose looks the same as before the choice existed.
     *
     * `$wildcard` is the name of a wildcard record. Its Host header and SNI may be that name, which makes the edge send
     * the hostname the visitor asked for.
     */
    public static function validate(array $input, ?array $existing = null, ?string $wildcard = null): array
    {
        $origin = self::validateEndpoint($input, $existing, $wildcard);
        $validator = Validator::make($input, [
            'backup' => ['sometimes', 'nullable', 'array'],
            'failover' => ['sometimes', 'nullable', 'array'],
            'failover.failure_threshold' => ['required_with:backup', 'integer', 'between:1,20'],
            'failover.recovery_threshold' => ['required_with:backup', 'integer', 'between:1,20'],
            'failover.hold_down_seconds' => ['required_with:backup', 'integer', 'between:5,3600'],
            'failover.failback_delay_seconds' => ['required_with:backup', 'integer', 'between:5,86400'],
        ]);
        $validator->after(function ($validator) use ($input, $origin, $existing, $wildcard): void {
            if (is_array($input['backup'] ?? null)) {
                try {
                    $backup = self::validateEndpoint($input['backup'], is_array($existing['backup'] ?? null) ? $existing['backup'] : null, $wildcard);
                    if ($backup['scheme'] === $origin['scheme'] && $backup['host'] === $origin['host'] && $backup['port'] === $origin['port']) {
                        $validator->errors()->add('backup.host', 'The backup origin must use a different endpoint than the primary origin.');
                    }
                } catch (ValidationException $exception) {
                    foreach ($exception->errors() as $field => $messages) {
                        foreach ($messages as $message) {
                            $validator->errors()->add('backup.'.$field, $message);
                        }
                    }
                }
            }
        });
        if ($validator->fails()) {
            throw new ValidationException($validator);
        }
        if (is_array($input['backup'] ?? null)) {
            $origin['backup'] = self::validateEndpoint($input['backup'], is_array($existing['backup'] ?? null) ? $existing['backup'] : null, $wildcard);
            $origin['failover'] = [
                'failure_threshold' => (int) $input['failover']['failure_threshold'],
                'recovery_threshold' => (int) $input['failover']['recovery_threshold'],
                'hold_down_seconds' => (int) $input['failover']['hold_down_seconds'],
                'failback_delay_seconds' => (int) $input['failover']['failback_delay_seconds'],
            ];
        } else {
            $origin['backup'] = null;
            $origin['failover'] = null;
        }

        return $origin;
    }

    /**
     * The fields of a request that left `verify_tls` out and got an HTTPS origin that is not verified.
     *
     * @return list<string>
     */
    public static function unverifiedByOmission(mixed $input, ?array $origin, string $field): array
    {
        if (! is_array($input) || $origin === null) {
            return [];
        }
        $missed = $origin['scheme'] === 'https' && ! $origin['verify_tls'] && ($input['verify_tls'] ?? null) === null ? [$field.'.verify_tls'] : [];

        return [...$missed, ...(is_array($input['backup'] ?? null) ? self::unverifiedByOmission($input['backup'], $origin['backup'] ?? null, $field.'.backup') : [])];
    }

    /**
     * What an API client is told when it left the choice out. The default of the API stays off, so no client breaks.
     *
     * @param  list<string>  $fields
     * @return array{notices?: list<array{code: string, message: string, fields: list<string>}>}
     */
    public static function omissionNotice(array $fields): array
    {
        return $fields === [] ? [] : ['notices' => [[
            'code' => 'origin_certificate_not_verified',
            'message' => 'The edges do not check the certificate of this HTTPS origin, because verify_tls was not sent. Send true to check it, or false to keep it off.',
            'fields' => array_slice($fields, 0, 50),
        ]]];
    }

    /**
     * The only ports an origin may use. Mirrored by `allowed_origin_ports` in runtime.lua and
     * `allowedOriginPorts` in the edge agent; a test keeps the three equal.
     */
    public const ALLOWED_PORTS = [80, 443, 2052, 2053, 2082, 2083, 2086, 2087, 2095, 2096, 8000, 8008, 8080, 8081, 8088, 8443, 8444, 8880, 8888, 9000, 9443];

    private static function validateEndpoint(array $input, ?array $existing, ?string $wildcard): array
    {
        if (! array_key_exists('verify_tls', $input) || $input['verify_tls'] === null) {
            $input['verify_tls'] = (bool) ($existing['verify_tls'] ?? false);
        }
        $validator = Validator::make($input, [
            'host' => ['required', 'string', 'max:253'],
            'port' => ['required', 'integer', Rule::in(self::ALLOWED_PORTS)],
            'scheme' => ['required', 'in:http,https'],
            'host_header' => ['required', 'string', 'max:253'],
            'sni' => ['nullable', 'string', 'max:253'],
            'verify_tls' => ['required', 'boolean'],
            'key_exchange' => ['sometimes', 'nullable', 'in:auto,classic'],
            'connect_timeout_ms' => ['required', 'integer', 'between:100,10000'],
            'response_timeout_ms' => ['required', 'integer', 'between:500,60000'],
            'retry_count' => ['required', 'integer', 'between:0,2'],
            'websocket' => ['sometimes', 'boolean'],
            'health_check' => ['sometimes', 'nullable', 'array'],
            'health_check.enabled' => ['required_with:health_check', 'boolean'],
            'health_check.path' => ['required_if:health_check.enabled,true', 'nullable', 'string', 'starts_with:/', 'max:1024'],
            'health_check.interval_seconds' => ['required_if:health_check.enabled,true', 'nullable', 'integer', 'between:60,86400'],
        ]);
        $validator->after(function ($validator) use ($input, $wildcard): void {
            $host = trim((string) ($input['host'] ?? ''), '[]');
            if (! self::validHost($host)) {
                $validator->errors()->add('host', 'The origin host must be a valid IP address or DNS hostname.');
            }
            foreach (['host_header', 'sni'] as $field) {
                if (($input[$field] ?? null) !== null && ! self::validDnsName((string) $input[$field])
                    && ($wildcard === null || strtolower(rtrim((string) $input[$field], '.')) !== $wildcard)) {
                    $validator->errors()->add($field, "The $field must be a valid DNS hostname.");
                }
            }
            if (($input['scheme'] ?? null) === 'https' && ($input['verify_tls'] ?? false) && empty($input['sni'])) {
                $validator->errors()->add('sni', 'Verified HTTPS origins require an explicit TLS SNI hostname.');
            }
            if (filter_var($host, FILTER_VALIDATE_IP) && self::blockedAddress($host)) {
                $validator->errors()->add('host', 'The origin address is blocked by the destination-safety policy.');
            }
        });
        if ($validator->fails()) {
            throw new ValidationException($validator);
        }

        $classic = $input['scheme'] === 'https' && ($input['key_exchange'] ?? $existing['key_exchange'] ?? 'auto') === 'classic';

        return [
            'host' => strtolower(trim($input['host'], '[]')),
            'port' => (int) $input['port'], 'scheme' => $input['scheme'],
            'host_header' => strtolower(rtrim($input['host_header'], '.')),
            'sni' => isset($input['sni']) ? strtolower(rtrim($input['sni'], '.')) : null,
            'verify_tls' => (bool) $input['verify_tls'],
            'connect_timeout_ms' => (int) $input['connect_timeout_ms'],
            'response_timeout_ms' => (int) $input['response_timeout_ms'],
            'retry_count' => (int) $input['retry_count'], 'websocket' => (bool) ($input['websocket'] ?? false),
            'health_check' => (bool) ($input['health_check']['enabled'] ?? false) ? [
                'enabled' => (bool) $input['health_check']['enabled'], 'path' => $input['health_check']['path'],
                'interval_seconds' => (int) $input['health_check']['interval_seconds'],
            ] : null,
            ...($classic ? ['key_exchange' => 'classic'] : []),
        ];
    }

    /** @var array<string, list<string>|ValidationException>|null */
    private static ?array $resolutions = null;

    /**
     * Resolve and validate origin hostnames before the caller takes a database lock, and answer the
     * same lookups from memory until releaseResolutions(). Failures are remembered too, so a bad
     * hostname costs one lookup instead of one per use. Literal addresses need no lookup.
     *
     * @param  list<string>  $hosts
     */
    public static function prepareResolutions(array $hosts): void
    {
        self::$resolutions ??= [];
        foreach ($hosts as $host) {
            $host = strtolower(trim($host, '[]'));
            if (isset(self::$resolutions[$host]) || filter_var($host, FILTER_VALIDATE_IP)) {
                continue;
            }
            try {
                self::$resolutions[$host] = self::resolveAndValidate($host);
            } catch (ValidationException $exception) {
                self::$resolutions[$host] = $exception;
            }
        }
    }

    public static function releaseResolutions(): void
    {
        self::$resolutions = null;
    }

    /** @return list<string> */
    public static function resolveAndValidate(string $host): array
    {
        return self::resolveAllowed($host, false);
    }

    /**
     * The same addresses for a measurement, which may also reach the platform's own public service addresses: a domain on this CDN
     * resolves to them, and every visitor connects to them. An origin may not, because that would be a proxy loop.
     *
     * @return list<string>
     */
    public static function resolveForMeasurement(string $host): array
    {
        return self::resolveAllowed($host, true);
    }

    public static function isServiceAddress(string $address): bool
    {
        return EdgePoolEndpoint::query()->where('ipv4', $address)->orWhere('ipv6', $address)->exists();
    }

    /** @return list<string> */
    private static function resolveAllowed(string $host, bool $serviceAddresses): array
    {
        $prepared = self::$resolutions[strtolower(trim($host, '[]'))] ?? null;
        if ($prepared instanceof ValidationException) {
            throw $prepared;
        }
        if (is_array($prepared)) {
            return $prepared;
        }
        $addresses = filter_var($host, FILTER_VALIDATE_IP) ? [$host] : self::resolve($host);
        if ($addresses === []) {
            throw ValidationException::withMessages(['host' => 'The origin hostname did not resolve.']);
        }
        foreach ($addresses as $address) {
            if (! ($serviceAddresses && self::isServiceAddress($address) && ! NetworkAddress::isUnsafe($address)) && self::blockedAddress($address)) {
                throw ValidationException::withMessages(['host' => 'The origin resolves to an address blocked by the destination-safety policy.']);
            }
        }

        return array_values(array_unique($addresses));
    }

    private static function resolve(string $host): array
    {
        if (! function_exists('pcntl_alarm')) {
            throw ValidationException::withMessages(['host' => 'Bounded origin DNS resolution is unavailable.']);
        }
        $previousAsync = pcntl_async_signals(true);
        $previousHandler = pcntl_signal_get_handler(SIGALRM);
        pcntl_signal(SIGALRM, fn () => throw ValidationException::withMessages(['host' => 'Origin DNS resolution timed out.']));
        pcntl_alarm(5);
        try {
            $records = @dns_get_record($host, DNS_A | DNS_AAAA) ?: [];
        } finally {
            pcntl_alarm(0);
            pcntl_signal(SIGALRM, $previousHandler);
            pcntl_async_signals($previousAsync);
        }

        return array_values(array_filter(array_map(fn (array $row) => $row['ip'] ?? $row['ipv6'] ?? null, $records)));
    }

    private static function blockedAddress(string $address): bool
    {
        if (! filter_var($address, FILTER_VALIDATE_IP)) {
            return true;
        }
        if (self::isServiceAddress($address)
            || in_array($address, self::platformNodeAddresses(), true)
            || collect(app(PlatformSettings::class)->get('origin_safety', 'blocked_origin_addresses'))
                ->contains(fn (string $denied): bool => NetworkAddress::inCidr($address, $denied))) {
            return true;
        }
        foreach (app(PlatformSettings::class)->get('origin_safety', 'blocked_origin_networks') as $cidr) {
            if (NetworkAddress::inCidr($address, $cidr)) {
                return true;
            }
        }
        if (NetworkAddress::isUnsafe($address)) {
            if (NetworkAddress::isPrivate($address)) {
                foreach (app(PlatformSettings::class)->get('origin_safety', 'private_origin_allowlist') as $cidr) {
                    if (NetworkAddress::inCidr($address, $cidr)) {
                        return false;
                    }
                }
            }

            return true;
        }

        return false;
    }

    /**
     * The control plane and DNS API hosts are platform infrastructure, so they are never origins
     * even when no edge or endpoint row records them. Resolved on each check; the set is bounded
     * by the configured control URL and the registered DNS clusters.
     *
     * @return list<string>
     */
    private static function platformNodeAddresses(): array
    {
        $hosts = [(string) parse_url((string) config('app.url'), PHP_URL_HOST)];
        foreach (DnsCluster::query()->pluck('api_url') as $url) {
            $hosts[] = (string) parse_url((string) $url, PHP_URL_HOST);
        }
        $addresses = [];
        foreach (array_unique(array_filter($hosts)) as $host) {
            $addresses = array_merge($addresses, filter_var($host, FILTER_VALIDATE_IP) ? [$host] : (gethostbynamel($host) ?: []));
        }

        return array_values(array_unique($addresses));
    }

    private static function validHost(string $host): bool
    {
        // A missing host is already a validation error; idn_to_ascii() raises on an empty name.
        return $host !== '' && (filter_var($host, FILTER_VALIDATE_IP) !== false || self::validDnsName($host));
    }

    private static function validDnsName(string $host): bool
    {
        $name = strtolower(rtrim($host, '.'));
        if ($name === '') {
            return false;
        }
        $ascii = idn_to_ascii($name, IDNA_NONTRANSITIONAL_TO_ASCII, INTL_IDNA_VARIANT_UTS46);

        return $ascii !== false && strlen($ascii) <= 253 && collect(explode('.', $ascii))->every(fn ($label) => preg_match('/^(?!-)[a-z0-9-]{1,63}(?<!-)$/', $label) === 1);
    }
}
