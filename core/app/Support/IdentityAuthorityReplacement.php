<?php

namespace App\Support;

use App\Models\Edge;
use RuntimeException;

/** Who has followed which step while the edge identity authority is being replaced. */
final class IdentityAuthorityReplacement
{
    /** The host's identity still comes from the authority that is being replaced. */
    public const OLD = 'old';

    /** The host has moved, or there is nothing to move. */
    public const NEW = 'new';

    /** @return array<string, mixed> */
    public static function status(): array
    {
        $certificates = EdgeCertificateAuthority::certificates();
        $checksum = EdgeCertificateAuthority::documentChecksum();
        $hosts = Edge::withHubs()->where('enabled', true)->whereNotNull('registered_at')->whereNull('identity_revoked_at')
            ->orderBy('name')->get(['id', 'name', 'kind', 'agent_version', 'last_heartbeat_at', 'identity_certificate', 'identity_authorities_checksum'])
            ->map(fn (Edge $edge): array => [
                'id' => $edge->id, 'name' => $edge->name, 'kind' => $edge->kind, 'agent_version' => $edge->agent_version,
                'last_heartbeat_at' => $edge->last_heartbeat_at?->toIso8601String(),
                'authority' => EdgeCertificateAuthority::signerOf($edge->identity_certificate),
                'informed' => $edge->identity_authorities_checksum === $checksum,
            ]);

        return [
            'replacing' => count($certificates) === 2,
            'issuer' => EdgeCertificateAuthority::issuesFromNext() ? 'next' : 'current',
            'authorities' => array_map(fn (string $certificate): array => [
                'fingerprint' => EdgeCertificateAuthority::fingerprint($certificate),
                'expires_at' => date(DATE_ATOM, (int) (openssl_x509_parse($certificate)['validTo_time_t'] ?? 0)),
            ], $certificates),
            'hosts' => $hosts->all(),
            'not_informed' => $hosts->where('informed', false)->pluck('name')->values()->all(),
            'on_current' => $hosts->where('authority', 'current')->pluck('name')->values()->all(),
            'on_next' => $hosts->where('authority', 'next')->pluck('name')->values()->all(),
        ];
    }

    /** For the panel, which must open without the authority's files too. */
    public static function running(): bool
    {
        try {
            return EdgeCertificateAuthority::replacing();
        } catch (RuntimeException) {
            return false;
        }
    }

    /** For the panel: null outside a replacement and for a host without an identity. */
    public static function of(Edge $edge): ?string
    {
        if (blank($edge->identity_certificate) || ! self::running()) {
            return null;
        }

        return EdgeCertificateAuthority::signerOf($edge->identity_certificate) === 'next' ? self::NEW : self::OLD;
    }
}
