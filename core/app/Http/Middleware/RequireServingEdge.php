<?php

namespace App\Http\Middleware;

use App\Models\Edge;
use Closure;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

/**
 * Which kinds of enrolled host may use an endpoint. Without a list the endpoint belongs to PoP agents: a regional hub
 * only relays the change log, and a DNS node only pulls zones.
 */
class RequireServingEdge
{
    public function handle(Request $request, Closure $next, string ...$kinds): Response
    {
        $edge = $request->attributes->get('edge');
        abort_unless($edge instanceof Edge && in_array($edge->kind ?? Edge::KIND_POP, $kinds ?: [Edge::KIND_POP], true), 403, 'This host cannot use this endpoint.');

        return $next($request);
    }
}
