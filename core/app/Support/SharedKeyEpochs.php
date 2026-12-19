<?php

namespace App\Support;

use App\Models\Edge;
use App\Models\TlsCertificate;
use App\Models\TlsKeyEpoch;
use Illuminate\Support\Facades\Cache;
use RuntimeException;

/**
 * Seals a certificate private key once, to the public half of a shared key (an epoch), instead of once per host.
 *
 * Every enrolled host fetches the private halves of the epochs over its own mTLS channel, sealed to its identity key, and
 * opens certificate keys with them. A new epoch is created on a schedule and whenever a host is revoked or removed, so a
 * host that lost its identity never receives the epoch that seals any key issued afterwards. The control plane still hands a
 * sealed key only to a host that serves the certificate's domain.
 */
final class SharedKeyEpochs
{
    public const ALGORITHM_FORMAT = 'shared';

    public static function enabled(): bool
    {
        return (bool) app(PlatformSettings::class)->valueOrDefault('certificates', 'tls_shared_key_sealing');
    }

    /** The epoch new keys are sealed to. A scheduled rotation happens here, on the next use after the epoch is old enough. */
    public static function current(): TlsKeyEpoch
    {
        $epoch = TlsKeyEpoch::query()->orderByDesc('id')->first();
        $days = (int) app(PlatformSettings::class)->valueOrDefault('certificates', 'tls_key_epoch_rotation_days');
        if ($epoch !== null && $epoch->created_at->gt(now()->subDays($days))) {
            return $epoch;
        }

        return self::rotate($epoch === null ? 'initial' : 'scheduled', $epoch?->id);
    }

    /** Called when a host loses its identity or is removed; does nothing while shared sealing has never been used. */
    public static function rotateAfterHostLoss(): void
    {
        if (TlsKeyEpoch::query()->exists()) {
            self::rotate('revocation');
        }
    }

    public static function rotate(string $reason, ?int $observedId = null): TlsKeyEpoch
    {
        return Cache::lock('tls-key-epoch-rotation', 30)->block(10, function () use ($reason, $observedId): TlsKeyEpoch {
            $latest = TlsKeyEpoch::query()->orderByDesc('id')->first();
            // Another worker rotated while this one waited for the lock.
            if ($reason !== 'revocation' && $latest !== null && $latest->id !== $observedId) {
                return $latest;
            }
            $key = openssl_pkey_new(['private_key_type' => OPENSSL_KEYTYPE_EC, 'curve_name' => 'prime256v1']);
            $details = $key === false ? false : openssl_pkey_get_details($key);
            if ($key === false || $details === false || ! openssl_pkey_export($key, $private)) {
                throw new RuntimeException('Unable to create a shared sealing key.');
            }

            return TlsKeyEpoch::query()->create(['public_key' => $details['key'], 'private_key_ciphertext' => $private, 'reason' => $reason]);
        });
    }

    /**
     * The certificate's private key sealed to the current epoch, made once and kept until the epoch changes.
     *
     * @return array{format:string,epoch_id:int,certificate_id:string,algorithm:string,ephemeral_public_key:string,nonce:string,ciphertext:string}
     */
    public static function sealed(TlsCertificate $certificate): array
    {
        $epoch = self::current();
        $stored = $certificate->shared_sealed_key;
        if ($certificate->shared_key_epoch_id === $epoch->id && is_array($stored)) {
            return $stored;
        }
        $envelope = [
            'format' => self::ALGORITHM_FORMAT, 'epoch_id' => $epoch->id,
            ...EdgeKeyEnvelope::seal($certificate->private_key_ciphertext, $epoch->public_key, self::context($epoch->id), $certificate->id),
        ];
        $certificate->forceFill(['shared_key_epoch_id' => $epoch->id, 'shared_sealed_key' => $envelope])->saveQuietly();

        return $envelope;
    }

    public static function context(int $epochId): string
    {
        return 'epoch:'.$epochId;
    }

    /**
     * Every epoch private key, each sealed to this host's identity key. A host asks only while it holds a certificate sealed
     * to an epoch it does not have.
     *
     * @return list<array{epoch_id:int,envelope:array<string,string>}>
     */
    public static function deliveryFor(Edge $edge): array
    {
        return TlsKeyEpoch::query()->orderBy('id')->get()->map(fn (TlsKeyEpoch $epoch): array => [
            'epoch_id' => $epoch->id,
            'envelope' => EdgeKeyEnvelope::seal($epoch->private_key_ciphertext, $edge->identity_certificate, $edge->id, 'key-epoch-'.$epoch->id),
        ])->all();
    }

    /** Removes epochs that no certificate is sealed to and that are not the current one. */
    public static function prune(): int
    {
        $current = TlsKeyEpoch::query()->max('id');
        $used = TlsCertificate::query()->whereNotNull('shared_key_epoch_id')->distinct()->pluck('shared_key_epoch_id');

        return TlsKeyEpoch::query()->where('id', '<', $current ?? 0)->whereNotIn('id', $used)->delete();
    }
}
