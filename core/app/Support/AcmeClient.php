<?php

namespace App\Support;

use App\Exceptions\AcmeAuthorityUnavailableException;
use App\Exceptions\AcmeRetryLaterException;
use App\Models\AcmeAccount;
use Carbon\CarbonImmutable;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Http\Client\PendingRequest;
use Illuminate\Http\Client\Response;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Http;
use RuntimeException;

final class AcmeClient
{
    /** @var array<string, array<string, mixed>> Directory documents by URL. */
    private array $directories = [];

    /** Replay-Nonce values each server handed back with earlier responses, by directory URL, each usable once. */
    private array $nonces = [];

    /** Seconds from the last response's Retry-After header, bounded; null when absent. */
    private ?int $lastRetryAfter = null;

    /** The account of the primary authority, as before several authorities existed. */
    public function account(): AcmeAccount
    {
        return $this->accountFor('primary', 0);
    }

    /** The account in one slot of one authority, registered on first use. */
    public function accountFor(string $authorityName, int $slot): AcmeAccount
    {
        $authority = AcmeAuthorities::definition($authorityName);
        $email = trim((string) app(PlatformSettings::class)->valueOrDefault('certificates', 'acme_contact_email'));
        if (! config('services.acme.enabled') || $email === '' || $authority === null) {
            throw new RuntimeException('Managed TLS is unavailable until ACME is enabled with a contact email.');
        }
        $directoryUrl = $authority['directory_url'];

        // Several workers can start together on a new install; only one may register the account.
        return Cache::lock('acme-account:'.sha1($directoryUrl).':'.$slot, 60)->block(30, function () use ($authority, $directoryUrl, $email, $slot): AcmeAccount {
            $account = AcmeAccount::query()->firstOrCreate(['directory_url' => $directoryUrl, 'slot' => $slot], [
                'contact_email' => $email, 'authority' => $authority['name'],
                'private_key_ciphertext' => $this->newPrivateKey(),
            ]);
            if ($account->contact_email !== $email) {
                $account->update(['contact_email' => $email]);
            }
            if ($account->account_url === null) {
                $payload = ['termsOfServiceAgreed' => true, 'contact' => ['mailto:'.$email]];
                if ($authority['eab_kid'] !== null && $authority['eab_hmac_key'] !== null) {
                    $payload['externalAccountBinding'] = $this->externalAccountBinding($account, $authority['eab_kid'], $authority['eab_hmac_key'], $this->directory($directoryUrl)['newAccount']);
                }
                $response = $this->signedRequest($this->directory($directoryUrl)['newAccount'], $payload, $account, true);
                $location = $response->header('Location');
                if (! is_string($location) || $location === '') {
                    throw new RuntimeException('The ACME server did not return an account URL.');
                }
                $account->update(['account_url' => $location]);
            }

            return $account->refresh();
        });
    }

    /** RFC 8555 section 7.3.4: the account key, signed with the HMAC key the authority issued for this operator. */
    private function externalAccountBinding(AcmeAccount $account, string $keyIdentifier, string $hmacKey, string $newAccountUrl): array
    {
        $key = base64_decode(strtr($hmacKey, '-_', '+/'), true);
        if ($key === false || $key === '') {
            throw new RuntimeException('The external account binding key is not valid base64url.');
        }
        $protected = $this->base64Url(json_encode(['alg' => 'HS256', 'kid' => $keyIdentifier, 'url' => $newAccountUrl], JSON_THROW_ON_ERROR));
        $payload = $this->base64Url(json_encode($this->jwk($account), JSON_THROW_ON_ERROR));

        return ['protected' => $protected, 'payload' => $payload, 'signature' => $this->base64Url(hash_hmac('sha256', $protected.'.'.$payload, $key, true))];
    }

    /**
     * The renewal window an authority suggests for a certificate (RFC 9773), or null when it offers no renewal information.
     *
     * @return array{start:CarbonImmutable,end:CarbonImmutable}|null
     */
    public function renewalWindow(string $directoryUrl, string $certificatePem): ?array
    {
        $base = $this->directory($directoryUrl)['renewalInfo'] ?? null;
        $identifier = self::certificateIdentifier($certificatePem);
        if (! is_string($base) || $identifier === null) {
            return null;
        }
        $response = $this->http()->acceptJson()->timeout(15)->connectTimeout(5)->get(rtrim($base, '/').'/'.$identifier);
        if (! $response->successful()) {
            return null;
        }
        $start = strtotime((string) $response->json('suggestedWindow.start'));
        $end = strtotime((string) $response->json('suggestedWindow.end'));
        if ($start === false || $end === false || $end < $start) {
            return null;
        }

        return ['start' => CarbonImmutable::createFromTimestampUTC($start), 'end' => CarbonImmutable::createFromTimestampUTC($end)];
    }

