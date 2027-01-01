<?php

// Starts (`on`) or ends (`off`) a replacement of the edge identity authority in the disposable browser stack: two real
// authorities on its tmpfs, one edge with an identity from the next one and one from the current one.
use App\Models\Edge;
use App\Support\EdgeCertificateAuthority;

$directory = dirname((string) config('edge.identity_ca_certificate'));
if (getenv('STEP') === 'off') {
    array_map('unlink', glob($directory.'/*') ?: []);
    Edge::withHubs()->update(['identity_certificate' => null]);

    return;
}
@mkdir($directory);
$authority = function (string $name): array {
    $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
    openssl_x509_export(openssl_csr_sign(openssl_csr_new(['commonName' => $name], $key, ['digest_alg' => 'sha256']), null, $key, 2, ['digest_alg' => 'sha256'], 1), $certificate);
    openssl_pkey_export($key, $private);

    return [$certificate, $private];
};
$enrol = function (string $edge, string $issuer): void {
    config(['edge.identity_issuer' => $issuer]);
    $edge = Edge::query()->where('name', $edge)->firstOrFail();
    $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
    $request = openssl_csr_new(['commonName' => $edge->id], $key, ['digest_alg' => 'sha256']);
    openssl_csr_export($request, $pem);
    $edge->update(['identity_certificate' => EdgeCertificateAuthority::sign($pem, $edge->id)['certificate']]);
};
[$current, $next] = [$authority('Browser current'), $authority('Browser next')];
file_put_contents(config('edge.identity_ca_certificate'), $current[0].$next[0]);
file_put_contents(config('edge.identity_ca_private_key'), $current[1]);
file_put_contents(config('edge.identity_next_ca_private_key'), $next[1]);
$enrol('edge-frankfurt-a', 'next');
$enrol('edge-with-a-very-long-point-of-presence-name', 'current');
