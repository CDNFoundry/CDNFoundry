<?php

namespace App\Actions;

use App\Jobs\PublishChangeLogSegments;
use App\Models\Edge;
use App\Support\ComputedPlacement;
use App\Support\GeoVocabulary;
use App\Support\PlacementLayout;

/**
 * Writes what a host needs to know about itself to the change log: the country its public header shows, whether it
 * serves traffic, and the cells each pool has on it. A country change is one entry, not a new artifact for every domain on the host. A host that is not
 * serving (disabled, drained, or without an identity) computes no placement from the log.
 */
final class AppendEdgeLocationEntries
{
    public const KIND = 'edge_location';

    /** @return array{kind: string, key: string, body: array<string, mixed>} */
    public static function object(Edge $edge): array
    {
        return ['kind' => self::KIND, 'key' => (string) $edge->id, 'body' => [
            // The pool assignment the panel holds. The host's own environment only lists its cell slots.
            'cells' => (object) PlacementLayout::cellsOf((string) $edge->id),
            'edge_id' => (string) $edge->id,
            'country_code' => GeoVocabulary::isCountry($edge->country_code) ? (string) $edge->country_code : '',
            'serving' => $edge->kind === Edge::KIND_POP && (bool) $edge->enabled && ! (bool) $edge->drained && $edge->identity_revoked_at === null,
        ]];
    }

    /** Writes the location of every host. A global reconcile and a recompile do this before the first domain. */
    public static function all(): int
    {
        $objects = Edge::query()->orderBy('id')->get()->map(fn (Edge $edge): array => self::object($edge))->all();

        return AppendChangeLogEntries::execute($objects);
    }

    /** Called when a host is saved or removed. It does nothing while placement is not published. */
    public static function changed(Edge $edge, bool $removed = false): void
    {
        if (! ComputedPlacement::publishing() || ($edge->kind ?? Edge::KIND_POP) !== Edge::KIND_POP) {
            return;
        }
        $appended = AppendChangeLogEntries::execute([$removed
            ? ['kind' => self::KIND, 'key' => (string) $edge->id, 'body' => null]
            : self::object($edge)]);
        if ($appended > 0) {
            PublishChangeLogSegments::dispatch()->afterCommit();
        }
    }
}
