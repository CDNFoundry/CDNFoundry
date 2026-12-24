<?php

namespace App\Http\Controllers;

use App\Support\Protection\Protection;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Validation\ValidationException;

/** Enter the password or a two-factor code again, for this session or this token, before a dangerous action. */
class ConfirmationController extends Controller
{
    public function __invoke(Request $request): JsonResponse
    {
        $secret = $request->validate(['secret' => ['required', 'string', 'max:200']])['secret'];
        if (! Protection::confirm($request->user(), $secret, $request->ip())) {
            throw ValidationException::withMessages(['secret' => ['That is not your password or a current code.']]);
        }

        return response()->json(['data' => ['confirmed_until' => now()->addMinutes(Protection::confirmationMinutes())->toIso8601String()]]);
    }
}
