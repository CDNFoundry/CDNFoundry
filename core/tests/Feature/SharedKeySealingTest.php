<?php

namespace Tests\Feature;

use App\Models\Domain;
use App\Models\DomainEdgeCell;
use App\Models\Edge;
use App\Models\TlsCertificate;
use App\Models\TlsKeyEpoch;
use App\Support\EdgeCertificateAuthority;
use App\Support\EdgeKeyEnvelope;
use App\Support\PlatformSettings;
use App\Support\SharedKeyEpochs;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Tests\TestCase;

class SharedKeySealingTest extends TestCase
{
    use RefreshDatabase;

    private const SECRET_ONE = "-----BEGIN PRIVATE KEY-----\nFIRSTSECRET\n-----END PRIVATE KEY-----";

    private const SECRET_TWO = "-----BEGIN PRIVATE KEY-----\nSECONDSECRET\n-----END PRIVATE KEY-----";

    public function test_a_revoked_host_can_open_no_key_issued_after_its_revocation(): void
    {
        app(PlatformSettings::class)->update('certificates', ['tls_shared_key_sealing' => true]);
        [$revoked, $revokedKey] = $this->enroll('revoked-host');
        [$kept, $keptKey] = $this->enroll('kept-host');
        $domain = Domain::query()->create(['name' => 'shared.test', 'display_name' => 'Shared', 'lifecycle_state' => 'active', 'revision' => 1, 'nameservers_verified_at' => now()]);
        foreach ([$revoked, $kept] as $edge) {
            $cell = $edge->cells()->create(['slot' => 1, 'status' => 'ready']);
            DomainEdgeCell::query()->create(['domain_id' => $domain->id, 'edge_id' => $edge->id, 'replica' => 1, 'active_cell_id' => $cell->id, 'desired_revision' => 1, 'state' => 'active']);
        }
        $first = $this->certificate($domain, self::SECRET_ONE);

        // Before the revocation the host holds the epoch and opens the key, and the envelope is made once for everyone.
        $envelope = $this->fetchShared($revoked, $first)->json('data');
        $this->assertSame('shared', $envelope['format']);
        $epochs = $this->fetchEpochs($revoked)->json('data.epochs');
        $revokedEpochKeys = collect($epochs)->mapWithKeys(fn (array $epoch): array => [$epoch['epoch_id'] => $this->open($epoch['envelope'], $revokedKey, $revoked->id, 'key-epoch-'.$epoch['epoch_id'])]);
        $this->assertSame(self::SECRET_ONE, $this->open($envelope, $revokedEpochKeys[$envelope['epoch_id']], 'epoch:'.$envelope['epoch_id'], $first->id));
        $this->assertSame($envelope, $this->fetchShared($kept, $first)->json('data'), 'one sealed key serves every host');
        $this->assertSame(1, TlsKeyEpoch::query()->count());

        // Revocation rotates the shared key and shuts the host out of the channel that hands epochs out.
        $revoked->update(['identity_hash' => null, 'identity_certificate' => null, 'identity_certificate_serial' => null, 'identity_revoked_at' => now(), 'registered_at' => null]);
        $this->assertSame(2, TlsKeyEpoch::query()->count());
        $this->withHeaders($this->headers($revoked))->getJson('/edge/v1/key-epochs')->assertUnauthorized();

        $second = $this->certificate($domain, self::SECRET_TWO);
        $afterwards = $this->fetchShared($kept, $second)->json('data');
        $this->assertNotSame($envelope['epoch_id'], $afterwards['epoch_id']);
        $keptEpochs = collect($this->fetchEpochs($kept)->json('data.epochs'))
            ->mapWithKeys(fn (array $epoch): array => [$epoch['epoch_id'] => $this->open($epoch['envelope'], $keptKey, $kept->id, 'key-epoch-'.$epoch['epoch_id'])]);
        $this->assertSame(self::SECRET_TWO, $this->open($afterwards, $keptEpochs[$afterwards['epoch_id']], 'epoch:'.$afterwards['epoch_id'], $second->id));

        // Every epoch the revoked host ever held, tried against the newer key, opens nothing.
        foreach ($revokedEpochKeys as $privateKey) {
            $this->assertNull($this->open($afterwards, $privateKey, 'epoch:'.$afterwards['epoch_id'], $second->id));
        }
        $this->assertNotContains($afterwards['epoch_id'], $revokedEpochKeys->keys()->all());
    }

