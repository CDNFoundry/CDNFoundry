<?php

namespace App\Http\Middleware;

use App\Support\Protection\Protection;
use Closure;
use Filament\Auth\MultiFactor\Http\Middleware\EnsureMultiFactorAuthenticationIsEnabled;
use Illuminate\Http\Request;

/**
 * The panel's "set up two-factor sign-in first" step, only while the platform requires it. It is registered always,
 * because the panel's routes are built once, and asks the setting on each request.
 */
class RequireAdministratorTwoFactor extends EnsureMultiFactorAuthenticationIsEnabled
{
    public function handle(Request $request, Closure $next): mixed
    {
        return Protection::requiresTwoFactor() ? parent::handle($request, $next) : $next($request);
    }
}
