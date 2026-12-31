<?php

namespace App\Support\Internet;

use App\Models\NetworkTarget;
use App\Support\Investigate\OutsideLookup;
use App\Support\Investigate\Subject;
use App\Support\NetworkAddress;
use App\Support\PlatformSettings;
use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\Rule;
use Illuminate\Validation\ValidationException;

/** What may be watched or asked about, and the validated settings of a target. */
final class TargetData
{
    /** Kinds an edge can send a packet to. A network or an AS number is only watched in the routing tables. */
    public const MEASURED = ['host', 'address'];

    public const KINDS = ['host' => 'Host name', 'address' => 'Address', 'prefix' => 'Network', 'asn' => 'AS number'];

    public const CHECKS = ['ping' => 'Ping', 'tcp' => 'TCP', 'trace' => 'Path', 'mtu' => 'Path MTU', 'dns' => 'DNS', 'http' => 'HTTP and TLS'];

    public const INTERVALS = [15 => '15 minutes', 30 => '30 minutes', 60 => '1 hour', 360 => '6 hours', 1440 => '1 day'];

    /**
     * @return array<string, mixed> the columns of a target
     *
     * @throws ValidationException
     */
    public static function validate(array $input, ?NetworkTarget $existing = null): array
    {
        $rules = [
            'value' => $existing === null ? ['required', 'string', 'max:253'] : ['prohibited'],
            'label' => ['nullable', 'string', 'max:80'], 'enabled' => ['sometimes', 'boolean'], 'notify' => ['sometimes', 'boolean'],
            'checks' => ['sometimes', 'array', 'min:1', 'max:6'], 'checks.*' => ['required', 'string', 'distinct', Rule::in(array_keys(self::CHECKS))],
            'port' => ['sometimes', 'integer', 'between:1,65535'], 'scheme' => ['sometimes', Rule::in(['http', 'https'])],
            'interval_minutes' => ['sometimes', 'integer', Rule::in(array_keys(self::INTERVALS))],
            'expected_origins' => ['sometimes', 'array', 'max:10'], 'expected_origins.*' => ['required', 'integer', 'distinct', 'between:1,4294967295'],
        ];
        $unknown = array_diff(array_keys($input), array_keys($rules));
        if ($unknown !== []) {
            throw ValidationException::withMessages([reset($unknown) => 'This field is not part of a target.']);
        }
        $data = Validator::make($input, $rules)->validate();
        if (isset($data['expected_origins'])) {
            $data['expected_origins'] = array_map(intval(...), array_values($data['expected_origins']));
        }
        if (isset($data['checks'])) {
            $data['checks'] = self::orderedChecks($data['checks']);
        }
        if ($existing !== null) {
            return $data;
        }
        $subject = self::subject($data['value'], 'value');
        $kind = ['domain' => 'host', 'url' => 'host', 'network' => 'prefix'][$subject->type] ?? $subject->type;
        $value = $subject->type === 'url' ? (string) $subject->host : $subject->value;
        if ($kind === 'host' && filter_var($value, FILTER_VALIDATE_IP) !== false) {
            $kind = 'address';
        }
        self::requireAllowed($kind, $value, 'value', registered: true);

        return [...$data, 'kind' => $kind, 'value' => $value, 'checks' => $data['checks'] ?? array_keys(self::CHECKS), 'expected_origins' => $data['expected_origins'] ?? []];
    }

    /** @param list<string> $checks
     * @return list<string>
     */
    public static function orderedChecks(array $checks): array
    {
        return array_values(array_intersect(array_keys(self::CHECKS), $checks));
    }

    public static function subject(mixed $input, string $field = 'q'): Subject
    {
        try {
            $subject = Subject::parse($input);
        } catch (ValidationException $exception) {
            throw ValidationException::withMessages([$field => collect($exception->errors())->flatten()->first()]);
        }
        if ($subject->type === 'request') {
            throw ValidationException::withMessages([$field => 'Enter an address, a network, an AS number or a domain name.']);
        }

        return $subject;
    }

    /**
     * Refuses what must never be measured or sent outside. A private address is allowed only for a registered target, and only
     * inside the private origin list; it is then measured but never asked about outside.
     */
    public static function requireAllowed(string $kind, string $value, string $field = 'q', bool $registered = false): void
    {
        $message = 'This address is private, reserved or belongs to the platform. It is not measured or looked up.';
        if ($kind === 'host') {
            app(OutsideLookup::class)->requirePublicName($value, $field);
        } elseif ($kind === 'address' && NetworkAddress::isUnsafe($value)) {
            $listed = collect(app(PlatformSettings::class)->get('origin_safety', 'private_origin_allowlist'))->contains(fn (string $network): bool => NetworkAddress::inCidr($value, $network));
            if (! $registered || ! NetworkAddress::isPrivate($value) || ! $listed) {
                throw ValidationException::withMessages([$field => $message]);
            }
        } elseif ($kind === 'prefix' && NetworkAddress::overlapsUnsafe($value)) {
            throw ValidationException::withMessages([$field => $message]);
        }
    }

    /** Whether the value may be named to a public source. */
    public static function isPublic(string $kind, string $value): bool
    {
        return $kind !== 'address' || ! NetworkAddress::isUnsafe($value);
    }
}
