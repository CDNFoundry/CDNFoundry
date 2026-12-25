<?php

namespace App\Support;

use App\Models\SystemSetting;
use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\Rule;

/**
 * Virtual patches: the set that ships in the release, the platform switch, and a domain's own choice. The control plane only
 * names patches and records the choice; the rules run in the cell, from the same set inside its image.
 */
final class VirtualPatches
{
    public const ACTIONS = ['log', 'block'];

    public static function enabled(): bool
    {
        // Until the additive migration has run there is no setting, and the feature is off.
        return SystemSetting::query()->find('virtual_patches') !== null && app(PlatformSettings::class)->get('virtual_patches', 'enabled') === true;
    }

    /** Blocking stays refused until the control plane can enforce its accuracy limits for each patch on each domain. */
    public static function blockAllowed(): bool
    {
        return config('security.virtual_patch_block_available') === true;
    }

    /** @return array<string, array{id: string, product: string, exploited_since: ?string}> the shipped patches by CVE, exploited ones first */
    public static function catalog(): array
    {
        static $catalog = null;

        return $catalog ??= collect(json_decode((string) file_get_contents(resource_path('contracts/virtual-patches.json')), true, flags: JSON_THROW_ON_ERROR)['patches'])
            ->mapWithKeys(fn (array $patch): array => [$patch['id'] => ['id' => $patch['id'], 'product' => $patch['product'], 'exploited_since' => $patch['kev']]])->all();
    }

    /** @return array{action: string, off: list<string>} */
    public static function validate(array $input): array
    {
        $data = Validator::make($input, [
            'action' => ['required', 'string', 'in:'.implode(',', self::ACTIONS)],
            'off' => ['sometimes', 'array', 'list', 'max:'.count(self::catalog())],
            'off.*' => ['string', 'distinct', Rule::in(array_keys(self::catalog()))],
        ], ['off.*.in' => 'This release ships no virtual patch with that CVE.'])->validate();
        $off = array_values($data['off'] ?? []);
        sort($off);

        return ['action' => $data['action'], 'off' => $off];
    }

    /** What the edge receives, or null while the platform switch is off or the domain has not chosen. */
    public static function forEdge(?array $chosen): ?array
    {
        if ($chosen === null || ! self::enabled()) {
            return null;
        }
        $action = $chosen['action'] === 'block' && self::blockAllowed() ? 'block' : 'log';

        return ['action' => $action, 'off' => array_values(array_intersect($chosen['off'] ?? [], array_keys(self::catalog())))];
    }
}