    /** The RFC 9773 certificate identifier: the base64url authority key identifier, a dot, and the base64url serial number. */
    public static function certificateIdentifier(string $certificatePem): ?string
    {
        $parsed = openssl_x509_parse($certificatePem, false);
        $authorityKey = is_array($parsed) ? (string) ($parsed['extensions']['authorityKeyIdentifier'] ?? '') : '';
        if (! preg_match('/(?:keyid:)?((?:[0-9A-F]{2}:)*[0-9A-F]{2})/i', $authorityKey, $match) || ! isset($parsed['serialNumberHex'])) {
            return null;
        }
        $serial = hex2bin(strlen($parsed['serialNumberHex']) % 2 === 1 ? '0'.$parsed['serialNumberHex'] : $parsed['serialNumberHex']);
        $keyIdentifier = hex2bin(str_replace(':', '', $match[1]));
        if ($serial === false || $keyIdentifier === false || $serial === '') {
            return null;
        }
        if (ord($serial[0]) >= 0x80) {
            $serial = "\0".$serial;
        }

        return rtrim(strtr(base64_encode($keyIdentifier), '+/', '-_'), '=').'.'.rtrim(strtr(base64_encode($serial), '+/', '-_'), '=');
    }

    /** @param list<string> $names */
    public function createOrder(AcmeAccount $account, array $names, ?string $replaces = null): array
    {
        $directory = $this->directory($account->directory_url);
        $response = $this->signedRequest($directory['newOrder'], [
            'identifiers' => array_map(fn (string $name): array => ['type' => 'dns', 'value' => $name], $names),
            // RFC 9773: naming the certificate this order replaces lets the authority treat it as a renewal.
            ...($replaces !== null && isset($directory['renewalInfo']) ? ['replaces' => $replaces] : []),
        ], $account);
        $body = $response->json();
        foreach (['authorizations', 'finalize'] as $required) {
            if (! is_array($body) || ! isset($body[$required])) {
                throw new RuntimeException("The ACME order response omitted {$required}.");
            }
        }

        return [
            'order_url' => (string) $response->header('Location'),
            'authorization_urls' => array_values($body['authorizations']),
            'finalize_url' => (string) $body['finalize'],
        ];
    }

    public function dnsChallenge(AcmeAccount $account, string $authorizationUrl): array
    {
        $authorization = $this->postAsGet($authorizationUrl, $account)->json();
        $identifier = $authorization['identifier']['value'] ?? null;
        if (($authorization['status'] ?? null) === 'valid' && is_string($identifier)) {
            return ['already_valid' => true, 'hostname' => $identifier, 'authorization_url' => $authorizationUrl];
        }
        $challenge = collect($authorization['challenges'] ?? [])->firstWhere('type', 'dns-01');
        if (! is_string($identifier) || ! is_array($challenge) || ! is_string($challenge['token'] ?? null) || ! is_string($challenge['url'] ?? null)) {
            throw new RuntimeException('The ACME authorization did not contain a usable DNS-01 challenge.');
        }
        $thumbprint = $this->thumbprint($account);
        $value = $this->base64Url(hash('sha256', $challenge['token'].'.'.$thumbprint, true));
        $base = ltrim($identifier, '*.');

        return [
            'already_valid' => false,
            'hostname' => $identifier,
            'record_name' => '_acme-challenge.'.$base,
            'record_value' => $value,
            'authorization_url' => $authorizationUrl,
            'challenge_url' => $challenge['url'],
            'token' => $challenge['token'],
        ];
    }

    public function acknowledgeChallenge(AcmeAccount $account, string $challengeUrl): void
    {
        $this->signedRequest($challengeUrl, new \stdClass, $account);
    }

    public function authorizationStatus(AcmeAccount $account, string $url): array
    {
        $body = $this->postAsGet($url, $account)->json();

        return ['status' => (string) ($body['status'] ?? 'unknown'), 'error' => $body['error']['detail'] ?? null, 'retry_after' => $this->lastRetryAfter];
    }

    /** @param list<string> $names */
    public function certificateRequestFor(array $names): array
    {
        [$privateKey, $csr] = $this->certificateRequest($names);

        return ['private_key' => $privateKey, 'csr_der' => base64_encode($csr)];
    }

    public function submitFinalization(AcmeAccount $account, string $url, string $encodedCsr): void
    {
        $csr = base64_decode($encodedCsr, true);
        if ($csr === false || $csr === '') {
            throw new RuntimeException('The persisted certificate request is invalid.');
        }
        $this->signedRequest($url, ['csr' => $this->base64Url($csr)], $account);
    }

