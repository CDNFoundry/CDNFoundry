<?php

namespace App\Support;

use App\Actions\SavePlatformDnsIdentity;
use App\Actions\UpdateEdgePool;
use App\Http\Requests\Admin\PlatformDnsSettingsRequest;
use App\Models\AuditLog;
use App\Models\EarlierValue;
use App\Models\EdgePool;
use App\Models\Operation;
use App\Models\PlatformDnsSetting;
use App\Models\PlatformRuleset;
use App\Models\SystemSetting;
use App\Models\User;
use Illuminate\Support\Arr;
use Illuminate\Support\Facades\Validator;
use Illuminate\Support\Str;
use Illuminate\Validation\Rule;

/**
 * Returns an object to what it held before a change. A return is a normal change: it goes through the same checks, is
 * recorded and audited, and is delivered the same way. A value that is no longer valid refuses the whole return.
 */
final class EarlierValues
{
    public static function restore(EarlierValue $earlier, ?User $actor, ?string $ip, ?string $confirmation): ?Operation
    {
        $values = $earlier->values;
        $operation = match ($earlier->subject) {
            'platform_settings' => app(PlatformSettings::class)->update($earlier->subject_id, $values['values'], $actor, $ip)['operation'],
            'dns_identity' => SavePlatformDnsIdentity::run(PlatformDnsSettingsRequest::validateInput($values), $actor, $ip, $confirmation),
            'pool' => self::restorePool(EdgePool::query()->findOrFail((int) $earlier->subject_id), $values, $actor, $ip, $confirmation),
            default => PlatformRulesets::restore(PlatformRuleset::query()->findOrFail((int) $earlier->subject_id), $values, $actor, $ip, $confirmation)[1],
        };
        AuditLog::record($actor, 'platform.earlier_values_restored', $earlier, ['subject' => $earlier->subject, 'subject_id' => $earlier->subject_id], $ip);

        return $operation;
    }

    /** What the object holds now, in the shape its earlier values are kept in. */
    public static function current(string $subject, string $id): array
    {
        return match ($subject) {
            'platform_settings' => ['values' => SystemSetting::query()->find($id)?->getAttribute('values') ?? []],
            'dns_identity' => Arr::only(PlatformDnsSetting::query()->find(1)?->toArray() ?? [], array_keys(PlatformDnsSettingsRequest::ruleSet())),
            'pool' => Arr::only(EdgePool::query()->find((int) $id)?->attributesToArray() ?? [], EdgePool::KEPT_FIELDS),
            default => ($ruleset = PlatformRuleset::query()->find((int) $id)) === null ? [] : PlatformRulesets::snapshot($ruleset),
        };
    }

    /**
     * One line for each value a return would change: "Label: now -> earlier".
     *
     * @return list<string>
     */
    public static function differences(EarlierValue $earlier): array
    {
        $now = self::current($earlier->subject, $earlier->subject_id);
        $then = $earlier->values;
        if ($earlier->subject === 'platform_settings') {
            [$now, $then] = [$now['values'], $then['values']];
        }

        return collect($then)->filter(fn (mixed $value, string $key): bool => ($now[$key] ?? null) != $value)
            ->map(fn (mixed $value, string $key): string => Str::headline($key).': '.self::show($now[$key] ?? null).' -> '.self::show($value))
            ->values()->all();
    }

    private static function restorePool(EdgePool $pool, array $values, ?User $actor, ?string $ip, ?string $confirmation): ?Operation
    {
        $routing = Arr::only($values, ['routing_mode', 'anycast_ipv4', 'anycast_ipv6']);
        // Only what differs is applied, so a return asks for no more work than the change it undoes.
        $now = self::current('pool', (string) $pool->getKey());
        $data = array_filter(array_diff_key($values, $routing), fn (mixed $value, string $key): bool => ($now[$key] ?? null) != $value, ARRAY_FILTER_USE_BOTH);
        Validator::make($data, ['name' => ['sometimes', 'string', 'max:100', Rule::unique('edge_pools')->ignore($pool)]])->validate();

        return UpdateEdgePool::run($pool, $data, EdgePoolRoutingData::validate($routing, $pool, true), $actor, $ip, $confirmation);
    }

    private static function show(mixed $value): string
    {
        return match (true) {
            $value === null || $value === '' || $value === [] => 'not set',
            is_bool($value) => $value ? 'yes' : 'no',
            is_array($value) => Str::limit((string) json_encode($value, JSON_UNESCAPED_SLASHES), 160),
            default => (string) $value,
        };
    }
}
