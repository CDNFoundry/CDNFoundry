<?php

namespace App\Support\Internet;

use App\Models\NetworkEvent;
use App\Models\NetworkRoute;
use App\Models\NetworkTarget;
use Illuminate\Support\Facades\DB;

/** Compares what a collection sees now with what it saw before, and keeps the difference as events. */
final class RouteObserver
{
    /** An upstream counts as gained or lost when it carried this share of the paths and now carries almost none. */
    private const MAIN_UPSTREAM_SHARE = 10;

    private const FLAPS = 4;

    /** @param array<string, mixed> $observation as RoutingSources::read() returns it */
    public static function record(NetworkTarget $target, string $source, array $observation): NetworkRoute
    {
        return DB::transaction(function () use ($target, $source, $observation): NetworkRoute {
            NetworkTarget::query()->lockForUpdate()->findOrFail($target->id);
            $before = $target->routes()->where('source', $source)->orderByDesc('id')->first();
            $now = now();
            $values = [...$observation, 'last_seen_at' => $now];
            unset($values['observed_at']);
            // A name can move to an address in another network. That is a different route and not a change of the old one.
            $events = $before === null || $before->resource !== $observation['resource'] ? [] : self::changes($before, $observation);
            if ($before !== null && $before->resource === $observation['resource'] && $events === []) {
                $before->update($values);

                return $before;
            }
            foreach ($events as [$kind, $detail]) {
                $target->events()->create(['source' => $source, 'kind' => $kind, 'resource' => $observation['resource'], 'detail' => $detail, 'occurred_at' => $now]);
            }
            self::noteFlapping($target, $source, $observation['resource']);

            return $target->routes()->create([...$values, 'source' => $source, 'observed_at' => $now]);
        });
    }

    /** @return list<array{0: string, 1: array<string, mixed>}> */
    private static function changes(NetworkRoute $before, array $now): array
    {
        $events = [];
        if ($before->state !== $now['state']) {
            return [[$now['state'] === 'announced' ? 'announced' : 'withdrawn', ['origins' => $now['state'] === 'announced' ? $now['origins'] : $before->origins]]];
        }
        if (self::differ($before->origins, $now['origins'])) {
            $events[] = ['origin_changed', ['before' => $before->origins, 'after' => $now['origins']]];
        }
        $main = fn (array $rows): array => array_column(array_filter($rows, fn (array $row): bool => $row['share'] >= self::MAIN_UPSTREAM_SHARE), 'asn');
        $lost = array_values(array_diff($main($before->upstreams), array_column($now['upstreams'], 'asn')));
        $gained = array_values(array_diff($main($now['upstreams']), array_column($before->upstreams, 'asn')));
        if ($lost !== [] || $gained !== []) {
            $events[] = ['path_changed', ['gained' => $gained, 'lost' => $lost]];
        }
        foreach (['network_added' => array_diff($now['networks'], $before->networks), 'network_removed' => array_diff($before->networks, $now['networks'])] as $kind => $networks) {
            if ($networks !== []) {
                $events[] = [$kind, ['networks' => array_slice(array_values($networks), 0, 20), 'count' => count($networks)]];
            }
        }
        if ($before->rpki_state !== $now['rpki_state'] && $before->rpki_state !== null && $now['rpki_state'] !== null) {
            $events[] = ['rpki_changed', ['before' => $before->rpki_state, 'after' => $now['rpki_state']]];
        }

        return $events;
    }

    private static function differ(array $before, array $now): bool
    {
        sort($before);
        sort($now);

        return $before !== $now;
    }

    private static function noteFlapping(NetworkTarget $target, string $source, string $resource): void
    {
        $recent = fn () => $target->events()->where('source', $source)->where('resource', $resource);
        $changes = $recent()->whereIn('kind', ['announced', 'withdrawn', 'origin_changed'])->where('occurred_at', '>=', now()->subDay())->count();
        if ($changes >= self::FLAPS && ! $recent()->where('kind', 'flapping')->where('occurred_at', '>=', now()->subDay())->exists()) {
            NetworkEvent::query()->create(['network_target_id' => $target->id, 'source' => $source, 'kind' => 'flapping', 'resource' => $resource, 'detail' => ['changes' => $changes, 'hours' => 24], 'occurred_at' => now()]);
        }
    }
}