    public function orderStatus(AcmeAccount $account, string $url): array
    {
        $body = $this->postAsGet($url, $account)->json();

        return [
            'status' => (string) ($body['status'] ?? 'unknown'),
            'certificate_url' => isset($body['certificate']) ? (string) $body['certificate'] : null,
            'error' => $body['error']['detail'] ?? null,
            'retry_after' => $this->lastRetryAfter,
        ];
    }

    public function downloadCertificate(AcmeAccount $account, string $url): array
    {
        $pem = $this->postAsGet($url, $account)->body();
        preg_match_all('/-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----\s*/s', $pem, $matches);
        if (count($matches[0]) < 1) {
            throw new RuntimeException('The ACME certificate response was not a PEM certificate chain.');
        }

        return ['certificate_pem' => trim($matches[0][0])."\n", 'chain_pem' => implode('', array_slice($matches[0], 1))];
    }

    private function postAsGet(string $url, AcmeAccount $account): Response
    {
        return $this->signedRequest($url, null, $account);
    }

    private function signedRequest(string $url, mixed $payload, AcmeAccount $account, bool $useJwk = false, bool $retryNonce = true): Response
    {
        $protected = ['alg' => 'ES256', 'nonce' => $this->nonce($account), 'url' => $url];
        $protected[$useJwk ? 'jwk' : 'kid'] = $useJwk ? $this->jwk($account) : $account->account_url;
        $protected64 = $this->base64Url(json_encode($protected, JSON_THROW_ON_ERROR));
        $payload64 = $payload === null ? '' : $this->base64Url(json_encode($payload, JSON_THROW_ON_ERROR));
        $signature = '';
        if (! openssl_sign($protected64.'.'.$payload64, $signature, $account->private_key_ciphertext, OPENSSL_ALGO_SHA256)) {
            throw new RuntimeException('Unable to sign the ACME request.');
        }
        $body = json_encode([
            'protected' => $protected64, 'payload' => $payload64, 'signature' => $this->base64Url($this->ecdsaDerToRaw($signature)),
        ], JSON_THROW_ON_ERROR);
        try {
            $response = $this->http()->withBody($body, 'application/jose+json')->accept('application/json')->timeout(20)->connectTimeout(5)->post($url);
        } catch (ConnectionException $exception) {
            throw new AcmeAuthorityUnavailableException('The ACME server could not be reached: '.mb_substr($exception->getMessage(), 0, 300), 0, $exception);
        }
        $this->rememberNonce($response, $account->directory_url);
        $this->lastRetryAfter = self::retryAfter($response);
        if ($response->successful()) {
            return $response;
        }
        if ($retryNonce && $response->status() === 400 && $response->json('type') === 'urn:ietf:params:acme:error:badNonce') {
            return $this->signedRequest($url, $payload, $account, $useJwk, false);
        }
        $detail = $response->json('detail') ?: "HTTP {$response->status()}";
        if (in_array($response->status(), [429, 503], true) && $this->lastRetryAfter !== null) {
            throw new AcmeRetryLaterException('ACME server asked to retry later: '.mb_substr((string) $detail, 0, 500), $this->lastRetryAfter);
        }
        if ($response->status() === 429 || $response->status() >= 500) {
            throw new AcmeAuthorityUnavailableException('ACME request failed: '.mb_substr((string) $detail, 0, 1000));
        }
        throw new RuntimeException('ACME request failed: '.mb_substr((string) $detail, 0, 1000));
    }

    /** @return array<string, mixed> */
    private function directory(string $url): array
    {
        if (! isset($this->directories[$url])) {
            try {
                $body = $this->http()->acceptJson()->timeout(15)->connectTimeout(5)->get($url)->throw()->json();
            } catch (ConnectionException $exception) {
                throw new AcmeAuthorityUnavailableException('The ACME directory could not be reached: '.mb_substr($exception->getMessage(), 0, 300), 0, $exception);
            }
            foreach (['newNonce', 'newAccount', 'newOrder'] as $key) {
                if (! is_string($body[$key] ?? null)) {
                    throw new RuntimeException("The ACME directory omitted {$key}.");
                }
            }
            $this->directories[$url] = $body;
        }

        return $this->directories[$url];
    }

    private function rememberNonce(Response $response, string $directoryUrl): void
    {
        $nonce = $response->header('Replay-Nonce');
        if (is_string($nonce) && $nonce !== '') {
            $this->nonces[$directoryUrl] = [...array_slice($this->nonces[$directoryUrl] ?? [], -7), $nonce];
        }
    }

    /** Retry-After as bounded seconds, from a delay or an HTTP date. */
    private static function retryAfter(Response $response): ?int
    {
        $value = trim((string) $response->header('Retry-After'));
        if ($value === '') {
            return null;
        }
        $seconds = ctype_digit($value) ? (int) $value : ((($time = strtotime($value)) !== false) ? $time - time() : null);

        return $seconds === null ? null : max(1, min(3600, $seconds));
    }

