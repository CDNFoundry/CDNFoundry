<?php

namespace App\Http\Controllers;

use App\Exceptions\SafeguardException;
use App\Models\Domain;
use App\Support\VirtualPatches;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Gate;

/** Whether virtual patches run on a domain, what a match does, and which patches are off. Each save is one signed revision. */
class VirtualPatchSettingsController extends DetectionSettingsController
{
    public function update(Request $request, Domain $domain): JsonResponse
    {
        Gate::authorize('update', $domain);
        if (! VirtualPatches::enabled()) {
            throw new SafeguardException('virtual_patches_unavailable', 'The administrator has not turned on virtual patches.', []);
        }
        if ($request->input('action') === 'block' && ! VirtualPatches::blockAllowed()) {
            throw new SafeguardException('virtual_patch_block_not_approved', 'This release can only log matches. Blocking is not approved yet.', []);
        }

        return parent::update($request, $domain);
    }

    protected function column(): string
    {
        return 'virtual_patches';
    }

    protected function auditName(): string
    {
        return 'security.virtual_patches';
    }

    protected function validated(array $input): array
    {
        return VirtualPatches::validate($input);
    }

    protected function payload(Domain $domain): array
    {
        $off = $domain->virtual_patches['off'] ?? [];

        return [
            'virtual_patches' => $domain->virtual_patches,
            'available' => VirtualPatches::enabled(),
            'actions' => VirtualPatches::blockAllowed() ? VirtualPatches::ACTIONS : ['log'],
            'patches' => array_values(array_map(fn (array $patch): array => [...$patch, 'off' => in_array($patch['id'], $off, true)], VirtualPatches::catalog())),
        ];
    }
}
