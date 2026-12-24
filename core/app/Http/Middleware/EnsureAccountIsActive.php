<?php

namespace App\Http\Middleware;

use App\Exceptions\ProtectionException;
use App\Models\ApiToken;
use App\Support\Protection\Protection;
use Closure;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

class EnsureAccountIsActive
{
    public function handle(Request $request, Closure $next): Response
    {
        if ($request->user()?->isDisabled()) {
            $request->user()->tokens()->delete();

            return response()->json(['message' => 'This account is disabled.', 'code' => 'account_disabled', 'details' => (object) []], 403);
        }

        // A token made before the platform required two-factor sign-in keeps working. A browser session sets it up first,
        // and until then can only see and secure its own account.
        if ($request->user() !== null && ! $request->user()->currentAccessToken() instanceof ApiToken
            && ! $request->is('api/me', 'api/me/*', 'api/auth/logout') && Protection::mustSetUpTwoFactor($request->user())) {
            throw new ProtectionException('two_factor_setup_required', 'Set up two-factor sign-in in your profile first.');
        }

        return $next($request);
    }
}
