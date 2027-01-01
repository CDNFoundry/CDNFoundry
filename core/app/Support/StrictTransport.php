<?php

namespace App\Support;

use App\Models\Domain;
use Illuminate\Validation\ValidationException;

/**
 * HSTS for a domain: a header that tells browsers to use only HTTPS for a while. Browsers remember it, so a mistake cannot be taken
 * back early. That is why it grows one step at a time, and why HTTPS has to work for every proxied hostname before the first step.
 *
 * Kept in the proxy settings as `hsts` and `hsts_subdomains`. A domain that never used it has neither. One that turned it off keeps
 * `off`, and the edges send `max-age=0`, which makes browsers forget it at their next visit.
 */
final class StrictTransport
{
    /** Each step in the order it can be reached, with what the panel calls it. The edges know the seconds. */
    public const STEPS = ['off' => 'Off', 'five_minutes' => '5 minutes (test)', 'one_week' => '1 week', 'one_year' => '1 year'];

    public static function step(mixed $settings): string
    {
        $step = is_array($settings) ? ($settings['hsts'] ?? 'off') : 'off';

        return is_string($step) && isset(self::STEPS[$step]) ? $step : 'off';
    }

    /**
     * The proxy settings with a checked HSTS choice. What a request does not mention stays as it is.
     *
     * @param  array<string, mixed>  $settings
     * @return array<string, mixed>
     */
    public static function apply(Domain $domain, array $settings, string $field = ''): array
    {
        $current = self::step($domain->proxy_settings);
        $wanted = self::step(['hsts' => $settings['hsts'] ?? $current]);
        $subdomains = $wanted !== 'off' && (bool) ($settings['hsts_subdomains'] ?? $domain->proxy_settings['hsts_subdomains'] ?? false);
        unset($settings['hsts'], $settings['hsts_subdomains']);
        if ($wanted === 'off') {
            return self::withOff($settings, $domain->proxy_settings);
        }

        $refuse = fn (string $name, string $message) => throw ValidationException::withMessages([$field.$name => $message]);
        if (($settings['redirect_https'] ?? false) !== true) {
            $refuse('redirect_https', 'HSTS needs the HTTPS redirect. Turn HSTS off before you turn off the redirect.');
        }
        $order = array_keys(self::STEPS);
        if (array_search($wanted, $order, true) > array_search($current, $order, true) + 1) {
            $next = self::STEPS[$order[array_search($current, $order, true) + 1]];
            $refuse('hsts', "Choose {$next} first. Check that every hostname works over HTTPS before you make it longer.");
        }
        $wider = $subdomains && ! ($domain->proxy_settings['hsts_subdomains'] ?? false);
        if (($wanted !== $current || $wider) && ! DomainDeliveryStatus::everyHostnameHasCertificate($domain)) {
            $refuse('hsts', 'HSTS needs a valid certificate for every proxied hostname. Check the TLS certificate of the domain first.');
        }

        return [...$settings, 'hsts' => $wanted, 'hsts_subdomains' => $subdomains];
    }

    /**
     * Settings without HSTS. A domain that used it keeps saying so to browsers.
     *
     * @param  array<string, mixed>  $settings
     * @return array<string, mixed>
     */
    public static function withOff(array $settings, mixed $before): array
    {
        unset($settings['hsts'], $settings['hsts_subdomains']);

        return is_array($before) && isset($before['hsts']) ? [...$settings, 'hsts' => 'off'] : $settings;
    }

    /** Without a certificate nobody whose browser remembers HSTS could open the site. */
    public static function refuseWithoutTls(Domain $domain, string $mode, string $field = 'mode'): void
    {
        if ($mode === 'disabled' && self::step($domain->proxy_settings) !== 'off') {
            throw ValidationException::withMessages([$field => 'Turn HSTS off first, and wait as long as its last step lasts. Browsers that remember it cannot open the site without HTTPS.']);
        }
    }
}