    public function test_a_host_that_does_not_ask_for_shared_sealing_keeps_receiving_its_own_envelope(): void
    {
        [$edge, $key] = $this->enroll('older-host');
        $domain = Domain::query()->create(['name' => 'older.test', 'display_name' => 'Older', 'lifecycle_state' => 'active', 'revision' => 1, 'nameservers_verified_at' => now()]);
        $cell = $edge->cells()->create(['slot' => 1, 'status' => 'ready']);
        DomainEdgeCell::query()->create(['domain_id' => $domain->id, 'edge_id' => $edge->id, 'replica' => 1, 'active_cell_id' => $cell->id, 'desired_revision' => 1, 'state' => 'active']);
        $certificate = $this->certificate($domain, self::SECRET_ONE);

        // The switch is off: a request for the shared format still answers the per-host envelope.
        $off = $this->withHeaders($this->headers($edge))->getJson("/edge/v1/certificates/{$certificate->id}/key?format=shared")->assertOk()->json('data');
        $this->assertArrayNotHasKey('format', $off);
        $this->assertSame(self::SECRET_ONE, $this->open($off, $key, $edge->id, $certificate->id));
        $this->withHeaders($this->headers($edge))->getJson('/edge/v1/key-epochs')->assertNotFound();

        // The switch is on: an agent that sends no format still gets the per-host envelope.
        app(PlatformSettings::class)->update('certificates', ['tls_shared_key_sealing' => true]);
        $legacy = $this->withHeaders($this->headers($edge))->getJson("/edge/v1/certificates/{$certificate->id}/key")->assertOk()->json('data');
        $this->assertSame(self::SECRET_ONE, $this->open($legacy, $key, $edge->id, $certificate->id));
        $this->assertSame(0, TlsKeyEpoch::query()->count());
    }

    public function test_the_shared_key_rotates_on_schedule_and_unused_epochs_are_removed(): void
    {
        app(PlatformSettings::class)->update('certificates', ['tls_shared_key_sealing' => true, 'tls_key_epoch_rotation_days' => 7]);
        $first = SharedKeyEpochs::current();
        $this->assertSame($first->id, SharedKeyEpochs::current()->id);
        $this->travel(8)->days();
        $second = SharedKeyEpochs::current();
        $this->assertNotSame($first->id, $second->id);
        $this->assertSame('scheduled', $second->reason);
        $this->assertSame(1, SharedKeyEpochs::prune());
        $this->assertSame([$second->id], TlsKeyEpoch::query()->pluck('id')->all());
    }

    /** @return array{Edge,string} */
    private function enroll(string $name): array
    {
        $edge = Edge::query()->create(['name' => $name, 'country_code' => 'SG', 'continent_code' => 'AS']);
        $privateKey = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
        openssl_pkey_export($privateKey, $identityKey);
        $request = openssl_csr_new(['commonName' => $edge->id], $privateKey, ['digest_alg' => 'sha256']);
        openssl_csr_export($request, $csr);
        $signed = EdgeCertificateAuthority::sign($csr, $edge->id);
        $edge->update(['identity_certificate' => $signed['certificate'], 'identity_certificate_serial' => $signed['serial'], 'identity_certificate_expires_at' => now()->addDay()]);
        $this->certificates[$edge->id] = $signed['certificate'];
        $this->serials[$edge->id] = $signed['serial'];

        return [$edge->refresh(), $identityKey];
    }

    /** @var array<string, string> */
    private array $certificates = [];

    /** @var array<string, string> */
    private array $serials = [];

    private function headers(Edge $edge): array
    {
        return ['X-Edge-Proxy-Secret' => config('edge.proxy_secret'), 'X-Edge-Certificate-Verify' => 'SUCCESS',
            'X-Edge-Certificate-Serial' => $this->serials[$edge->id], 'X-Edge-Certificate-Pem' => rawurlencode($this->certificates[$edge->id])];
    }

    private function certificate(Domain $domain, string $secret): TlsCertificate
    {
        return $domain->tlsCertificates()->create([
            'kind' => 'custom', 'status' => 'active', 'certificate_pem' => 'cert', 'chain_pem' => '', 'private_key_ciphertext' => $secret,
            'names' => [$domain->name], 'fingerprint_sha256' => bin2hex(random_bytes(32)), 'not_before' => now()->subDay(), 'expires_at' => now()->addMonth(),
        ]);
    }

    private function fetchShared(Edge $edge, TlsCertificate $certificate)
    {
        return $this->withHeaders($this->headers($edge))->getJson("/edge/v1/certificates/{$certificate->id}/key?format=shared")->assertOk();
    }

    private function fetchEpochs(Edge $edge)
    {
        return $this->withHeaders($this->headers($edge))->getJson('/edge/v1/key-epochs')->assertOk();
    }

    /** Opens an envelope the way the agent does; null when the key does not fit. */
    private function open(array $envelope, string $privateKeyPem, string $edgeId, string $certificateId): ?string
    {
        $spki = hex2bin('3059301306072a8648ce3d020106082a8648ce3d030107034200').base64_decode($envelope['ephemeral_public_key']);
        $peer = "-----BEGIN PUBLIC KEY-----\n".chunk_split(base64_encode($spki), 64, "\n").'-----END PUBLIC KEY-----';
        $shared = openssl_pkey_derive($peer, $privateKeyPem);
        $context = EdgeKeyEnvelope::context($edgeId, $certificateId);
        $sealed = base64_decode($envelope['ciphertext']);
        $plain = openssl_decrypt(substr($sealed, 0, -16), 'aes-256-gcm', hash_hkdf('sha256', $shared, 32, $context), OPENSSL_RAW_DATA, base64_decode($envelope['nonce']), substr($sealed, -16), $context);

        return $plain === false ? null : $plain;
    }
}
