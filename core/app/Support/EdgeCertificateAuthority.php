<?php

namespace App\Support;

use Illuminate\Support\Facades\Log;
use RuntimeException;

final class EdgeCertificateAuthority
{
    /** @var array{certificates: string, key: string, next_key: string|null}|null */
    private static ?array $testingMaterial = null;

    public static function sign(string $csrPem, string $edgeId, bool $dnsNode = false): array
    {
        $subject = openssl_csr_get_subject($csrPem, false);
        if ($subject === false || ($subject['commonName'] ?? null) !== $edgeId) {
            throw new RuntimeException('The edge CSR common name must match the edge ID.');
        }
        [$certificateAuthority, $privateKey] = self::authority();
        self::assertUsable($certificateAuthority, $privateKey);
        while (openssl_error_string() !== false) {
        }
        $serial = random_int(1, PHP_INT_MAX);
        $certificate = openssl_csr_sign($csrPem, $certificateAuthority, $privateKey, (int) config('edge.identity_validity_days'), [
            'digest_alg' => 'sha256',
            'config' => resource_path('crypto/edge-identity.cnf'),
            'x509_extensions' => $dnsNode ? 'edge_identity_dns' : 'edge_identity',
        ], $serial);
        if ($certificate === false || ! openssl_x509_export($certificate, $pem)) {
            $detail = self::opensslErrors();
            Log::error('Edge identity certificate signing failed.', ['edge_id' => $edgeId, 'openssl' => $detail]);

            throw new RuntimeException('Unable to sign the edge identity certificate'.($detail !== '' ? ': '.$detail : '; see the core log for the OpenSSL error').'.');
        }
        $parsed = openssl_x509_parse($certificate);
        if ($parsed === false) {
            throw new RuntimeException('Unable to inspect the edge identity certificate.');
        }

        return [
            'certificate' => $pem,
            'serial' => strtoupper($parsed['serialNumberHex']),
            'expires_at' => date(DATE_ATOM, $parsed['validTo_time_t']),
        ];
    }

    /** Name the exact CA problem (wrong passphrase, key not matching the certificate) instead of a bare signing failure. */
    private static function assertUsable(string $certificateAuthority, array|string $privateKey): void
    {
        $key = is_array($privateKey) ? openssl_pkey_get_private($privateKey[0], $privateKey[1]) : openssl_pkey_get_private($privateKey);
        if ($key === false) {
            Log::error('Edge identity CA private key cannot be read.', ['openssl' => self::opensslErrors()]);

            throw new RuntimeException('The edge identity CA private key cannot be read; check its format and EDGE_IDENTITY_CA_PRIVATE_KEY_PASSPHRASE.');
        }
        if (openssl_x509_read($certificateAuthority) === false) {
            throw new RuntimeException('The edge identity CA certificate is not a valid PEM certificate.');
        }
        if (! openssl_x509_check_private_key($certificateAuthority, $key)) {
            throw new RuntimeException('The edge identity CA private key does not match the edge identity CA certificate; restore the matching pair.');
        }
    }

    private static function opensslErrors(): string
    {
        $errors = [];
        while (($error = openssl_error_string()) !== false) {
            $errors[] = $error;
        }

        return implode(' | ', array_slice($errors, 0, 4));
    }

    /** Whether two authorities are trusted: the one identities come from today, and the one that replaces it. */
    public static function replacing(): bool
    {
        return count(self::certificates()) === 2;
    }

    /** Whether new identities already come from the next authority. */
    public static function issuesFromNext(): bool
    {
        return self::replacing() && config('edge.identity_issuer') === 'next';
    }

    /**
     * The document agents accept each other by: the trusted authorities and the one that signs. It is signed with the
     * artifact key, which an agent already trusts, so nobody else can add an authority.
     *
     * @return array{authorities: list<string>, issuer: string}
     */
    public static function document(): array
    {
        $certificates = self::certificates();

        return ['authorities' => $certificates, 'issuer' => self::fingerprint($certificates[self::issuesFromNext() ? 1 : 0])];
    }

