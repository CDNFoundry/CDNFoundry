<?php

namespace App\Octane;

/**
 * Under PHP-FPM the web server passes the address of its own client as REMOTE_ADDR, and the trusted-proxy rules judge
 * it. Behind Octane the web server is that client, so it sends the address in a header it always overwrites and only it
 * can reach this server. Putting it back keeps client addresses, rate limits and management networks exactly as they are
 * under PHP-FPM; without it every forwarded header a direct client sends would be trusted.
 */
final class RestoreClientAddress
{
    public const HEADER = 'X-CDNF-Remote-Addr';

    public function handle(object $event): void
    {
        $request = $event->request;
        $address = (string) $request->headers->get(self::HEADER, '');
        $request->headers->remove(self::HEADER);
        $request->server->remove('HTTP_X_CDNF_REMOTE_ADDR');
        if (filter_var($address, FILTER_VALIDATE_IP) !== false) {
            $request->server->set('REMOTE_ADDR', $address);
        }
    }
}
