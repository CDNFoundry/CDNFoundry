<?php

namespace App\Support;

use App\Models\Edge;
use Illuminate\Support\Facades\Schema;
use RuntimeException;

/**
 * The artifact signing key and APP_KEY must be two keys: one leak would otherwise open both the stored secrets and what edges
 * accept. Without a signing key of its own an installation signs with APP_KEY. A new production installation is refused in that
 * state. One whose edges already trust that key goes on and is told to rotate, because changing the key under them would make
 * every edge refuse updates.
 */
final class SigningKeySeparation
{
    /** The value in .env.prod.example. */
    public const TEMPLATE_VALUE = 'replace-with-a-separate-high-entropy-signing-seed';

    /** Null when the signing key is a key of its own, otherwise what is wrong with it. */
    public static function problem(): ?string
    {
        $key = (string) config('edge.artifact_signing_key');

        return match (true) {
            ! config('edge.artifact_signing_key_set') => 'EDGE_ARTIFACT_SIGNING_KEY is not set, so artifacts are signed with APP_KEY',
            hash_equals((string) config('app.key'), $key) => 'EDGE_ARTIFACT_SIGNING_KEY has the same value as APP_KEY',
            $key === self::TEMPLATE_VALUE => 'EDGE_ARTIFACT_SIGNING_KEY still has the value of the template',
            default => null,
        };
    }

    /** Every installation runs its migrations before it starts, so this is where a new one stops. */
    public static function commandStarting(?string $command): void
    {
        if ($command !== 'migrate' || ! app()->isProduction() || ($problem = self::problem()) === null || self::edgesTrustTheKey()) {
            return;
        }

        throw new RuntimeException($problem.'. Set it to a separate value, for example from `openssl rand -hex 32`, and run the migration again.');
    }

    private static function edgesTrustTheKey(): bool
    {
        return Schema::hasTable('edges') && Edge::withHubs()->whereNotNull('registered_at')->exists();
    }
}
