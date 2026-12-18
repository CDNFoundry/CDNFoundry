<?php

namespace App\Http\Middleware;

use Closure;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

/** The runtime endpoints belong to PoP agents. A regional hub holds no cells and may only relay the change log. */
class RequireServingEdge
{
    public function handle(Request $request, Closure $next): Response
    {
        abort_if($request->attributes->get('edge')?->isHub() === true, 403, 'A hub cannot use this endpoint.');

        return $next($request);
    }
}
