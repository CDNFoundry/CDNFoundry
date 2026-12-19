<?php

namespace App\Support;

use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\RateLimiter;

/**
 * The certificate authorities and accounts that may take a new order, and the hourly budget of each account.
 *
 * With the default settings there is one authority (the configured ACME directory) and one account, which is the
 * behaviour before several authorities existed. An extra authority is used only while it is listed in Platform settings
 * and its external account binding is present in the environment.
 */
final class AcmeAuthorities
{
    /** How long an authority that failed to take an order is left alone while another can issue. */
    public const COOLDOWN_SECONDS = 900;

    /** The authorities in the order they are tried. @return list<array{name:string,label:string,directory_url:string,eab_kid:?string,eab_hmac_key:?string}> */
    public static function enabled(): array
    {
        $listed = (array) app(PlatformSettings::class)->valueOrDefault('certificates', 'acme_authorities');
        $result = [];
        foreach (['primary', 'zerossl', 'google'] as $name) {
            if (! in_array($name, $listed, true)) {
                continue;
            }
            $authority = self::definition($name);
            if ($authority !== null) {
                $result[] = $authority;
            }
        }

        return $result === [] ? [self::definition('primary')] : $result;
    }

    /** @return array{name:string,label:string,directory_url:string,eab_kid:?string,eab_hmac_key:?string}|null */
    public static function definition(string $name): ?array
    {
        if ($name === 'primary') {
            return ['name' => 'primary', 'label' => 'Primary', 'directory_url' => (string) config('services.acme.directory_url'), 'eab_kid' => null, 'eab_hmac_key' => null];
        }
        $configured = config("services.acme.authorities.{$name}");
        if (! is_array($configured) || blank($configured['eab_kid'] ?? null) || blank($configured['eab_hmac_key'] ?? null)) {
            return null;
        }

        return ['name' => $name, 'label' => (string) $configured['label'], 'directory_url' => (string) $configured['directory_url'],
            'eab_kid' => (string) $configured['eab_kid'], 'eab_hmac_key' => (string) $configured['eab_hmac_key']];
    }

    public static function accountsPerAuthority(): int
    {
        return max(1, (int) app(PlatformSettings::class)->valueOrDefault('certificates', 'acme_accounts_per_authority'));
    }

    /**
     * Takes one order from the hourly budget of an account. The account inside an authority comes from a stable hash of the
     * key, so one domain keeps one account, and the next account takes over when that one has spent its budget. An authority
     * that recently failed is skipped while another one can issue.
     *
     * @param  list<string>  $exclude  authorities that already failed for this order
     * @return array{authority:array{name:string,label:string,directory_url:string,eab_kid:?string,eab_hmac_key:?string},slot:int}|null null when every budget is spent
     */
    public static function reserve(string $key, array $exclude = []): ?array
    {
        $candidates = array_values(array_filter(self::enabled(), fn (array $authority): bool => ! in_array($authority['name'], $exclude, true)));
        $healthy = array_values(array_filter($candidates, fn (array $authority): bool => ! self::cooling($authority['name'])));
        $budget = max(1, (int) app(PlatformSettings::class)->valueOrDefault('certificates', 'acme_order_budget_per_hour'));
        $accounts = self::accountsPerAuthority();
        foreach ([$healthy, array_values(array_filter($candidates, fn (array $authority): bool => self::cooling($authority['name'])))] as $tier) {
            foreach ($tier as $authority) {
                $start = crc32($key) % $accounts;
                for ($offset = 0; $offset < $accounts; $offset++) {
                    $slot = ($start + $offset) % $accounts;
                    if (RateLimiter::attempt("acme:new-order:{$authority['name']}:{$slot}", $budget, fn (): bool => true, 3600)) {
                        return ['authority' => $authority, 'slot' => $slot];
                    }
                }
            }
        }

        return null;
    }

    public static function cool(string $authority, ?int $seconds = null): void
    {
        Cache::put("acme:authority-cooling:{$authority}", true, $seconds ?? self::COOLDOWN_SECONDS);
    }

    public static function cooling(string $authority): bool
    {
        return Cache::has("acme:authority-cooling:{$authority}");
    }
}
