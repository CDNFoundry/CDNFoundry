<?php

namespace App\Support;

use App\Models\DnsRecord;
use App\Models\Domain;
use App\Models\OriginPool;
use App\Models\OriginPoolOrigin;
use Illuminate\Support\Arr;
use Illuminate\Support\Collection;
use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\ValidationException;

/**
 * Validation of an origin pool and of a proxied record's choice of pools. Every origin of a pool is validated as a single
 * origin is, including the destination check of the addresses its name resolves to. The cell repeats that check before every
 * connection.
 */
final class OriginPoolData
{
    public const MAX_ORIGINS_PER_POOL = 8;

    public const MAX_POOLS_PER_RECORD = 4;

    public const MAX_POOLS_PER_DOMAIN = 10;

    public const NAME_PATTERN = '/^[a-z0-9][a-z0-9_-]{0,39}$/';

    /**
     * @param  list<array<string, mixed>>  $stored  the endpoints the pool has now; one that is sent again without `verify_tls` keeps its choice
     * @return array{name: string, steering: string, health_check: array<string, int|string>|null, origins: list<array{weight: int, enabled: bool, endpoint: array<string, mixed>}>}
     */
    public static function validate(array $input, array $stored = []): array
    {
        $data = Validator::make($input, [
            'name' => ['required', 'string', 'regex:'.self::NAME_PATTERN],
            'origins' => ['required', 'array', 'list', 'min:1', 'max:'.self::MAX_ORIGINS_PER_POOL],
            'origins.*' => ['array'],
            'origins.*.weight' => ['required', 'integer', 'between:1,100'],
            'origins.*.enabled' => ['sometimes', 'boolean'],
            'steering' => ['sometimes', 'in:weighted,latency'],
            'health_check' => ['nullable', 'array', 'required_if:steering,latency'],
            // Written into the request line, so only visible ASCII is accepted.
            'health_check.path' => ['required_with:health_check', 'string', 'regex:/^\/[!-~]*$/D', 'max:1024'],
            'health_check.interval_seconds' => ['required_with:health_check', 'integer', 'between:10,3600'],
            'health_check.failure_threshold' => ['required_with:health_check', 'integer', 'between:1,20'],
            'health_check.recovery_threshold' => ['required_with:health_check', 'integer', 'between:1,20'],
            'health_check.hold_down_seconds' => ['required_with:health_check', 'integer', 'between:5,3600'],
        ])->validate();
        $origins = [];
        $errors = [];
        $seen = [];
        foreach ($input['origins'] as $index => $row) {
            try {
                $known = collect($stored)->first(fn (array $one): bool => $one['host'] === strtolower(trim((string) ($row['host'] ?? ''), '[]')) && $one['port'] === (int) ($row['port'] ?? 0) && $one['scheme'] === ($row['scheme'] ?? null));
                $endpoint = array_diff_key(OriginData::validate(array_diff_key($row, array_flip(['backup', 'failover', 'health_check', 'weight', 'enabled'])), $known), array_flip(['backup', 'failover', 'health_check']));
                OriginData::resolveAndValidate($endpoint['host']);
            } catch (ValidationException $exception) {
                foreach ($exception->errors() as $field => $messages) {
                    $errors["origins.$index.$field"] = $messages;
                }

                continue;
            }
            $identity = implode('|', [$endpoint['scheme'], $endpoint['host'], $endpoint['port'], $endpoint['host_header']]);
            if (isset($seen[$identity])) {
                $errors["origins.$index.host"] = ['Each origin of a pool must be a different endpoint.'];
            }
            $seen[$identity] = true;
            $origins[] = ['weight' => (int) $row['weight'], 'enabled' => (bool) ($row['enabled'] ?? true), 'endpoint' => $endpoint];
        }
        if ($errors === [] && ! in_array(true, array_column($origins, 'enabled'), true)) {
            $errors['origins'] = ['At least one origin of a pool must be enabled.'];
        }
        if ($errors !== []) {
            throw ValidationException::withMessages($errors);
        }

        $check = is_array($input['health_check'] ?? null) ? [
            'path' => $data['health_check']['path'],
            ...array_map(intval(...), Arr::only($data['health_check'], ['interval_seconds', 'failure_threshold', 'recovery_threshold', 'hold_down_seconds'])),
        ] : null;

        return ['name' => $data['name'], 'steering' => $data['steering'] ?? 'weighted', 'health_check' => $check, 'origins' => $origins];
    }

