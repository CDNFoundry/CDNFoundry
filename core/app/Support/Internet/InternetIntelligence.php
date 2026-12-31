<?php

namespace App\Support\Internet;

use App\Models\EdgeTask;
use App\Models\NetworkEvent;
use App\Models\NetworkIncident;
use App\Models\NetworkMeasurement;
use App\Models\NetworkRoute;
use App\Models\NetworkTarget;
use App\Models\User;
use App\Support\PlatformSettings;
use Illuminate\Http\Exceptions\ThrottleRequestsException;
use Illuminate\Support\Facades\RateLimiter;

/** The switches and limits of Internet Intelligence. */
final class InternetIntelligence
{
    public const MAX_TARGETS = 50;

    /** The most questions one reading of a target's routing asks. */
    public const QUESTIONS_PER_READING = 5;

    public static function enabled(): bool
    {
        return app(PlatformSettings::class)->valueOrDefault('internet', 'enabled') === true;
    }

    public static function publicSources(): bool
    {
        return self::enabled() && app(PlatformSettings::class)->valueOrDefault('internet', 'public_sources') === true;
    }

    public static function requireEnabled(): void
    {
        abort_unless(self::enabled(), 403, 'Internet Intelligence is turned off.');
    }

    public static function setting(string $key): int
    {
        return (int) app(PlatformSettings::class)->valueOrDefault('internet', $key);
    }

    public static function throttle(User $user): void
    {
        $key = "internet-intelligence:{$user->id}";
        if (RateLimiter::tooManyAttempts($key, self::setting('requests_per_minute'))) {
            $wait = RateLimiter::availableIn($key);
            throw new ThrottleRequestsException("Too many requests. Try again in {$wait} seconds.", headers: ['Retry-After' => $wait]);
        }
        RateLimiter::hit($key);
    }

    /** Minutes between two readings of a target's routing: hourly, or slower when the targets share the daily questions. */
    public static function routingInterval(): int
    {
        // A fifth of the questions stays free for what an administrator asks by hand.
        $budget = max(1, (int) (self::setting('public_questions_per_day') * 0.8));

        return max(60, (int) ceil(NetworkTarget::query()->where('enabled', true)->count() * self::QUESTIONS_PER_READING * 1440 / $budget));
    }

    /** Delete one batch of history past its age limit. The newest route of each source stays, because it is the present state. */
    public static function prune(int $batch): int
    {
        $before = now()->subDays(self::setting('retention_days'));
        $deleted = NetworkMeasurement::query()->whereIn('id', NetworkMeasurement::query()->where('created_at', '<', $before)->orderBy('created_at')->limit($batch)->pluck('id'))->delete();
        $deleted = max($deleted, NetworkEvent::query()->whereIn('id', NetworkEvent::query()->where('occurred_at', '<', $before)->orderBy('occurred_at')->limit($batch)->pluck('id'))->delete());
        $deleted = max($deleted, NetworkIncident::query()->whereIn('id', NetworkIncident::query()->where('status', 'recovered')->where('recovered_at', '<', $before)->limit($batch)->pluck('id'))->delete());
        $deleted = max($deleted, NetworkRoute::query()->whereIn('id', NetworkRoute::query()->where('last_seen_at', '<', $before)
            ->whereExists(fn ($newer) => $newer->from('network_routes as newer')->whereColumn('newer.network_target_id', 'network_routes.network_target_id')
                ->whereColumn('newer.source', 'network_routes.source')->whereColumn('newer.id', '>', 'network_routes.id')->selectRaw('1'))
            ->limit($batch)->pluck('id'))->delete());

        // The result is kept on the measurement, so the finished delivery is only needed for a repeated answer.
        return max($deleted, EdgeTask::query()->whereIn('id', EdgeTask::query()->where('type', MeasurementData::TASK)->whereIn('status', ['succeeded', 'failed'])
            ->where('updated_at', '<', now()->subDay())->limit($batch)->pluck('id'))->delete());
    }
}
