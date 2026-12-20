<?php

namespace App\Filament\Domain\Resources\Domains\Widgets;

use App\Exceptions\AnalyticsUnavailableException;
use App\Models\CachePurge;
use App\Models\Domain;
use App\Models\Operation;
use App\Support\AnalyticsStore;
use App\Support\CachePolicy;
use App\Support\DomainDeliveryStatus;
use App\Support\IncidentProfile;
use App\Support\PlatformSettings;
use Carbon\CarbonImmutable;
use Filament\Widgets\Widget;
use Illuminate\Database\Eloquent\Model;
use Livewire\Attributes\On;

/**
 * The domain page header: six status cells read from PostgreSQL and the last 24 hours of traffic read from the
 * rollups. A ClickHouse outage empties only the traffic side; the status cells always render.
 */
class DomainSummary extends Widget
{
    public ?Model $record = null;

    /** What the page last showed; when background work moves it, the page is told to refresh. */
    public ?string $fingerprint = null;

    protected string $view = 'filament.domain.widgets.domain-summary';

    protected int|string|array $columnSpan = 'full';

    #[On('domain-refreshed')]
    public function refreshSummary(): void
    {
        $this->fingerprint = $this->currentFingerprint();
    }

    /** Polled only while the domain has unfinished operations. */
    public function pollDomain(): void
    {
        $current = $this->currentFingerprint();
        if ($this->fingerprint !== null && $current !== $this->fingerprint) {
            $this->dispatch('domain-updated');
        }
        $this->fingerprint = $current;
    }

    public function hasPendingWork(): bool
    {
        return Operation::query()->where('domain_id', $this->record?->getKey())->whereIn('status', ['pending', 'running'])->exists();
    }

    private function currentFingerprint(): string
    {
        /** @var Domain $domain */
        $domain = $this->record;

        return implode('|', [
            $domain->updated_at?->getTimestamp(), $domain->revision, $domain->active_edge_revision,
            Operation::query()->where('domain_id', $domain->getKey())->max('updated_at'),
            $domain->dnsRecords()->max('updated_at'), $domain->tlsCertificates()->max('updated_at'),
        ]);
    }

    protected function getViewData(): array
    {
        /** @var Domain $domain */
        $domain = $this->record;
        $this->fingerprint ??= $this->currentFingerprint();
        $status = DomainDeliveryStatus::for($domain, false);

        return [
            'pending' => $this->hasPendingWork(),
            'cells' => [
                $this->serving($status),
                $this->nameservers($domain),
                $this->records($domain),
                $this->certificate($domain, $status['certificate']),
                $this->protection($domain),
                $this->cache($domain),
            ],
            'traffic' => $this->traffic($domain),
        ];
    }

    /** @return array{key: string, label: string, value: string, tone: ?string, note: ?string, dot: bool} */
    private static function cell(string $key, string $label, string $value, ?string $note = null, ?string $tone = null, bool $dot = false): array
    {
        return compact('key', 'label', 'value', 'tone', 'note', 'dot');
    }

    private function serving(array $status): array
    {
        $edge = $status['edge'];
        $edges = (int) ($edge['edges'] ?? 0);
        $note = $edges > 0 ? ($edges - (int) ($edge['pending_edges'] ?? 0))." of {$edges} ".str('edge')->plural($edges).' up to date' : null;

        return match ($status['state']) {
            'live' => self::cell('serving', 'Serving', 'Live', $note, 'success', true),
            'failed' => self::cell('serving', 'Serving', 'Change failed', $note, 'danger', true),
            'disabled' => self::cell('serving', 'Serving', 'Disabled', null, 'neutral', true),
            'deprovisioning' => self::cell('serving', 'Serving', 'Removing', null, 'neutral', true),
            default => self::cell('serving', 'Serving', 'Updating', $note, 'warning', true),
        };
    }

    private function nameservers(Domain $domain): array
    {
        if ($domain->delegation_lost_at !== null || $domain->ns_check_result === 'mismatch') {
            return self::cell('nameservers', 'Nameservers', 'Changed', 'Fix it at your registrar', 'danger', true);
        }
        $checked = $domain->ns_checked_at ?? $domain->nameservers_verified_at;

        return self::cell('nameservers', 'Nameservers', 'Verified', $checked === null ? null : 'Checked '.$checked->diffForHumans(), 'success', true);
    }

    private function records(Domain $domain): array
    {
        $total = $domain->dnsRecords()->count();
        $proxied = $domain->dnsRecords()->where('mode', 'proxied')->count();

        return self::cell('records', 'DNS records', number_format($total), number_format($proxied).' proxied');
    }

