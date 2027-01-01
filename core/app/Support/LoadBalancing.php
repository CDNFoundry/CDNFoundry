<?php

namespace App\Support;

use App\Exceptions\SafeguardException;
use App\Models\AuditLog;
use App\Models\DnsRecord;
use App\Models\Domain;
use App\Models\Operation;
use App\Models\OriginPool;
use App\Models\User;
use Illuminate\Database\Eloquent\Collection;
use Illuminate\Support\Facades\DB;
use Illuminate\Validation\ValidationException;

/**
 * Writing origin pools and a record's choice of them: the platform switch, the limits, the revision and the queued edge
 * update. The API and the panel share it. A change reaches the edge only when a proxied record uses the pool.
 */
final class LoadBalancing
{
    public static function enabled(): bool
    {
        return app(PlatformSettings::class)->valueOrDefault('load_balancing', 'enabled') === true;
    }

    public static function requireEnabled(): void
    {
        if (! self::enabled()) {
            throw new SafeguardException('load_balancing_unavailable', 'The administrator has not turned on origin load balancing.', []);
        }
    }

    /** @return array{0: OriginPool, 1: ?Operation} */
    public static function savePool(Domain $domain, ?OriginPool $pool, array $input, ?User $actor, ?string $ipAddress): array
    {
        self::requireEnabled();
        // Resolves every origin name before the domain is locked.
        $data = OriginPoolData::validate($input, $pool?->origins->pluck('endpoint')->all() ?? []);

        return DB::transaction(function () use ($domain, $pool, $data, $actor, $ipAddress): array {
            $locked = Domain::query()->lockForUpdate()->findOrFail($domain->id);
            $current = $pool === null ? null : $locked->originPools()->findOrFail($pool->id);
            abort_if($current === null && $locked->originPools()->count() >= OriginPoolData::MAX_POOLS_PER_DOMAIN, 409, 'The domain already has the maximum number of origin pools.');
            abort_if($locked->originPools()->where('name', $data['name'])->when($current !== null, fn ($query) => $query->whereKeyNot($current->id))->exists(), 409, 'The domain already has a pool with this name.');
            $attributes = collect($data)->except('origins')->all();
            $current = $current === null ? $locked->originPools()->create($attributes) : tap($current)->update($attributes);
            $current->origins()->delete();
            foreach ($data['origins'] as $position => $origin) {
                $current->origins()->create(['position' => $position, ...$origin]);
            }
            $used = self::recordsUsing($locked, $current->id)->isNotEmpty();
            $operation = self::changed($locked, $used, $actor, $ipAddress, 'origin_pool.saved', ['pool_id' => $current->id, 'name' => $current->name, 'origins' => count($data['origins'])]);

            return [$current->load('origins'), $operation];
        });
    }

    public static function deletePool(Domain $domain, OriginPool $pool, ?User $actor, ?string $ipAddress): void
    {
        DB::transaction(function () use ($domain, $pool, $actor, $ipAddress): void {
            $locked = Domain::query()->lockForUpdate()->findOrFail($domain->id);
            $current = $locked->originPools()->findOrFail($pool->id);
            $using = self::recordsUsing($locked, $current->id);
            abort_if($using->isNotEmpty(), 409, 'The pool is used by '.$using->pluck('name')->take(3)->implode(', ').'. Remove it from those records first.');
            AuditLog::record($actor, 'origin_pool.deleted', $locked, ['pool_id' => $current->id, 'name' => $current->name], $ipAddress);
            $current->delete();
        });
    }

    /**
     * Sets or, with null input, removes a record's pools. Removing them works with the platform switch off, so a record can
     * always go back to its own origin.
     */
    public static function assign(Domain $domain, DnsRecord $record, ?array $input, ?User $actor, ?string $ipAddress): ?Operation
    {
        if ($input !== null) {
            self::requireEnabled();
        }

        return DB::transaction(function () use ($domain, $record, $input, $actor, $ipAddress): ?Operation {
            $locked = Domain::query()->lockForUpdate()->findOrFail($domain->id);
            $current = DnsRecord::query()->where('domain_id', $locked->id)->findOrFail($record->id);
            abort_unless($current->mode === 'proxied', 409, 'The DNS record is not proxied.');
            if ($input !== null && DnsRecordData::isWildcard($current->name)
                && ($refusal = DnsRecordData::wildcardRefusal($current->type, $current->mode)) !== null) {
                throw ValidationException::withMessages(['name' => $refusal]);
            }
            $value = $input === null ? null : OriginPoolData::validateAssignment($locked, $input);
            if ($current->load_balancing === $value) {
                return null;
            }
            $current->update(['load_balancing' => $value]);

            return self::changed($locked, true, $actor, $ipAddress, $value === null ? 'proxy.load_balancing_removed' : 'proxy.load_balancing_updated', ['record_id' => $current->id]);
        });
    }

    /** @return Collection<int, DnsRecord> */
    public static function recordsUsing(Domain $domain, int $poolId): Collection
    {
        return DnsRecord::query()->where('domain_id', $domain->id)->where('mode', 'proxied')->whereNotNull('load_balancing')->orderBy('name')->get()
            ->filter(fn (DnsRecord $record): bool => in_array($poolId, $record->load_balancing['pools'] ?? [], true))->values();
    }

    private static function changed(Domain $locked, bool $reachesEdge, ?User $actor, ?string $ipAddress, string $audit, array $details): ?Operation
    {
        if ($reachesEdge) {
            $locked->update(['revision' => $locked->revision + 1]);
        }
        AuditLog::record($actor, $audit, $locked, [...$details, 'revision' => $locked->revision, 'reaches_edge' => $reachesEdge], $ipAddress);

        return $reachesEdge ? DomainSecurityRules::queue($locked, $actor) : null;
    }
}
