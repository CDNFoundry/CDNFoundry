<?php

namespace App\Octane;

use App\Support\ControlPlane;
use App\Support\OriginData;
use App\Support\RecordDetail;
use App\Support\UsageDatabase;
use Illuminate\Foundation\Application;

/**
 * Gives a long-lived Octane worker the isolation a PHP-FPM process has by ending: the application's static memos and
 * the database and Valkey connections are released before and after every request. Static properties that hold only
 * data read from files of the release are listed in OctaneStateTest and stay.
 */
final class ResetWorkerState
{
    public function handle(object $event): void
    {
        self::statics();
        // Connections are opened again by the next request, so a restarted or promoted PostgreSQL or Valkey is used at once.
        if (isset($event->sandbox) && $event->sandbox instanceof Application) {
            self::connections($event->sandbox);
        }
    }

    public static function statics(): void
    {
        RecordDetail::forget();
        OriginData::releaseResolutions();
        ControlPlane::forgetFence();
        UsageDatabase::forgetFailure();
    }

    public static function connections(Application $app): void
    {
        if ($app->resolved('db')) {
            $database = $app->make('db');
            foreach ($database->getConnections() as $name => $connection) {
                // SQLite is a file or memory of this process, not a server session that can go stale.
                if ($connection->getDriverName() !== 'sqlite') {
                    // Purged, not only disconnected, so a transaction a failed request left open is not carried over.
                    $database->purge($name);
                }
            }
        }
        if ($app->resolved('redis')) {
            $redis = $app->make('redis');
            foreach (array_keys($redis->connections() ?? []) as $name) {
                $redis->purge($name);
            }
        }
    }
}
