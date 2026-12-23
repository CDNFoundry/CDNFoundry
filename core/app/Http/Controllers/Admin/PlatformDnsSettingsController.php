<?php

namespace App\Http\Controllers\Admin;

use App\Actions\SavePlatformDnsIdentity;
use App\Http\Controllers\Controller;
use App\Http\Requests\Admin\PlatformDnsSettingsRequest;
use App\Models\PlatformDnsSetting;
use App\Support\NameserverCheck;
use App\Support\PlatformDnsConfirmation;
use Illuminate\Http\JsonResponse;

class PlatformDnsSettingsController extends Controller
{
    public function show(): JsonResponse
    {
        return response()->json(['data' => PlatformDnsSetting::query()->find(1)]);
    }

    public function validateSettings(PlatformDnsSettingsRequest $request): JsonResponse
    {
        return response()->json(['data' => [
            'valid' => true, 'settings' => $request->validated(),
            // Saving these needs the platform domain typed as confirm_name until an edge has seen them answer.
            'unanswered' => NameserverCheck::unanswered($request->validated()),
            'confirmation_token' => PlatformDnsConfirmation::issue($request->validated()),
            'confirmation_expires_in_seconds' => 900,
        ]]);
    }

    public function update(PlatformDnsSettingsRequest $request): JsonResponse
    {
        abort_unless(PlatformDnsConfirmation::valid($request->input('confirmation_token'), $request->validated()), 409, 'Validate and explicitly confirm this exact DNS identity payload before applying it.');
        $confirmation = $request->validate(['confirm_name' => ['nullable', 'string', 'max:253']])['confirm_name'] ?? null;
        $operation = SavePlatformDnsIdentity::run($request->validated(), $request->user(), $request->ip(), $confirmation);

        return response()->json(['data' => $operation->refresh()], 202);
    }
}
