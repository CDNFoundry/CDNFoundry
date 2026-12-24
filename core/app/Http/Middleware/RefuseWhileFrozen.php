<?php

namespace App\Http\Middleware;

use App\Support\Protection\Freeze;
use Closure;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

/**
 * Refuses a changing API request early while the platform is frozen, before any side effect. The database guard is the
 * rule that cannot be forgotten; this one gives the caller a plain answer and stops work that only queues a job.
 */
class RefuseWhileFrozen
{
    public function handle(Request $request, Closure $next): Response
    {
        if (! $request->isMethodSafe() && ! in_array($request->method().' '.$request->route()?->uri(), Freeze::ROUTES_THAT_RUN, true) && Freeze::active()) {
            throw Freeze::refusal();
        }

        return $next($request);
    }
}
