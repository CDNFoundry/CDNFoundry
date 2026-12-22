<?php

namespace App\Support;

use Illuminate\Cache\Lock;
use Illuminate\Support\Facades\Cache;
use Throwable;

/**
 * Several application nodes against one database and one Valkey. Every node runs a scheduler, and a lease in Valkey elects the
 * one whose due events run. When its node is lost the lease expires and another scheduler takes it, so scheduled work is back
 * within one lease and one minute.
 */
final class Cluster
{
    public const LEASE = 'scheduler:leader';

    public static function enabled(): bool
    {
        return (string) config('cluster.node') !== '';
    }

    /** The control host keeps the local files, so work that writes or reads them runs there only. */
    public static function isApplicationNode(): bool
    {
        return self::enabled() && config('cluster.kind') === 'application';
    }

    /** Takes the lease when it is free, or renews it when this node holds it. An unreadable Valkey elects nobody. */
    public static function leads(): bool
    {
        if (! self::enabled()) {
            return true;
        }
        try {
            $seconds = (int) config('cluster.scheduler_lease_seconds');
            /** @var Lock $lock */
            $lock = Cache::lock(self::LEASE, $seconds, (string) config('cluster.node'));

            return $lock->get() || $lock->refresh($seconds);
        } catch (Throwable $exception) {
            report($exception);

            return false;
        }
    }

    /** Runs every ten seconds on every node: records that this scheduler is alive, and renews or claims the lease. */
    public static function tick(): void
    {
        Cache::put(self::tickKey(), now()->toIso8601String(), now()->addMinutes(10));
        if (ControlPlane::mayRun()) {
            self::leads();
        }
    }

    public static function tickKey(): string
    {
        return 'operations:scheduler_tick:'.config('cluster.node');
    }
}
