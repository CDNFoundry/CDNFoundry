<?php

namespace App\Support\Investigate;

use App\Jobs\LookupOutsideDomain;
use App\Models\AuditLog;
use App\Models\Operation;
use App\Models\PlatformDnsSetting;
use App\Models\User;
use App\Support\NetworkAddress;
use App\Support\PlatformSettings;
use App\Support\RegistrationExpiryLookup;
use Carbon\CarbonImmutable;
use Illuminate\Http\Exceptions\ThrottleRequestsException;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\RateLimiter;
use Illuminate\Validation\ValidationException;
use Throwable;

/**
 * Registration, DNS and certificate details of an outside domain, read only when a person asks, in a queue worker. Only the
 * domain name leaves the platform: to the resolver, to the registry of its ending (RDAP) and to the crt.sh certificate log
 * search. A URL is never opened and the named server is never contacted. A name that is internal, or that resolves to an
 * internal address, goes no further than the resolver.
 */
class OutsideLookup
{
    public const TYPE = 'investigate.lookup';

    private const PLATFORM_PER_MINUTE = 30;

    private const CERTIFICATE_LOG = 'https://crt.sh/';

    private const CERTIFICATE_BYTES = 2_000_000;

    private const CERTIFICATES = 10;

    private const DNS_SECONDS = 5;

    /** One lookup, all services together. A single resolver wait that is already running can end a little later. */
    public const TOTAL_SECONDS = 30;

    /** When the lookup in progress must end, on the monotonic clock. */
    private int $deadline = 0;

    /** Endings that name private networks or are never registered publicly. */
    private const INTERNAL_ENDINGS = ['arpa', 'corp', 'home', 'internal', 'intranet', 'invalid', 'lan', 'local', 'localdomain', 'localhost', 'onion', 'private', 'test'];

    public static function enabled(): bool
    {
        return Investigation::enabled() && app(PlatformSettings::class)->valueOrDefault('investigate', 'outside_lookups') === true;
    }

    public static function requireEnabled(): void
    {
        Investigation::requireEnabled();
        abort_unless(self::enabled(), 403, 'Outside lookups are turned off by the administrator.');
    }

    /** Accepts the request and queues the work. */
    public function request(User $user, Subject $subject, ?string $ip): Operation
    {
        $name = $this->name($subject);
        $limits = ["investigate-lookup:{$user->id}" => app(PlatformSettings::class)->integer('investigate', 'lookups_per_minute'), 'investigate-lookup-platform' => self::PLATFORM_PER_MINUTE];
        foreach ($limits as $key => $limit) {
            if (RateLimiter::tooManyAttempts($key, $limit)) {
                $wait = RateLimiter::availableIn($key);
                throw new ThrottleRequestsException("Too many outside lookups. Try again in {$wait} seconds.", headers: ['Retry-After' => $wait]);
            }
        }
        foreach (array_keys($limits) as $key) {
            RateLimiter::hit($key);
        }
        $operation = Operation::query()->create(['actor_id' => $user->id, 'type' => self::TYPE, 'status' => 'pending', 'input' => ['user_id' => $user->id, 'name' => $name]]);
        AuditLog::record($user, 'investigate.lookup_requested', null, ['name' => $name], $ip);
        LookupOutsideDomain::dispatch($operation->id)->afterCommit();

        return $operation;
    }

    /**
     * The domain name a subject may send outside.
     *
     * @throws ValidationException
     */
    public function name(Subject $subject): string
    {
        $host = $subject->type === 'domain' || $subject->type === 'url' ? (string) $subject->host : '';
        if ($host === '' || filter_var($host, FILTER_VALIDATE_IP) !== false) {
            throw ValidationException::withMessages(['q' => 'An outside lookup takes a domain name, or a URL with a domain name.']);
        }
        $this->requirePublicName($host);

        return $host;
    }

    /** @throws ValidationException for a name that is internal or belongs to the platform */
    public function requirePublicName(string $host, string $field = 'q'): void
    {
        $labels = explode('.', $host);
        if (in_array(end($labels), self::INTERNAL_ENDINGS, true) || $this->belongsToPlatform($host)) {
            throw ValidationException::withMessages([$field => 'This is an internal name. It is not looked up outside the platform.']);
        }
    }