    /**
     * `pools` is the fallback order and its first entry is the default pool. A country or continent names one of them.
     *
     * @return array{pools: list<int>, countries?: array<string, int>, continents?: array<string, int>, affinity?: true}
     */
    public static function validateAssignment(Domain $domain, array $input): array
    {
        $data = Validator::make($input, [
            'pools' => ['required', 'array', 'list', 'min:1', 'max:'.self::MAX_POOLS_PER_RECORD],
            'pools.*' => ['required', 'integer', 'min:1', 'distinct'],
            'countries' => ['sometimes', 'array', 'max:'.GeoDnsConfig::MAX_COUNTRIES],
            'countries.*' => ['required', 'integer'],
            'continents' => ['sometimes', 'array', 'max:'.GeoDnsConfig::MAX_CONTINENTS],
            'continents.*' => ['required', 'integer'],
            'affinity' => ['sometimes', 'boolean'],
        ])->validate();
        $pools = array_map(intval(...), $data['pools']);
        if ($domain->originPools()->whereIn('id', $pools)->count() !== count($pools)) {
            throw ValidationException::withMessages(['pools' => 'Every pool must belong to this domain.']);
        }

        $assignment = ['pools' => $pools];
        foreach (['countries' => GeoVocabulary::countryOptions(), 'continents' => GeoVocabulary::continentOptions()] as $field => $known) {
            $map = [];
            foreach ($data[$field] ?? [] as $code => $pool) {
                $code = strtoupper((string) $code);
                if (! array_key_exists($code, $known)) {
                    throw ValidationException::withMessages([$field => "$code is not a known code."]);
                }
                if (! in_array((int) $pool, $pools, true)) {
                    throw ValidationException::withMessages(["$field.$code" => 'The pool must be one of the chosen pools.']);
                }
                $map[$code] = (int) $pool;
            }
            if ($map !== []) {
                ksort($map);
                $assignment[$field] = $map;
            }
        }

        if ((bool) ($data['affinity'] ?? false)) {
            $assignment['affinity'] = true;
        }

        return $assignment;
    }

    /**
     * The part of a hostname's snapshot that holds its pools, in fallback order with the default pool first. Disabled
     * origins are left out. Null when the record has no pool that can serve.
     *
     * @param  Collection<int, OriginPool>  $pools  the domain's pools with their origins, keyed by id
     * @return array<string, mixed>|null
     */
    public static function compile(DnsRecord $record, Collection $pools): ?array
    {
        $compiled = [];
        foreach ($record->load_balancing['pools'] ?? [] as $id) {
            $pool = $pools->get($id);
            $origins = $pool?->origins->where('enabled', true)->map(fn (OriginPoolOrigin $origin): array => [...$origin->endpoint, 'weight' => $origin->weight])->values()->all() ?? [];
            if ($origins !== []) {
                $compiled[] = ['id' => $pool->id, ...($pool->steering === 'latency' ? ['steering' => 'latency'] : []), ...($pool->health_check === null ? [] : ['health_check' => $pool->health_check]), 'origins' => $origins];
            }
        }

        return $compiled === [] ? null : ['pools' => $compiled, ...Arr::only($record->load_balancing, ['countries', 'continents', 'affinity'])];
    }

    /** @return array<string, mixed> */
    public static function present(OriginPool $pool): array
    {
        return [
            'id' => $pool->id, 'name' => $pool->name, 'steering' => $pool->steering, 'health_check' => $pool->health_check,
            'origins' => $pool->origins->map(fn ($origin): array => [...$origin->endpoint, 'weight' => $origin->weight, 'enabled' => $origin->enabled])->values()->all(),
            'created_at' => $pool->created_at, 'updated_at' => $pool->updated_at,
        ];
    }
}