    public static function documentChecksum(): string
    {
        return hash('sha256', ArtifactSigner::encode(self::document()));
    }

    /** "current" or "next" for the authority that signed this identity, or null when neither did. */
    public static function signerOf(?string $identity): ?string
    {
        foreach (blank($identity) ? [] : self::certificates() as $position => $authority) {
            if (@openssl_x509_verify((string) $identity, $authority) === 1) {
                return $position === 0 ? 'current' : 'next';
            }
        }

        return null;
    }

    public static function fingerprint(string $certificate): string
    {
        return (string) openssl_x509_fingerprint($certificate, 'sha256');
    }

    /** @return list<string> the certificate of the current authority, then the next one while it is being replaced */
    public static function certificates(): array
    {
        $file = self::material()['certificates'];
        if (! preg_match_all('/-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----/s', $file, $found) || count($found[0]) > 2) {
            throw new RuntimeException('The edge identity CA file must hold one certificate, or two while the authority is being replaced.');
        }

        return array_map(function (string $certificate): string {
            if (! @openssl_x509_export($certificate, $pem)) {
                throw new RuntimeException('The edge identity CA certificate is not a valid PEM certificate.');
            }

            return $pem;
        }, $found[0]);
    }

    /** @return array{0: string, 1: array{0: string, 1: string}|string} the certificate and key that sign new identities */
    private static function authority(): array
    {
        if (! self::issuesFromNext()) {
            return [self::certificates()[0], self::material()['key']];
        }
        $key = self::material()['next_key'];
        if ($key === null) {
            throw new RuntimeException('The private key of the next edge identity CA is unavailable.');
        }

        return [self::certificates()[1], $key];
    }

    /** @return array{certificates: string, key: array{0: string, 1: string}|string, next_key: array{0: string, 1: string}|string|null} */
    private static function material(): array
    {
        if (app()->environment('testing')) {
            return self::$testingMaterial ??= (function (): array {
                [$certificate, $key] = self::testingAuthority();

                return ['certificates' => $certificate, 'key' => $key, 'next_key' => null];
            })();
        }
        $certificate = @file_get_contents((string) config('edge.identity_ca_certificate'));
        $privateKey = @file_get_contents((string) config('edge.identity_ca_private_key'));
        if ($certificate === false || $privateKey === false) {
            throw new RuntimeException('The edge identity certificate authority is unavailable.');
        }
        $nextPath = (string) config('edge.identity_next_ca_private_key');
        $next = is_file($nextPath) ? (string) @file_get_contents($nextPath) : '';

        return [
            'certificates' => $certificate,
            'key' => [$privateKey, (string) config('edge.identity_ca_private_key_passphrase')],
            'next_key' => $next === '' ? null : [$next, (string) config('edge.identity_next_ca_private_key_passphrase')],
        ];
    }

    /** Tests only: start a replacement with a generated next authority, finish it, or (null) return to a fresh one. */
    public static function replaceInTesting(?string $step): void
    {
        $material = self::material();
        if ($step === 'start') {
            [$certificate, $key] = self::testingAuthority();
            self::$testingMaterial = ['certificates' => $material['certificates'].$certificate, 'key' => $material['key'], 'next_key' => $key];
        } elseif ($step === 'finish') {
            self::$testingMaterial = ['certificates' => self::certificates()[1], 'key' => $material['next_key'], 'next_key' => null];
        } else {
            self::$testingMaterial = null;
        }
    }

    private static function testingAuthority(): array
    {
        $privateKey = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        $csr = openssl_csr_new(['commonName' => 'CDNFoundry Test Edge CA'], $privateKey, ['digest_alg' => 'sha256']);
        $certificate = openssl_csr_sign($csr, null, $privateKey, 2, ['digest_alg' => 'sha256'], 1);
        if ($certificate === false || ! openssl_x509_export($certificate, $certificatePem) || ! openssl_pkey_export($privateKey, $privateKeyPem)) {
            throw new RuntimeException('Unable to create the testing edge certificate authority.');
        }

        return [$certificatePem, $privateKeyPem];
    }
}
