<?php

namespace App\Actions;

use App\Enums\DomainLifecycleState;
use App\Models\DnsRecord;
use App\Models\Domain;
use App\Models\EdgePool;
use App\Models\TlsCertificate;
use App\Support\CachePolicy;
use App\Support\CompressionPolicy;
use App\Support\DnsRecordData;
use App\Support\LoadBalancing;
use App\Support\ManagedCertificateNames;
use App\Support\ManagedWaf;
use App\Support\OriginPolicy;
use App\Support\OriginPoolData;
use App\Support\PlatformSettings;
use App\Support\RawRequestRows;
use App\Support\RequestRuleData;
use App\Support\SafeUploadData;
use App\Support\SecurityConfig;
use App\Support\WildcardHosts;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Support\Collection;

/**
 * Builds the compiled snapshot of one domain at one revision: the settings, policies, certificates and hostnames an edge
 * serves. It reads and writes nothing else, so the per-domain reconcile and the batched recompile of the change log
 * produce the same snapshot from the same state. The domain needs its dnsRecords, activeTlsCertificate and
 * tlsCertificates relations loaded. A domain with a wildcard record also reads the names of its subdomains that were
 * added as domains of their own, and leaves a name
 * with other records out of it.
 */
final class CompileDomainSnapshot
{
    /**
     * @param  list<string>  $poolNames  the names of the pools the domain is active or targeted in
     * @param  Collection<int, Model>  $records  the proxied DnsRecord rows, sorted by name
     * @return array<string, mixed>
     */
    public static function execute(Domain $domain, int $revision, ?EdgePool $targetPool, array $poolNames, Collection $records): array
    {
        $proxySettings = is_array($domain->proxy_settings) ? $domain->proxy_settings : self::defaults();
        $proxySettings['enabled'] = $domain->lifecycle_state === DomainLifecycleState::Active
            && ($proxySettings['enabled'] ?? true);
        // The master switch overrides domain diagnostics; Inherit follows the platform default.
        $platform = app(PlatformSettings::class);
        $publicHeaders = $platform->values('public_headers');
        $choice = in_array($proxySettings['diagnostics'] ?? null, ['inherit', 'enabled', 'disabled'], true) ? $proxySettings['diagnostics'] : 'inherit';
        $diagnostics = (bool) $publicHeaders['enabled'] && match ($choice) {
            'enabled' => true,
            'disabled' => false,
            default => (bool) $platform->get('proxy_defaults', 'diagnostic_response_headers'),
        };
        $proxySettings['diagnostics'] = $choice;
        // Cells that predate the public headers read this field and follow the same decision.
        $proxySettings['diagnostic_headers'] = $diagnostics;
        $proxySettings['public_headers'] = ['enabled' => (bool) $publicHeaders['enabled'], 'prefix' => (string) $publicHeaders['prefix'], 'pop' => '', 'diagnostics' => $diagnostics];
        // The choice stays in the snapshot for a rollback. Both fields are there only when they say something, so nothing changes for
        // a domain whose pages are in English.
        $language = $proxySettings['page_language'] ?? 'inherit';
        $localized = $language === 'country' || ($language !== 'english' && $platform->valueOrDefault('proxy_defaults', 'localized_error_pages') === true);
        unset($proxySettings['page_language']);
        $proxySettings += [...(in_array($language, ['english', 'country'], true) ? ['page_language' => $language] : []), ...($localized ? ['localized_pages' => true] : [])];
        $tlsCertificates = $domain->tls_mode === 'disabled' ? collect() : ($domain->tls_mode === 'custom'
            ? collect([$domain->activeTlsCertificate])->filter()
            : $domain->tlsCertificates->where('kind', 'managed')->where('status', 'active')->filter(fn (Model $certificate): bool => $certificate instanceof TlsCertificate && $certificate->expires_at->isFuture()));
        $certificatePayload = fn (TlsCertificate $certificate): array => [
            'id' => $certificate->id, 'certificate_pem' => $certificate->certificate_pem,
            'chain_pem' => $certificate->chain_pem,
            'expires_at' => $certificate->expires_at->timestamp, 'names' => OriginPolicy::sortedSet($certificate->names),
        ];

        // Pools are read only for a domain that uses them while the platform offers them.
        $originPools = LoadBalancing::enabled() && $records->contains(fn (Model $record): bool => $record->getAttribute('load_balancing') !== null)
            ? $domain->originPools()->with('origins')->get()->keyBy('id')
            : collect();

        $points = $records->map(fn (Model $record): string => $record->getAttribute('name'))
            ->filter(DnsRecordData::isWildcard(...))->map(fn (string $name): string => substr($name, 2))->values()->all();
        $childZones = $points === [] ? [] : WildcardHosts::childZones($domain);
        $takenNames = $points === [] ? [] : WildcardHosts::takenNames($domain->dnsRecords, $points);

        return [
            'schema_version' => 1, 'domain_id' => $domain->id, 'domain' => $domain->name,
            'revision' => $revision, 'settings' => $proxySettings,
            'cache' => [
                ...CachePolicy::compile($domain->cache_settings),
                'profile_name' => $targetPool === null ? 'standard' : $targetPool->cache_profile,
                'profile' => $targetPool === null ? CachePolicy::profile('standard') : CachePolicy::profile($targetPool->cache_profile),
                'epoch' => $domain->cache_epoch,
                'development_mode_until' => $domain->cache_development_mode_until?->isFuture() ? $domain->cache_development_mode_until->timestamp : null,
            ],
            'compression' => [
                'profile_name' => $targetPool === null ? 'standard' : $targetPool->compression_profile,
                ...CompressionPolicy::profile($targetPool === null ? 'standard' : $targetPool->compression_profile),
            ],
            'security' => SecurityConfig::compile($domain),
            'waf' => ManagedWaf::compile($domain),
            // Present only when on, so turning the feature on is the only thing that changes a domain's snapshot.
            ...(SafeUploadData::enabled($domain) ? ['safe_upload' => SafeUploadData::forDomain($domain)] : []),
            ...(RawRequestRows::sampled($domain) ? ['raw_log' => ['sample_percent' => (int) $domain->raw_log_sample_percent]] : []),
            'rules' => RequestRuleData::forEdge($domain),
            'tls' => [
                'mode' => $domain->tls_mode,
                'certificate' => $domain->activeTlsCertificate !== null && $domain->activeTlsCertificate->expires_at->isFuture()
                    ? $certificatePayload($domain->activeTlsCertificate) : null,
                'certificates' => $tlsCertificates->sortBy('id')->map($certificatePayload)->values()->all(),
            ],
            'pools' => $poolNames,
            'hostnames' => $records->map(function (Model $record) use ($tlsCertificates, $originPools, $childZones, $takenNames): array {
                /** @var DnsRecord $record */
                $origin = $record->origin;
                $certificate = $tlsCertificates->first(fn ($candidate): bool => ManagedCertificateNames::coveredBy($record->name, $candidate->names));

                $loadBalancing = $originPools->isEmpty() ? null : OriginPoolData::compile($record, $originPools);

                return [
                    'hostname' => $record->name, 'type' => $record->type, 'ttl' => $record->ttl,
                    'tls_certificate_id' => $certificate?->id, 'origin' => $origin,
                    // Present only when pools serve the hostname, so nothing changes for every other one.
                    ...($loadBalancing === null ? [] : ['load_balancing' => $loadBalancing]),
                    ...(DnsRecordData::isWildcard($record->name) ? WildcardHosts::limits($record->name, $childZones, $takenNames[substr($record->name, 2)] ?? []) : []),
                ];
            })->all(),
        ];
    }

    /** @return array<string, mixed> */
    public static function defaults(): array
    {
        return [...app(PlatformSettings::class)->values('proxy_defaults'), 'maintenance' => null];
    }
}