    /**
     * The result kept on the operation.
     *
     * @return array<string, mixed>
     */
    public function read(string $name): array
    {
        $result = ['name' => $name, 'state' => 'ok', 'read_at' => CarbonImmutable::now()->toIso8601String()];
        $this->deadline = hrtime(true) + self::TOTAL_SECONDS * 1_000_000_000;
        $records = [];
        $partial = false;
        foreach (['A' => DNS_A, 'AAAA' => DNS_AAAA, 'CNAME' => DNS_CNAME, 'NS' => DNS_NS, 'MX' => DNS_MX] as $type => $flag) {
            $rows = $this->secondsLeft() > 0 ? $this->resolve($name, $flag) : null;
            if ($rows === null && ! in_array($type, ['A', 'AAAA'], true) && $records !== []) {
                // The addresses are known and checked, so what else did not answer is only missing from the list.
                $partial = true;

                continue;
            }
            if ($rows === null) {
                // Without an answer the name cannot be told apart from an internal one, so nothing else is sent.
                return [...$result, 'state' => 'dns_unavailable'];
            }
            foreach (array_slice($rows, 0, 20) as $row) {
                $value = (string) ($row['ip'] ?? $row['ipv6'] ?? $row['target'] ?? '');
                if ($value !== '') {
                    $records[] = ['type' => $type, 'value' => mb_substr($type === 'MX' ? "{$row['pri']} {$value}" : $value, 0, 260), 'ttl' => (int) ($row['ttl'] ?? 0)];
                }
            }
        }
        foreach ($records as $record) {
            if (in_array($record['type'], ['A', 'AAAA'], true) && NetworkAddress::isUnsafe($record['value'])) {
                return [...$result, 'state' => 'internal_address'];
            }
        }

        return [
            ...$result, 'dns' => $records, 'dns_partial' => $partial,
            'registration' => $this->secondsLeft() > 0 ? app(RegistrationExpiryLookup::class)->details($name, $this->deadline) : ['state' => 'unknown'],
            'certificates' => $this->secondsLeft() > 0 ? $this->certificates($name) : ['state' => 'unavailable', 'entries' => []],
        ];
    }

    /** @return list<array<string, mixed>>|null null when the resolver gave no answer in time */
    protected function resolve(string $name, int $type): ?array
    {
        $previousAsync = pcntl_async_signals(true);
        $previousHandler = pcntl_signal_get_handler(SIGALRM);
        pcntl_signal(SIGALRM, fn () => throw new \RuntimeException('DNS resolution timed out.'));
        // The queue worker ends an overrunning job with the same alarm, so what is left of it is set again afterwards.
        $started = time();
        $outer = pcntl_alarm((int) max(1, min(self::DNS_SECONDS, ceil($this->secondsLeft()))));
        try {
            // The trailing dot stops the resolver from appending a local search domain.
            $records = @dns_get_record("{$name}.", $type);

            return $records === false ? null : $records;
        } catch (\RuntimeException) {
            return null;
        } finally {
            pcntl_alarm(0);
            pcntl_signal(SIGALRM, $previousHandler);
            if ($outer > 0) {
                pcntl_alarm(max(1, $outer - (time() - $started)));
            }
            pcntl_async_signals($previousAsync);
        }
    }

    private function secondsLeft(): float
    {
        return $this->deadline === 0 ? (float) self::TOTAL_SECONDS : max(0, $this->deadline - hrtime(true)) / 1_000_000_000;
    }

    private function belongsToPlatform(string $host): bool
    {
        $settings = PlatformDnsSetting::query()->find(1);
        $own = [(string) parse_url((string) config('app.url'), PHP_URL_HOST), $settings?->platform_domain, ...array_column($settings->nameservers ?? [], 'hostname')];
        foreach ($own as $name) {
            $name = strtolower(rtrim((string) $name, '.'));
            if ($name !== '' && ($host === $name || str_ends_with($host, ".{$name}"))) {
                return true;
            }
        }

        return false;
    }

    /** @return array{state: string, entries: list<array<string, mixed>>} */
    private function certificates(string $name): array
    {
        $none = fn (string $state): array => ['state' => $state, 'entries' => []];
        try {
            $seconds = min(20, $this->secondsLeft());
            $response = Http::connectTimeout(min(5, $seconds))->timeout($seconds)->withoutRedirecting()->withOptions(['stream' => true])->withHeaders(['User-Agent' => 'CDNFoundry'])
                ->get(self::CERTIFICATE_LOG, ['q' => $name, 'output' => 'json', 'exclude' => 'expired', 'deduplicate' => 'Y']);
            if ($response->status() !== 200) {
                return $none('unavailable');
            }
            $stream = $response->toPsrResponse()->getBody();
            $body = '';
            $deadline = hrtime(true) + (int) ($this->secondsLeft() * 1_000_000_000);
            while (! $stream->eof()) {
                $body .= $stream->read(65536);
                if (strlen($body) > self::CERTIFICATE_BYTES) {
                    return $none('too_large');
                }
                if (hrtime(true) > $deadline) {
                    return $none('unavailable');
                }
            }
            $rows = json_decode($body, true, 8, JSON_THROW_ON_ERROR);
            if (! is_array($rows)) {
                return $none('unavailable');
            }
        } catch (Throwable) {
            return $none('unavailable');
        }
        $entries = collect($rows)->filter(fn (mixed $row): bool => is_array($row) && is_string($row['not_before'] ?? null) && is_string($row['not_after'] ?? null))
            ->sortByDesc('not_before')->take(self::CERTIFICATES)->map(fn (array $row): array => [
                'issuer' => mb_substr((string) ($row['issuer_name'] ?? ''), 0, 200),
                'names' => array_slice(array_values(array_unique(array_map(fn (string $value): string => mb_substr($value, 0, 260), explode("\n", (string) ($row['name_value'] ?? ''))))), 0, 10),
                'not_before' => mb_substr($row['not_before'], 0, 40), 'not_after' => mb_substr($row['not_after'], 0, 40),
            ])->values()->all();

        return ['state' => 'ok', 'entries' => $entries];
    }
}