    private function certificate(Domain $domain, array $step): array
    {
        $expires = $domain->activeTlsCertificate?->expires_at;
        if ($expires === null) {
            return $step['state'] === 'not_required'
                ? self::cell('certificate', 'Certificate', 'None', 'No proxied hostname')
                : self::cell('certificate', 'Certificate', 'Pending', 'Issued after the first proxied record', 'warning');
        }
        $days = Domain::daysUntil(CarbonImmutable::instance($expires));
        $value = $days <= 0 ? 'Expired' : $days.' '.str('day')->plural($days);
        $date = app(PlatformSettings::class)->formatTimestamp($expires, 'Y-m-d');

        return match (true) {
            $days <= 0 => self::cell('certificate', 'Certificate', $value, 'Expired '.$date, 'danger'),
            ($step['renewal_failing'] ?? false) === true => self::cell('certificate', 'Certificate', $value, 'Renewal failed', $days <= 7 ? 'danger' : 'warning'),
            $days <= 7 => self::cell('certificate', 'Certificate', $value, 'Expires '.$date, 'danger'),
            default => self::cell('certificate', 'Certificate', $value, 'Expires '.$date),
        };
    }

    private function protection(Domain $domain): array
    {
        if (IncidentProfile::active($domain)) {
            $until = app(PlatformSettings::class)->formatTimestamp($domain->incident_expires_at, 'H:i');

            return self::cell('protection', 'Protection', 'Under attack', "Until {$until}", 'danger', true);
        }
        $firewall = match ($domain->waf_profile) {
            'off', null => 'Firewall off', 'monitor' => 'Firewall observing', 'balanced' => 'Firewall on', 'strict' => 'Firewall on, high sensitivity', default => 'Firewall on',
        };

        return match ($domain->effectiveSecurityState()) {
            'normal' => self::cell('protection', 'Protection', 'Normal', $firewall, 'success', true),
            'recovering' => self::cell('protection', 'Protection', 'Recovering', $firewall, 'warning', true),
            'suspected' => self::cell('protection', 'Protection', 'Suspected attack', $firewall, 'warning', true),
            'restricted' => self::cell('protection', 'Protection', 'Restricted', $firewall, 'danger', true),
            default => self::cell('protection', 'Protection', 'Quarantined', $firewall, 'danger', true),
        };
    }

    private function cache(Domain $domain): array
    {
        $until = $domain->cache_development_mode_until;
        if ($until !== null && $until->isFuture()) {
            return self::cell('cache', 'Cache', 'Development mode', 'Bypassed until '.app(PlatformSettings::class)->formatTimestamp($until, 'H:i'), 'warning');
        }
        if (! CachePolicy::normalize($domain->cache_settings)['enabled']) {
            return self::cell('cache', 'Cache', 'Off', 'Every request goes to the origin');
        }
        $purged = CachePurge::query()->where('domain_id', $domain->getKey())->where('status', 'succeeded')->max('updated_at');

        return self::cell('cache', 'Cache', 'On', $purged === null ? 'Never purged' : 'Purged '.CarbonImmutable::parse($purged)->diffForHumans());
    }

    /**
     * The last 24 whole hours plus the current one, one bar per hour, from the hourly rollup.
     *
     * @return array{state: string, bars?: list<array{label: string, requests: int, height: float}>, requests?: string, bandwidth?: string, cached?: string}
     */
    private function traffic(Domain $domain): array
    {
        $range = AnalyticsStore::coveringHours(CarbonImmutable::now('UTC')->subHours(24), CarbonImmutable::now('UTC'));
        try {
            $rows = app(AnalyticsStore::class)->withinWidgetBudget()->operationalTrafficSeries($domain, $range);
        } catch (AnalyticsUnavailableException) {
            return ['state' => 'unavailable'];
        }
        $byHour = collect($rows)->keyBy(fn (array $row): int => CarbonImmutable::parse((string) $row['bucket'], 'UTC')->getTimestamp());
        $requests = (int) collect($rows)->sum(fn (array $row): int => (int) $row['requests']);
        if ($requests === 0) {
            return ['state' => 'empty'];
        }
        $settings = app(PlatformSettings::class);
        $hours = [];
        for ($hour = $range['from']; $hour < $range['to']; $hour = $hour->addHour()) {
            $hours[] = ['label' => $settings->formatTimestamp($hour, 'H:i'), 'requests' => (int) ($byHour[$hour->getTimestamp()]['requests'] ?? 0)];
        }
        $peak = max(1, max(array_column($hours, 'requests')));
        $bytes = (int) collect($rows)->sum(fn (array $row): int => (int) $row['bytes_in'] + (int) $row['bytes_out']);
        $hits = (int) collect($rows)->sum(fn (array $row): int => (int) $row['cache_hits']);

        return [
            'state' => 'ready',
            'bars' => array_map(fn (array $hour): array => [...$hour, 'height' => round(max(2, 100 * $hour['requests'] / $peak), 1)], $hours),
            'requests' => self::compact($requests),
            'bandwidth' => self::bytes($bytes),
            'cached' => number_format(100 * $hits / $requests, 1).'%',
        ];
    }

    private static function compact(int $count): string
    {
        return match (true) {
            $count >= 1_000_000_000 => number_format($count / 1_000_000_000, 2).' B',
            $count >= 1_000_000 => number_format($count / 1_000_000, 2).' M',
            $count >= 10_000 => number_format($count / 1_000, 1).' K',
            default => number_format($count),
        };
    }

    private static function bytes(int $bytes): string
    {
        $units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
        $index = $bytes > 0 ? min((int) floor(log($bytes, 1024)), count($units) - 1) : 0;

        return number_format($bytes / (1024 ** $index), $index === 0 ? 0 : 1).' '.$units[$index];
    }
}