    private function nonce(AcmeAccount $account): string
    {
        // Every ACME response carries a fresh nonce; use it before asking for another.
        if (($this->nonces[$account->directory_url] ?? []) !== []) {
            return array_pop($this->nonces[$account->directory_url]);
        }
        $response = $this->http()->timeout(10)->connectTimeout(5)->head($this->directory($account->directory_url)['newNonce']);
        $nonce = $response->header('Replay-Nonce');
        if (! $response->successful() || ! is_string($nonce) || $nonce === '') {
            throw new RuntimeException('The ACME server did not provide a replay nonce.');
        }

        return $nonce;
    }

    /** @return array{crv:string,kty:string,x:string,y:string} */
    private function jwk(AcmeAccount $account): array
    {
        $details = openssl_pkey_get_details(openssl_pkey_get_private($account->private_key_ciphertext));
        if (! is_array($details) || ! isset($details['ec']['x'], $details['ec']['y'])) {
            throw new RuntimeException('The stored ACME account key is invalid.');
        }

        return [
            'crv' => 'P-256',
            'kty' => 'EC',
            'x' => $this->base64Url($this->p256Coordinate($details['ec']['x'])),
            'y' => $this->base64Url($this->p256Coordinate($details['ec']['y'])),
        ];
    }

    private function thumbprint(AcmeAccount $account): string
    {
        return $this->base64Url(hash('sha256', json_encode($this->jwk($account), JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES), true));
    }

    private function p256Coordinate(string $coordinate): string
    {
        if ($coordinate === '' || strlen($coordinate) > 32) {
            throw new RuntimeException('The stored ACME account key has an invalid P-256 coordinate.');
        }

        return str_pad($coordinate, 32, "\0", STR_PAD_LEFT);
    }

    private function newPrivateKey(): string
    {
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        if ($key === false || ! openssl_pkey_export($key, $pem)) {
            throw new RuntimeException('Unable to generate an ACME account key.');
        }

        return $pem;
    }

    /** @param list<string> $names @return array{string,string} */
    private function certificateRequest(array $names): array
    {
        $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        if ($key === false || ! openssl_pkey_export($key, $privateKey)) {
            throw new RuntimeException('Unable to generate the managed certificate key.');
        }
        $configPath = tempnam(sys_get_temp_dir(), 'cdnf-acme-');
        if ($configPath === false) {
            throw new RuntimeException('Unable to allocate temporary CSR configuration.');
        }
        try {
            $san = implode(',', array_map(fn (string $name, int $index): string => 'DNS.'.($index + 1).' = '.$name, $names, array_keys($names)));
            file_put_contents($configPath, "[req]\ndistinguished_name=dn\nreq_extensions=req_ext\nprompt=no\n[dn]\nCN={$names[0]}\n[req_ext]\nsubjectAltName=@alt_names\n[alt_names]\n".str_replace(',', "\n", $san)."\n");
            $csr = openssl_csr_new(['commonName' => $names[0]], $key, ['config' => $configPath, 'req_extensions' => 'req_ext', 'digest_alg' => 'sha256']);
            if ($csr === false || ! openssl_csr_export($csr, $csrPem)) {
                throw new RuntimeException('Unable to create the managed certificate request.');
            }
        } finally {
            @unlink($configPath);
        }
        $der = base64_decode(preg_replace('/-----(?:BEGIN|END) CERTIFICATE REQUEST-----|\s/', '', $csrPem), true);
        if ($der === false) {
            throw new RuntimeException('Unable to encode the managed certificate request.');
        }

        return [$privateKey, $der];
    }

    private function ecdsaDerToRaw(string $der): string
    {
        $offset = 2;
        if (ord($der[1]) > 0x80) {
            $offset = 2 + (ord($der[1]) & 0x7F);
        }
        if (($der[$offset] ?? '') !== "\x02") {
            throw new RuntimeException('Unable to encode the ACME signature.');
        }
        $rLength = ord($der[$offset + 1]);
        $r = substr($der, $offset + 2, $rLength);
        $offset += 2 + $rLength;
        $sLength = ord($der[$offset + 1]);
        $s = substr($der, $offset + 2, $sLength);

        return str_pad(ltrim($r, "\0"), 32, "\0", STR_PAD_LEFT).str_pad(ltrim($s, "\0"), 32, "\0", STR_PAD_LEFT);
    }

    private function base64Url(string $value): string
    {
        return rtrim(strtr(base64_encode($value), '+/', '-_'), '=');
    }

    private function http(): PendingRequest
    {
        return Http::withOptions(['verify' => (bool) config('services.acme.verify_tls')]);
    }
}
