<?php

namespace App\Http\Middleware;

use Closure;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\IpUtils;
use Symfony\Component\HttpFoundation\Response;

/**
 * Defense in depth behind the Caddy allowlist: when management networks are configured, the administrator panel,
 * the administrator API, Horizon, the metrics endpoint, and the control-state page answer only clients inside them.
 * The customer panel (/app), the customer API, the status page, the health probes, and the edge listener stay open
 * to everyone. A refusal is a bare 403, decided before the session starts, so it sets no cookie and shows no login form.
 *
 * Callers that reach the application directly on the private container network carry no forwarding header and
 * are internal by construction. Caddy sets the client address it saw, so a request that carries any forwarding
 * header without a valid client address came through a misconfigured proxy and is refused.
 */
class RestrictToManagementNetworks
{
    private const RESTRICTED_PATHS = ['admin', 'admin/*', 'api/admin', 'api/admin/*', 'horizon', 'horizon/*', 'metrics', 'control-state'];

    private const PROXY_HEADERS = ['X-Forwarded-For', 'X-Forwarded-Proto', 'X-Forwarded-Host', 'X-Forwarded-Port', 'X-Real-IP', 'Forwarded', 'Via'];

    public function handle(Request $request, Closure $next): Response
    {
        $networks = self::networks();
        if ($networks === [] || ! $request->is(...self::RESTRICTED_PATHS) || ! self::cameThroughProxy($request)) {
            return $next($request);
        }
        if (self::hasClientAddress($request) && IpUtils::checkIp((string) $request->ip(), $networks)) {
            return $next($request);
        }
        if ($request->is('api/*') || $request->expectsJson()) {
            return response()->json(['message' => 'This network may not use the control plane.', 'code' => 'network_not_allowed', 'details' => (object) []], 403);
        }

        return response('Forbidden', 403, ['Content-Type' => 'text/plain; charset=UTF-8', 'Cache-Control' => 'no-store']);
    }

    private static function cameThroughProxy(Request $request): bool
    {
        return array_filter(self::PROXY_HEADERS, fn (string $header): bool => $request->headers->has($header)) !== [];
    }

    /** Without a valid forwarded address, ip() would answer the proxy's own private address. */
    private static function hasClientAddress(Request $request): bool
    {
        $addresses = array_map('trim', explode(',', (string) $request->headers->get('X-Forwarded-For')));

        return filter_var(end($addresses), FILTER_VALIDATE_IP) !== false;
    }

    /** @return list<string> */
    public static function networks(): array
    {
        $list = (string) config('security.management_networks', '');
        $file = config('security.management_networks_file');
        if (is_string($file) && $file !== '') {
            // The file is read on every request, so an updated list applies at once. An unreadable file keeps the configured value
            // (the gateway enforces the same list in front of this check).
            $contents = is_readable($file) ? @file_get_contents($file) : false;
            if ($contents !== false) {
                $list = $contents;
            }
        }

        return array_values(array_filter(preg_split('/[\s,]+/', $list) ?: []));
    }
}
