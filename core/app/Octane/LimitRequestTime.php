<?php

namespace App\Octane;

use Laravel\Octane\Events\RequestReceived;

/**
 * Ends a worker whose request runs past the limit; Swoole starts another in its place.
 *
 * Octane's own limit is a timer in the Swoole master process. That timer also keeps the server from exiting, so every
 * stop, and so every deploy, would last the whole grace period. An alarm in the worker has no such effect.
 */
class LimitRequestTime
{
    public function handle(object $event): void
    {
        $seconds = $event instanceof RequestReceived ? (int) $event->sandbox->make('config')->get('octane.request_time_limit') : 0;
        if ($seconds > 0) {
            // The default action of the signal ends the process, also while it waits on a socket.
            pcntl_signal(SIGALRM, SIG_DFL);
        }
        pcntl_alarm($seconds);
    }
}
