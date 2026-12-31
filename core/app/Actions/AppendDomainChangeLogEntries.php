<?php

namespace App\Actions;

use App\Models\Domain;
use App\Models\EdgePool;
use App\Models\EdgeRevision;
use App\Support\CachePolicy;
use App\Support\CompressionPolicy;
use App\Support\ComputedPlacement;
use App\Support\ManagedWaf;
use App\Support\PlacementLayout;
use App\Support\PlatformSettings;
use Illuminate\Support\Facades\DB;

/**
 * Turns one compiled domain snapshot into change log objects: the domain record, and the shared objects it
 * points to (platform defaults, pool, cache and compression profiles, WAF profile and rule set, certificates).
 * A domain record names a shared object by kind and key, and a reader resolves the name to the latest entry of
 * that object, which the log orders before the record. A reference by digest would change every domain record
 * when a shared object changes, so a platform setting would be one entry per domain instead of one entry.
 * Only objects whose content changed append an entry. Nothing here is addressed to an edge.
 */
final class AppendDomainChangeLogEntries
{
    /**
     * The shape of the objects written here. Raise it when a record or shared object gains, loses or renames a field, so
     * `cdnf:change-log:recompile` writes every domain again. Changing a value never needs it: a shared object changes
     * as one entry, and a domain's own change compiles that domain.
     */
    public const RECORD_FORMAT = 1;

    /**
     * The format a recompile writes now: the base format, one higher while placement is published, so turning that on
     * writes every domain's placement once and turning it off again never needs a rewrite. A release that changes the
     * shape of an object therefore raises the base format by two.
     */
    public static function currentFormat(): int
    {
        return self::RECORD_FORMAT + (ComputedPlacement::publishing() ? 1 : 0);
    }

    /** @param  array<string, mixed>  $snapshot the compiled snapshot of the revision being marked compiled */
    public static function execute(Domain $domain, array $snapshot, ?EdgePool $pool, bool $retired): int
    {
        $publishing = ComputedPlacement::publishing();
        if ($retired) {
            return AppendChangeLogEntries::execute([
                ['kind' => 'domain', 'key' => $domain->name, 'body' => null],
                ...($publishing ? [['kind' => 'placement', 'key' => $domain->name, 'body' => null]] : []),
            ]);
        }
        $appended = AppendChangeLogEntries::execute(self::objects($domain, $snapshot, $pool));
        if ($publishing) {
            // The entry that carries this revision, so a host that has applied the log up to it has the revision.
            $sequence = DB::table('change_log_heads')->where('kind', 'placement')->where('key', $domain->name)->value('sequence');
            EdgeRevision::query()->where('domain_id', $domain->id)->where('revision', (int) $snapshot['revision'])
                ->update(['change_log_sequence' => $sequence]);
        }

        return $appended;
    }

    /**
     * @param  array<string, mixed>  $snapshot
     * @return list<array{kind: string, key: string, body: array<mixed>|null}>
     */
    public static function objects(Domain $domain, array $snapshot, ?EdgePool $pool, ?PlacementLayout $layout = null): array
    {
        $publishing = ComputedPlacement::publishing();
        $settings = app(PlatformSettings::class);
        $shared = [];
        $references = [];
        $share = function (string $kind, string $key, array $body) use (&$shared, &$references): void {
            $shared[] = ['kind' => $kind, 'key' => $key, 'body' => $body];
            $references[$kind] = $key;
        };

        $share('platform_defaults', 'proxy', ['proxy_defaults' => $settings->values('proxy_defaults'), 'public_headers' => $settings->values('public_headers')]);
        if ($pool !== null) {
            $share('pool', $pool->name, [
                'name' => $pool->name, 'kind' => $pool->kind, 'cache_profile' => $pool->cache_profile,
                'compression_profile' => $pool->compression_profile, 'waf_capable' => (bool) $pool->waf_capable,
                'upload_scan_capable' => (bool) $pool->upload_scan_capable,
                ...($publishing ? ['replicas_per_edge' => (int) $pool->replicas_per_edge] : []),
            ]);
        }
        $cacheName = (string) $snapshot['cache']['profile_name'];
        $share('cache_profile', $cacheName, ['name' => $cacheName, 'profile' => CachePolicy::profile($cacheName)]);
        $compressionName = (string) $snapshot['compression']['profile_name'];
        $share('compression_profile', $compressionName, ['name' => $compressionName, 'profile' => CompressionPolicy::profile($compressionName)]);
        $wafProfile = ManagedWaf::profile((string) $snapshot['waf']['name']);
        $share('waf_profile', $wafProfile['name'], $wafProfile);
        $share('waf_ruleset', 'managed', ['ruleset' => $snapshot['waf']['ruleset']]);

        foreach ($snapshot['tls']['certificates'] as $certificate) {
            $shared[] = ['kind' => 'certificate', 'key' => (string) $certificate['id'], 'body' => $certificate];
        }

        $record = $snapshot;
        unset($record['revision']);
        $record['settings'] = self::domainSettings($domain, $snapshot['settings']);
        unset($record['cache']['profile'], $record['compression']['profile'], $record['compression']['profile_name'], $record['cache']['profile_name']);
        $record['waf'] = array_filter($snapshot['waf'], fn ($value, $name): bool => ! array_key_exists($name, $wafProfile) || $wafProfile[$name] !== $value || $name === 'name', ARRAY_FILTER_USE_BOTH);
        unset($record['waf']['ruleset']);
        $record['tls'] = [
            'mode' => $snapshot['tls']['mode'],
            'certificate' => isset($snapshot['tls']['certificate']['id']) ? (string) $snapshot['tls']['certificate']['id'] : null,
            'certificates' => array_map(fn (array $certificate): string => (string) $certificate['id'], $snapshot['tls']['certificates']),
        ];
        $record['references'] = $references;

        $objects = [...$shared, ['kind' => 'domain', 'key' => $domain->name, 'body' => $record]];
        if ($publishing) {
            $pools = array_values(array_map('strval', $snapshot['pools'] ?? []));
            // After the domain record, so a host that has applied this entry holds the record too.
            $objects[] = ['kind' => 'placement', 'key' => $domain->name, 'body' => [
                'domain' => $domain->name, 'revision' => (int) $snapshot['revision'], 'pools' => $pools,
                'overrides' => (object) ComputedPlacement::overrides($domain->id, $domain->name, $pools, $layout),
            ]];
        }

        return $objects;
    }

    /**
     * The domain's own settings. What follows the platform (public headers, inherited diagnostics and page language) is the
     * shared platform_defaults object, so changing a platform default never rewrites a domain record.
     *
     * @param  array<string, mixed>  $compiled
     * @return array<string, mixed>
     */
    private static function domainSettings(Domain $domain, array $compiled): array
    {
        unset($compiled['public_headers'], $compiled['diagnostic_headers'], $compiled['localized_pages']);
        if (! is_array($domain->proxy_settings)) {
            return ['enabled' => $compiled['enabled'], 'diagnostics' => $compiled['diagnostics'], 'inherits_defaults' => true];
        }

        return $compiled;
    }
}
