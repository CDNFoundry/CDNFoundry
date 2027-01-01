<?php

namespace App\Support;

/**
 * When the certificates that the control plane itself depends on end: the two authorities, and the server certificate that
 * edges check when they connect. Edge identities and visitor certificates have metrics of their own.
 */
final class InternalCertificates
{
    /** @return array<string, int> name => unix time */
    public static function ends(): array
    {
        $ends = [];
        foreach (['identity-authority' => 'identity_ca_certificate', 'server-authority' => 'server_ca_certificate', 'edge-control' => 'control_server_certificate'] as $name => $setting) {
            $path = (string) config('edge.'.$setting);
            $contents = is_file($path) && is_readable($path) ? (string) file_get_contents($path) : '';
            preg_match_all('/-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----/s', $contents, $found);
            // The identity authority file has a second certificate while the authority is being replaced.
            foreach (array_slice($found[0], 0, $name === 'identity-authority' ? 2 : 1) as $position => $certificate) {
                $parsed = @openssl_x509_parse($certificate);
                if (is_array($parsed) && is_int($parsed['validTo_time_t'] ?? null)) {
                    $ends[$position === 0 ? $name : 'next-'.$name] = $parsed['validTo_time_t'];
                }
            }
        }

        return $ends;
    }
}
