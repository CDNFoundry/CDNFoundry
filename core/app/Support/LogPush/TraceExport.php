<?php

namespace App\Support\LogPush;

use App\Jobs\PushDomainLogs;
use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use App\Models\Operation;
use App\Support\PlatformSettings;
use Illuminate\Support\Facades\DB;

/** Which domains the edges trace. A domain is traced while the platform allows it and it has an active traces destination. */
final class TraceExport
{
    /** The share of requests a new traces destination samples. */
    public const DEFAULT_PERCENT = 1;

    public static function enabled(): bool
    {
        $settings = app(PlatformSettings::class);

        return $settings->get('tracing', 'enabled') === true && PushDomainLogs::allowed('otlp', $settings);
    }

    public static function maxPercent(): int
    {
        return app(PlatformSettings::class)->integer('tracing', 'max_sample_percent');
    }

    /** @return array{sample_percent: int, trust_visitor: bool}|null what the domain's snapshot carries, or nothing when it is not traced */
    public static function forDomain(Domain $domain): ?array
    {
        if (! self::enabled()) {
            return null;
        }
        $destination = $domain->logPushDestinations()->where('status', 'active')->whereNotNull('sample_percent')->orderBy('id')->first();

        return $destination === null ? null
            : ['sample_percent' => min((int) $destination->getAttribute('sample_percent'), self::maxPercent()), 'trust_visitor' => (bool) $destination->getAttribute('trust_visitor_traceparent')];
    }

    /** Sends the domain's changed sampling to its edges. Call it after a traces destination was added, paused, resumed, or removed. */
    public static function changed(Domain $domain, ?int $actorId): void
    {
        DB::transaction(function () use ($domain): void {
            $locked = Domain::query()->lockForUpdate()->findOrFail($domain->id);
            $locked->update(['revision' => $locked->revision + 1]);
        });
        Operation::coalesceDomain('edge.domain_reconcile', $domain->id, $actorId);
        ReconcileEdgeDomain::dispatch($domain->id)->afterCommit();
    }
}
