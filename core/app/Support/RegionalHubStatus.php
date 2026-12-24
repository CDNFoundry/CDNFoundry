<?php

namespace App\Support;

use App\Models\ChangeLogSegment;
use App\Models\Edge;
use Illuminate\Database\Eloquent\Builder;

/**
 * What the admin panel shows about a regional hub, read from what the hub and the agents last reported. It reads the
 * reports only: Fleet owns the hubs an agent is offered, and nothing here changes a hub or an agent.
 */
final class RegionalHubStatus
{
    /**
     * A hub may trail a segment that was published less than this long ago without being reported as behind. A hub
     * reports every 30 seconds, so two minutes allows a few missed reports and still shows a stalled hub quickly.
     */
    public const BEHIND_GRACE_SECONDS = 120;

    /** The sequence of the newest segment that is published, or null when none is. */
    public static function newestPublishedSequence(): ?int
    {
        $sequence = ChangeLogSegment::query()->whereNotNull('published_at')->max('last_sequence');

        return $sequence === null ? null : (int) $sequence;
    }

    /** The newest published segment that is older than the grace period, which every healthy hub has verified. */
    private static function settledSequence(): ?int
    {
        $sequence = ChangeLogSegment::query()->whereNotNull('published_at')
            ->where('published_at', '<=', now()->subSeconds(self::BEHIND_GRACE_SECONDS))->max('last_sequence');

        return $sequence === null ? null : (int) $sequence;
    }

    /**
     * Hub names by edge ID, read once per request. Hubs are few, one or two per region.
     *
     * @return array<string, string>
     */
    public static function hubNames(): array
    {
        return once(fn (): array => Edge::withHubs()->where('kind', Edge::KIND_HUB)->pluck('name', 'id')->all());
    }

    /** What the **Reads from** column shows for a PoP. */
    public static function sourceLabel(Edge $edge): string
    {
        $source = $edge->change_log_source;

        return match (true) {
            $source === null => 'Not reported',
            $source === Edge::CHANGE_LOG_SOURCE_CONTROL => 'Control',
            isset(self::hubNames()[$source]) => self::hubNames()[$source],
            default => 'Unknown',
        };
    }

    /**
     * The PoPs whose agent reported this hub as its source within the heartbeat freshness window.
     *
     * @return Builder<Edge>
     */
    public static function readers(Edge $hub): Builder
    {
        $fresh = app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds');

        return Edge::query()->where('change_log_source', (string) $hub->getKey())
            ->where('change_log_source_reported_at', '>=', now()->subSeconds($fresh));
    }

    /**
     * Enabled PoPs in the hub's region: its Fleet region when it has one, the region Fleet offers the hub to, and its
     * continent for a hub enrolled before Fleet sent a region.
     */
    public static function regionPopCount(Edge $hub): int
    {
        $query = Edge::query()->where('enabled', true);

        return ($hub->region === null || $hub->region === ''
            ? $query->where('continent_code', $hub->continent_code)
            : $query->where('region', $hub->region))->count();
    }

    /**
     * @return list<array{text: string, fix: string}>
     */
    public static function problems(Edge $hub): array
    {
        $problems = [];
        $settled = self::settledSequence();
        $verified = $hub->change_log_verified_sequence;
        if ($settled !== null && ($verified === null || (int) $verified < $settled)) {
            $problems[] = [
                'text' => 'Hub is behind the change log',
                'fix' => 'It has verified sequence '.($verified === null ? 'none' : number_format((int) $verified)).' and the newest published segment ends at '.number_format($settled).'. Read the hub log for a refused segment or an upstream failure.',
            ];
        }
        if ($hub->enabled && ! $hub->drained && self::readers($hub)->doesntExist() && ($pops = self::regionPopCount($hub)) > 0) {
            $problems[] = [
                'text' => 'No edge reads from this hub',
                'fix' => $pops === 1
                    ? 'One edge in this region should read from it. Check the hub list Fleet gave that edge and the hub address.'
                    : "{$pops} edges in this region should read from it. Check the hub lists Fleet gave them and the hub address.",
            ];
        }

        return $problems;
    }
}
