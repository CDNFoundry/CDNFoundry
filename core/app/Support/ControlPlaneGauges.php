<?php

namespace App\Support;

use App\Enums\UserType;
use App\Models\AuditLog;
use App\Models\CachePurge;
use App\Models\DnsDeployment;
use App\Models\Edge;
use App\Models\EdgeArtifact;
use App\Models\EdgeCell;
use App\Models\EdgePool;
use App\Models\EdgePoolEndpoint;
use App\Models\EdgeTask;
use App\Models\EmergencyMode;
use App\Models\FleetRollout;
use App\Models\Operation;
use App\Models\SecurityEvent;
use App\Models\TlsCertificate;
use App\Models\TlsOrder;
use App\Models\UpdateRequest;
use App\Models\UsageCounterProducer;
use App\Models\UsageRollup;
use App\Support\Audit\AuditChain;
use App\Support\Protection\Freeze;
use Carbon\CarbonImmutable;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Log;
use Throwable;

/**
 * The gauges of the control-plane /metrics endpoint. A scheduled command builds them once a minute and stores the text; a
 * scrape only reads the stored text and says how old it is, so the cost of a scrape does not grow with the number of domains,
 * edges or operations. Counters of the control plane's own traffic are not gauges and stay live (see ControlPlaneMetrics).
 */
class ControlPlaneGauges
{
    public const CACHE_KEY = 'metrics:control-plane-gauges';

    /** The reasons an edge may give in its route health report (edge-agent/route_health.go). */
    public const ROUTE_REASONS = ['requested', 'not_synced', 'cells_not_ready', 'gateway_not_ready', 'store_stale', 'disk_full', 'uplink_saturated', 'recovering'];

    public const FAILURES_KEY = 'metrics:control-plane-gauges:failures';

    /** Kept far longer than the schedule, so a stopped job shows as a growing age and never as a vanished metric. */
    private const RETAIN_SECONDS = 86400;

    /**
     * Build the gauges and store them. A failed build keeps the previous snapshot, which then ages.
     *
     * @return array{generated_at: int, duration_ms: int, lines: string}|null null when the build failed
     */
    public function refresh(SystemHealth $health): ?array
    {
        $started = hrtime(true);
        try {
            $lines = $this->lines($health);
        } catch (Throwable $exception) {
            Cache::put(self::FAILURES_KEY, (int) Cache::get(self::FAILURES_KEY, 0) + 1, now()->addSeconds(self::RETAIN_SECONDS));
            Log::error('The control-plane gauges could not be computed', ['event' => 'metrics_snapshot_failed', 'error_class' => $exception::class]);

            return null;
        }
        $snapshot = ['generated_at' => now()->getTimestamp(), 'duration_ms' => (int) round((hrtime(true) - $started) / 1_000_000), 'lines' => implode("\n", $lines)];
        Cache::put(self::CACHE_KEY, $snapshot, now()->addSeconds(self::RETAIN_SECONDS));
        Cache::forget(self::FAILURES_KEY);

        return $snapshot;
    }

    /**
     * What a scrape serves: the stored gauges and the snapshot's own age. Reads one cache key and runs no database query.
     *
     * @return list<string>
     */
    public function stored(): array
    {
        $snapshot = Cache::get(self::CACHE_KEY);
        $lines = [
            '# HELP cdnfoundry_metrics_snapshot_ready 1 when a stored gauge snapshot exists; the job that builds it runs every minute.',
            '# TYPE cdnfoundry_metrics_snapshot_ready gauge',
            '# HELP cdnfoundry_metrics_snapshot_age_seconds Seconds since the stored gauges were computed; grows when the job stops or fails.',
            '# TYPE cdnfoundry_metrics_snapshot_age_seconds gauge',
            '# HELP cdnfoundry_metrics_snapshot_duration_seconds Seconds the last successful build of the gauges took.',
            '# TYPE cdnfoundry_metrics_snapshot_duration_seconds gauge',
            '# HELP cdnfoundry_metrics_snapshot_failed_builds Consecutive failed builds since the last success.',
            '# TYPE cdnfoundry_metrics_snapshot_failed_builds gauge',
        ];
        $failures = (int) Cache::get(self::FAILURES_KEY, 0);
        if (! is_array($snapshot) || ! isset($snapshot['generated_at'], $snapshot['lines'])) {
            return [...$lines, 'cdnfoundry_metrics_snapshot_ready 0', 'cdnfoundry_metrics_snapshot_failed_builds '.$failures];
        }

        return [
            ...$lines,
            'cdnfoundry_metrics_snapshot_ready 1',
            'cdnfoundry_metrics_snapshot_age_seconds '.max(0, now()->getTimestamp() - (int) $snapshot['generated_at']),
            'cdnfoundry_metrics_snapshot_duration_seconds '.round(((int) ($snapshot['duration_ms'] ?? 0)) / 1000, 3),
            'cdnfoundry_metrics_snapshot_failed_builds '.$failures,
            (string) $snapshot['lines'],
        ];
    }

    /** @return list<string> */
    public function lines(SystemHealth $health): array
    {
        $lines = ['# HELP cdnfoundry_component_health Component health (healthy=1).', '# TYPE cdnfoundry_component_health gauge'];
        $unhealthy = 0;
        $components = $health->components();
        foreach ($components as $name => $component) {
            $lines[] = sprintf('cdnfoundry_component_health{component="%s",status="%s"} %d', $name, $component['status'], $component['status'] === 'healthy' ? 1 : 0);
            $unhealthy += $component['status'] === 'healthy' ? 0 : 1;
        }
        foreach ($health->queues() as $queue => $state) {
            if ($state['depth'] !== null) {
                $lines[] = sprintf('cdnfoundry_queue_depth{queue="%s"} %d', $queue, $state['depth']);
            }
            if ($state['oldest_job_age_seconds'] !== null || $state['depth'] === 0) {
                $lines[] = sprintf('cdnfoundry_queue_oldest_job_age_seconds{queue="%s"} %d', $queue, $state['oldest_job_age_seconds'] ?? 0);
            }
        }
        try {
            $ha = ControlPlane::status();
            foreach (['none', 'ready', 'degraded'] as $state) {
                $lines[] = sprintf('cdnfoundry_control_ha_state{state="%s"} %d', $state, $ha['ha'] === $state ? 1 : 0);
            }
            $lines[] = 'cdnfoundry_control_epoch '.$ha['epoch'];
            $lines[] = 'cdnfoundry_control_edges_missing_addresses '.$ha['edges_missing_addresses'];
            if ($ha['ha'] !== 'none') {
                $lines[] = 'cdnfoundry_control_replication_lag_seconds '.($ha['replication_lag_seconds'] ?? -1);
                $lines[] = 'cdnfoundry_control_valkey_replica_linked '.(in_array('valkey_replication_broken', $ha['reasons'], true) ? 0 : 1);
                $lines[] = 'cdnfoundry_control_fingerprint_mismatch '.(in_array('secret_fingerprint_mismatch', $ha['reasons'], true) ? 1 : 0);
                $lines[] = 'cdnfoundry_control_standby_unreachable '.(in_array('standby_unreachable', $ha['reasons'], true) ? 1 : 0);
            }
        } catch (Throwable) {
        }
        // Only failures inside the window count, so the alert resolves once the window passes.
        $failureSince = now()->subMinutes(app(PlatformSettings::class)->integer('operations', 'failed_operations_window_minutes'));
        $lines[] = '# HELP cdnfoundry_operations_failed_recent Operations that failed inside the failed-operations window.';
        $lines[] = '# TYPE cdnfoundry_operations_failed_recent gauge';
        $lines[] = 'cdnfoundry_operations_failed_recent '.Operation::query()->unresolvedFailures()
            ->where(fn ($query) => $query->where('finished_at', '>=', $failureSince)->orWhere(fn ($query) => $query->whereNull('finished_at')->where('operations.updated_at', '>=', $failureSince)))->count();
        $lines[] = '# HELP cdnfoundry_failed_jobs_recent Queue jobs that failed inside the failed-operations window.';
        $lines[] = '# TYPE cdnfoundry_failed_jobs_recent gauge';
        $lines[] = 'cdnfoundry_failed_jobs_recent '.DB::table('failed_jobs')->where('failed_at', '>=', $failureSince)->count();
        $lines = [...$lines, ...$this->propagationLines()];
        $staleEdges = Edge::query()->where('enabled', true)->where(fn ($query) => $query->whereNull('last_heartbeat_at')->orWhere('last_heartbeat_at', '<', now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'))))->count();
        // The one sentence the home dashboard shows, built where every count is known. It names what is wrong.
        $problems = array_values(array_filter([
            $unhealthy > 0 ? sprintf('%d %s unhealthy', $unhealthy, $unhealthy === 1 ? 'component' : 'components') : null,
            $staleEdges > 0 ? sprintf('%d %s stale', $staleEdges, $staleEdges === 1 ? 'edge' : 'edges') : null,
        ]));
        $lines[] = '# HELP cdnfoundry_status_summary One line naming what is wrong; the label is the sentence.';
        $lines[] = '# TYPE cdnfoundry_status_summary gauge';
        $lines[] = sprintf('cdnfoundry_status_summary{state="%s",summary="%s"} 1', $problems === [] ? 'healthy' : 'degraded', $problems === [] ? 'Healthy: every component reports in' : 'Degraded: '.implode(', ', $problems));
        $lines[] = '# HELP cdnfoundry_dns_deployments_drifted DNS deployments that make the platform unhealthy: platform failures past their grace period, failed retirements and stale pending rows.';
        $lines[] = '# TYPE cdnfoundry_dns_deployments_drifted gauge';
        $lines[] = 'cdnfoundry_dns_deployments_drifted '.DnsDeployment::query()->drifted()->count();
        $lines[] = '# HELP cdnfoundry_dns_deployments_customer_rejected Zones PowerDNS refused because of the customer\'s record content; customer health, not a platform fault.';
        $lines[] = '# TYPE cdnfoundry_dns_deployments_customer_rejected gauge';
        $lines[] = 'cdnfoundry_dns_deployments_customer_rejected '.DnsDeployment::query()->customerRejected()->count();
        $lines[] = '# HELP cdnfoundry_dimension_health What a group of components answers: serving, management or observability (healthy=1, insufficient evidence is not healthy).';
        $lines[] = '# TYPE cdnfoundry_dimension_health gauge';
        foreach ($health->dimensions($components) as $dimension => $state) {
            $lines[] = sprintf('cdnfoundry_dimension_health{dimension="%s",status="%s"} %d', $dimension, $state['status'], $state['status'] === 'healthy' ? 1 : 0);
        }
        $lines[] = '# HELP cdnfoundry_customer_conditions Conditions of customers\' own domains by kind; customer health, never a platform fault.';
        $lines[] = '# TYPE cdnfoundry_customer_conditions gauge';
        foreach ($health->customerHealth() as $kind => $count) {
            $lines[] = sprintf('cdnfoundry_customer_conditions{kind="%s"} %d', $kind, $count);
        }
        // Active origin monitoring and durable usage: fixed-value labels only, never a domain, record, client or request.
        $lines[] = '# HELP cdnfoundry_origin_monitoring_enabled 1 when the platform switch for active origin monitoring is on.';
        $lines[] = '# TYPE cdnfoundry_origin_monitoring_enabled gauge';
        $lines[] = 'cdnfoundry_origin_monitoring_enabled '.(OriginMonitoring::enabled() ? 1 : 0);
        $lines[] = '# HELP cdnfoundry_origin_probe_tasks Origin probe tasks created in the last 10 minutes, by status.';
        $lines[] = '# TYPE cdnfoundry_origin_probe_tasks gauge';
        $probes = EdgeTask::query()->where('type', 'origin_test')->where('created_at', '>=', now()->subMinutes(10))->selectRaw('status, count(*) as total')->groupBy('status')->pluck('total', 'status');
        foreach (['pending', 'succeeded', 'failed'] as $status) {
            $lines[] = sprintf('cdnfoundry_origin_probe_tasks{status="%s"} %d', $status, (int) ($probes[$status] ?? 0));
        }
        $oldestProbe = EdgeTask::query()->where('type', 'origin_test')->where('status', 'pending')->min('created_at');
        $lines[] = '# HELP cdnfoundry_origin_probe_oldest_pending_seconds Age of the oldest origin probe task no edge has answered; 0 when none is waiting.';
        $lines[] = '# TYPE cdnfoundry_origin_probe_oldest_pending_seconds gauge';
        $lines[] = 'cdnfoundry_origin_probe_oldest_pending_seconds '.($oldestProbe === null ? 0 : max(0, (int) CarbonImmutable::parse($oldestProbe)->diffInSeconds(now(), true)));
        $usageUp = UsageDatabase::reachable();
        $lines[] = '# HELP cdnfoundry_usage_database_up 1 when the usage database answers; usage is stored on the control database unless a dedicated one is configured.';
        $lines[] = '# TYPE cdnfoundry_usage_database_up gauge';
        $lines[] = 'cdnfoundry_usage_database_up '.($usageUp ? 1 : 0);
        if ($usageUp) {
            $lines[] = '# HELP cdnfoundry_usage_incomplete_hours Usage hours of the last 48 that were built without telemetry for the whole fleet and are not final.';
            $lines[] = '# TYPE cdnfoundry_usage_incomplete_hours gauge';
            $lines[] = 'cdnfoundry_usage_incomplete_hours '.UsageDatabase::table('usage_coverage')->where('status', 'incomplete')->where('interval_start', '>=', now()->subHours(48))->count();
            $lines[] = '# HELP cdnfoundry_usage_counter_open_gaps Sequence gaps the counter ledger still holds for producers in their current generation; a gap is an interval nobody counted, never zero.';
            $lines[] = '# TYPE cdnfoundry_usage_counter_open_gaps gauge';
            $lines[] = 'cdnfoundry_usage_counter_open_gaps '.UsageCounterProducer::query()->whereNull('closed_at')->get(['open_gaps'])->sum(fn (UsageCounterProducer $producer): int => count($producer->open_gaps ?? []));
            $lines[] = '# HELP cdnfoundry_usage_counter_disagreeing_rows Hourly usage rows of the last 48 hours where the counter path and the analytics path differ by more than the tolerance.';
            $lines[] = '# TYPE cdnfoundry_usage_counter_disagreeing_rows gauge';
            $lines[] = 'cdnfoundry_usage_counter_disagreeing_rows '.UsageRollup::query()->where('granularity', 'hour')->where('interval_start', '>=', now()->subHours(48))->where('reconciliation->state', 'disagreed')->count();
            $newestCoverage = UsageDatabase::table('usage_coverage')->max('interval_end');
            if ($newestCoverage !== null) {
                $lines[] = '# HELP cdnfoundry_usage_coverage_age_seconds Time since the end of the newest hour whose usage was built; the finalizer is behind when it grows.';
                $lines[] = '# TYPE cdnfoundry_usage_coverage_age_seconds gauge';
                $lines[] = 'cdnfoundry_usage_coverage_age_seconds '.max(0, (int) CarbonImmutable::parse($newestCoverage)->diffInSeconds(now(), true));
            }
        }
        $disk = Cache::get(TelemetryDiskBudget::STATE_KEY);
        if (is_array($disk)) {
            $lines[] = '# HELP cdnfoundry_telemetry_disk_free_ratio Free share of the ClickHouse disk, counting parts waiting for removal, at the last disk budget check.';
            $lines[] = '# TYPE cdnfoundry_telemetry_disk_free_ratio gauge';
            $lines[] = 'cdnfoundry_telemetry_disk_free_ratio '.(float) $disk['free_ratio'];
            $lines[] = '# HELP cdnfoundry_telemetry_disk_minimum_free_ratio The free share under which the oldest telemetry partitions are dropped.';
            $lines[] = '# TYPE cdnfoundry_telemetry_disk_minimum_free_ratio gauge';
            $lines[] = 'cdnfoundry_telemetry_disk_minimum_free_ratio '.(float) $disk['minimum_ratio'];
            $lines[] = '# HELP cdnfoundry_telemetry_partitions_dropped_total Telemetry partitions dropped because the ClickHouse disk was low on free space.';
            $lines[] = '# TYPE cdnfoundry_telemetry_partitions_dropped_total counter';
            $lines[] = 'cdnfoundry_telemetry_partitions_dropped_total '.(int) $disk['dropped_total'];
            $lines[] = '# HELP cdnfoundry_telemetry_disk_budget_exhausted 1 when free space is under the minimum and only the kept floor of telemetry is left.';
            $lines[] = '# TYPE cdnfoundry_telemetry_disk_budget_exhausted gauge';
            $lines[] = 'cdnfoundry_telemetry_disk_budget_exhausted '.($disk['exhausted'] ? 1 : 0);
            $lines[] = '# HELP cdnfoundry_telemetry_disk_check_age_seconds Time since the last disk budget check that reached ClickHouse.';
            $lines[] = '# TYPE cdnfoundry_telemetry_disk_check_age_seconds gauge';
            $lines[] = 'cdnfoundry_telemetry_disk_check_age_seconds '.max(0, now()->getTimestamp() - (int) $disk['checked_at']);
        }
        $lines[] = 'cdnfoundry_edges_stale '.Edge::query()->where('enabled', true)->where(fn ($query) => $query->whereNull('last_heartbeat_at')->orWhere('last_heartbeat_at', '<', now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'))))->count();
        $enabledEdges = Edge::query()->where('enabled', true)->get(['capacity']);
        $lines[] = 'cdnfoundry_edge_gateways_unready '.$enabledEdges->filter(fn (Edge $edge): bool => ! ($edge->capacity['gateway']['ready'] ?? false))->count();
        if ($enabledEdges->every(fn (Edge $edge): bool => is_numeric($edge->capacity['gateway']['errors'] ?? null))) {
            $lines[] = 'cdnfoundry_edge_gateway_errors_total '.$enabledEdges->sum(fn (Edge $edge): int => (int) $edge->capacity['gateway']['errors']);
        }
        if ($enabledEdges->every(fn (Edge $edge): bool => is_numeric($edge->capacity['gateway']['candidate_rejections'] ?? null))) {
            $lines[] = 'cdnfoundry_edge_gateway_candidate_rejections_total '.$enabledEdges->sum(fn (Edge $edge): int => (int) $edge->capacity['gateway']['candidate_rejections']);
        }
        Edge::query()->where('enabled', true)->orderBy('id')->limit(200)->get()->each(function (Edge $edge) use (&$lines): void {
            $gateway = $edge->capacity['gateway'] ?? [];
            $revision = (int) ($gateway['active_revision'] ?? 0);
            $status = ($gateway['ready'] ?? false) ? 'healthy' : ($edge->last_heartbeat_at?->gte(now()->subSeconds(30)) ? 'degraded' : 'unavailable');
            $lines[] = sprintf('cdnfoundry_edge_runtime_state{edge="%s",pop="%s",component="gateway",status="%s",revision="%d"} 1', $edge->id, $this->label($edge->name), $status, $revision);
            $lines[] = sprintf('cdnfoundry_edge_runtime_version_drift{edge="%s",pop="%s"} %d', $edge->id, $this->label($edge->name), $edge->desired_runtime_versions !== null && $edge->runtime_versions !== $edge->desired_runtime_versions ? 1 : 0);
            foreach ([
                'ready' => 'ready',
                'active_revision' => 'active_revision',
                'routes' => 'routes',
                'listeners' => 'listeners',
                'connections_active' => 'connections_active',
                'connections_accepted' => 'connections_accepted_total',
                'connections_rejected' => 'connections_rejected_total',
                'errors' => 'errors_total',
                'activations' => 'activations_total',
                'candidate_rejections' => 'candidate_rejections_total',
            ] as $key => $metric) {
                if (! array_key_exists($key, $gateway)) {
                    continue;
                }
                $value = $key === 'ready' ? (($gateway[$key] ?? false) ? 1 : 0) : (int) ($gateway[$key] ?? 0);
                $lines[] = sprintf('cdnfoundry_edge_gateway_%s{edge="%s",pop="%s"} %d', $metric, $edge->id, $this->label($edge->name), $value);
            }
        });
        $popNames = Edge::query()->pluck('name', 'id')->all();
        EdgeCell::query()->with('edge')->orderBy('id')->limit(1000)->get()->each(function (EdgeCell $cell) use (&$lines, $popNames): void {
            $capacity = $cell->capacity ?? [];
            $pool = $cell->edge_pool_id ?? 0;
            $revision = (int) ($cell->edge->capacity['gateway']['active_revision'] ?? 0);
            $lines[] = sprintf('cdnfoundry_cell_runtime_state{edge="%s",pop="%s",pool="%s",cell="%s",status="%s",revision="%d"} 1', $cell->edge_id, $this->label($popNames[$cell->edge_id] ?? 'unknown'), $pool, $cell->name, $cell->status, $revision);
            if ($cell->edge_pool_id !== null && $cell->status !== 'stopped' && $capacity !== []) {
                $lines[] = sprintf('cdnfoundry_cell_ruleset_mismatch{edge="%s",pop="%s",pool="%s",cell="%s"} %d', $cell->edge_id, $this->label($popNames[$cell->edge_id] ?? 'unknown'), $pool, $cell->name, RulesetPins::state($capacity['ruleset_versions'] ?? null) === RulesetPins::MATCHING ? 0 : 1);
            }
            foreach ([['cache_usage', 'cache_limit', 'cache'], ['memory_usage', 'memory_limit', 'memory'], ['active_connections', 'connection_limit', 'connections']] as [$used, $limit, $resource]) {
                if (is_numeric($capacity[$used] ?? null) && is_numeric($capacity[$limit] ?? null)) {
                    $lines[] = sprintf('cdnfoundry_cell_capacity_ratio{edge="%s",pop="%s",pool="%s",cell="%s",resource="%s"} %.6f', $cell->edge_id, $this->label($popNames[$cell->edge_id] ?? 'unknown'), $pool, $cell->name, $resource, (float) $capacity[$limit] > 0 ? (float) $capacity[$used] / (float) $capacity[$limit] : 0);
                }
            }
        });
        EdgePoolEndpoint::query()->orderBy('id')->limit(1000)->get()->each(function (EdgePoolEndpoint $endpoint) use (&$lines): void {
            $lines[] = sprintf('cdnfoundry_pool_endpoint_state{edge="%s",pool="%s",endpoint="%s",status="%s",revision="%d"} 1', $endpoint->edge_id, $endpoint->edge_pool_id, $endpoint->id, $endpoint->gateway_state, $endpoint->revision);
            $lines[] = sprintf('cdnfoundry_pool_endpoint_published{edge="%s",pool="%s",endpoint="%s",reason="%s"} %d', $endpoint->edge_id, $endpoint->edge_pool_id, $endpoint->id, $endpoint->dns_reason ?? 'unknown', $endpoint->dns_published ? 1 : 0);
            $lines[] = sprintf('cdnfoundry_pool_endpoint_revision_mismatch{edge="%s",pool="%s",endpoint="%s"} %d', $endpoint->edge_id, $endpoint->edge_pool_id, $endpoint->id, $endpoint->gateway_revision < $endpoint->revision ? 1 : 0);
        });
        EdgePool::query()->where('enabled', true)->orderBy('id')->limit(1000)->get(['id', 'dns_fail_static'])->each(function (EdgePool $pool) use (&$lines): void {
            $lines[] = sprintf('cdnfoundry_pool_dns_fail_static{pool="%d"} %d', $pool->id, $pool->dns_fail_static ? 1 : 0);
        });
        Edge::query()->where('enabled', true)->whereNotNull('registered_at')->orderBy('id')->limit(1000)->get(['id', 'name', 'last_heartbeat_at', 'identity_certificate_expires_at', 'reported_identity_expires_at'])->each(function (Edge $edge) use (&$lines): void {
            $lines[] = sprintf('cdnfoundry_edge_heartbeat_age_seconds{edge="%s",pop="%s"} %d', $edge->id, $this->label($edge->name), $edge->last_heartbeat_at === null ? -1 : (int) $edge->last_heartbeat_at->diffInSeconds(now()));
            $expires = $edge->reported_identity_expires_at ?? $edge->identity_certificate_expires_at;
            if ($expires !== null) {
                $lines[] = sprintf('cdnfoundry_edge_identity_expires_seconds{edge="%s"} %d', $edge->id, $expires->timestamp - now()->timestamp);
            }
        });
        array_push($lines, ...$this->routeHealthLines());
        array_push($lines, ...$this->runtimeStoreLines());
        array_push($lines, ...$this->uploadScannerLines());
        $lines[] = '# HELP cdnfoundry_emergency_modes_active Emergency modes switched on and not yet expired.';
        $lines[] = '# TYPE cdnfoundry_emergency_modes_active gauge';
        $lines[] = 'cdnfoundry_emergency_modes_active '.EmergencyMode::query()->where('active', true)->where(fn ($query) => $query->whereNull('expires_at')->orWhere('expires_at', '>', now()))->count();
        $lines[] = '# HELP cdnfoundry_admin_logins_new_network_recent Administrator sign-ins in the last 15 minutes from a network that administrator had not used in the previous 30 days.';
        $lines[] = '# TYPE cdnfoundry_admin_logins_new_network_recent gauge';
        $lines[] = 'cdnfoundry_admin_logins_new_network_recent '.$this->newNetworkAdminLogins();
        $lines[] = '# HELP cdnfoundry_admin_logins_without_second_step_recent Administrator sign-ins in the last 15 minutes to an account that has no second sign-in step.';
        $lines[] = '# TYPE cdnfoundry_admin_logins_without_second_step_recent gauge';
        $lines[] = 'cdnfoundry_admin_logins_without_second_step_recent '.AuditLog::query()->where('action', 'auth.login')->where('created_at', '>=', now()->subMinutes(15))
            ->where('metadata->second_step', false)->whereHas('actor', fn ($query) => $query->where('type', UserType::Admin))->count();
        $lines[] = '# HELP cdnfoundry_edge_identity_new_address_recent Hosts whose identity was used in the last hour from an address that host never had before.';
        $lines[] = '# TYPE cdnfoundry_edge_identity_new_address_recent gauge';
        foreach (IdentityAddresses::newSince(now()->toImmutable()->subHour()) as $id => $name) {
            $lines[] = sprintf('cdnfoundry_edge_identity_new_address_recent{edge="%s",pop="%s"} 1', $id, $this->label($name));
        }
        $lines[] = '# HELP cdnfoundry_internal_certificate_expires_seconds Seconds until a certificate the control plane depends on ends.';
        $lines[] = '# TYPE cdnfoundry_internal_certificate_expires_seconds gauge';
        foreach (InternalCertificates::ends() as $name => $end) {
            $lines[] = sprintf('cdnfoundry_internal_certificate_expires_seconds{certificate="%s"} %d', $name, $end - now()->getTimestamp());
        }
        array_push($lines, ...$this->protectionLines());
        array_push($lines, ...$this->databaseRecoveryLines());
        $lines[] = '# HELP cdnfoundry_waf_scoring_failures_recent Requests the managed WAF could not score in the last 15 minutes, so inline inspection with unadjusted rules decided them.';
        $lines[] = '# TYPE cdnfoundry_waf_scoring_failures_recent gauge';
        $lines[] = 'cdnfoundry_waf_scoring_failures_recent '.$this->recentScoringFailures();
        $lines[] = '# HELP cdnfoundry_update_requests_failed Update requests whose deployment Fleet reported as failed.';
        $lines[] = '# TYPE cdnfoundry_update_requests_failed gauge';
        $lines[] = 'cdnfoundry_update_requests_failed '.UpdateRequest::query()->where('status', 'failed')->count();
        $lines[] = '# HELP cdnfoundry_update_requests_stalled Update requests that have been deploying for more than four hours without a result.';
        $lines[] = '# TYPE cdnfoundry_update_requests_stalled gauge';
        $lines[] = 'cdnfoundry_update_requests_stalled '.UpdateRequest::query()->where('status', 'deploying')->where('updated_at', '<', now()->subHours(4))->count();
        $lines[] = 'cdnfoundry_fleet_rollouts_paused '.FleetRollout::query()->where('status', 'paused')->count();
        $lines[] = 'cdnfoundry_tls_certificates_expiring '.TlsCertificate::query()->where('status', 'active')->where('expires_at', '<=', now()->addDays((int) app(PlatformSettings::class)->valueOrDefault('certificates', 'tls_expiry_alert_days')))->count();

        return $lines;
    }

    /**
     * The runtime store of the hosts that report one, while their heartbeat is fresh, and the records their cells refused.
     * One series per host or cell, none per domain. The lines of each metric are kept together, as the text format asks.
     *
     * @return list<string>
     */
    private function runtimeStoreLines(): array
    {
        $families = [
            'cdnfoundry_edge_store_used_ratio' => ['gauge', 'Size of the runtime store data file of an edge host divided by the map size or its volume size, whichever is smaller.'],
            'cdnfoundry_edge_store_write_failed' => ['gauge', 'Whether the last write to the runtime store of an edge host was refused.'],
            'cdnfoundry_edge_store_write_failures_total' => ['counter', 'Writes the runtime store of an edge host refused since its agent started.'],
            'cdnfoundry_cell_store_errors_total' => ['counter', 'Records a cell refused, or times it could not read the runtime store, since it started.'],
        ];
        $series = array_fill_keys(array_keys($families), []);
        $fresh = now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'));
        Edge::query()->with('cells.pool')->where('enabled', true)->where('last_heartbeat_at', '>=', $fresh)->orderBy('id')->limit(1000)->get()->each(function (Edge $edge) use (&$series): void {
            $labels = sprintf('edge="%s",pop="%s"', $edge->id, $this->label($edge->name));
            $store = $edge->capacity['store'] ?? null;
            if (is_array($store)) {
                // Whichever fills first: the map, or the volume, which is usually far smaller than the map's address space.
                $limit = min(array_filter([$store['map_bytes'] ?? 0, $store['volume_bytes'] ?? 0], fn (mixed $bytes): bool => $bytes > 0) ?: [0]);
                if (is_numeric($store['data_bytes'] ?? null) && $limit > 0) {
                    $series['cdnfoundry_edge_store_used_ratio'][] = sprintf('{%s} %.6f', $labels, $store['data_bytes'] / $limit);
                }
                $series['cdnfoundry_edge_store_write_failed'][] = sprintf('{%s} %d', $labels, $store['last_write_failed'] ? 1 : 0);
                $series['cdnfoundry_edge_store_write_failures_total'][] = sprintf('{%s} %d', $labels, $store['write_failures']);
            }
            foreach ($edge->cells as $cell) {
                /** @var EdgeCell $cell */
                if (is_numeric($cell->capacity['store_errors'] ?? null)) {
                    $series['cdnfoundry_cell_store_errors_total'][] = sprintf('{%s,pool="%s",cell="%s"} %d', $labels, $this->label($cell->pool->name ?? 'unassigned'), $cell->name, $cell->capacity['store_errors']);
                }
            }
        });
        $lines = [];
        foreach ($families as $metric => [$type, $help]) {
            if ($series[$metric] !== []) {
                array_push($lines, "# HELP {$metric} {$help}", "# TYPE {$metric} {$type}", ...array_map(fn (string $line): string => $metric.$line, $series[$metric]));
            }
        }

        return $lines;
    }

    /** Hosts that report route health, while their heartbeat is fresh. Hosts with it turned off have no series. */
    private function routeHealthLines(): array
    {
        $lines = [];
        $fresh = now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'));
        Edge::query()->where('enabled', true)->where('last_heartbeat_at', '>=', $fresh)->orderBy('id')->limit(1000)->get(['id', 'name', 'capacity'])->each(function (Edge $edge) use (&$lines): void {
            $report = $edge->capacity['route_health'] ?? null;
            if (! is_array($report)) {
                return;
            }
            $labels = sprintf('edge="%s",pop="%s"', $edge->id, $this->label($edge->name));
            $lines[] = sprintf('cdnfoundry_edge_route_withdrawn{%s} %d', $labels, $report['state'] === 'withdraw' ? 1 : 0);
            foreach (array_intersect(self::ROUTE_REASONS, $report['reasons'] ?? []) as $reason) {
                $lines[] = sprintf('cdnfoundry_edge_route_withdraw_reason{%s,reason="%s"} 1', $labels, $reason);
            }
        });

        return $lines === [] ? [] : ['# HELP cdnfoundry_edge_route_withdrawn Whether an edge host asks its route speaker to withdraw the site.', '# TYPE cdnfoundry_edge_route_withdrawn gauge', ...$lines];
    }

    /**
     * Scanner health for the edges whose pools promise upload scanning. An edge that is not reporting at all is left to
     * the heartbeat alert, so one outage does not raise two.
     *
     * @return list<string>
     */
    private function uploadScannerLines(): array
    {
        $lines = [
            '# HELP cdnfoundry_upload_scanner_ready Whether the upload scanner of an edge that offers upload scanning answers its cells.',
            '# TYPE cdnfoundry_upload_scanner_ready gauge',
            '# HELP cdnfoundry_upload_scanner_signature_age_seconds Age of the virus signature database that edge scanner is using.',
            '# TYPE cdnfoundry_upload_scanner_signature_age_seconds gauge',
        ];
        $fresh = now()->subSeconds(app(PlatformSettings::class)->integer('edge_runtime', 'heartbeat_fresh_seconds'));
        Edge::query()->where('enabled', true)->where('last_heartbeat_at', '>=', $fresh)
            ->whereHas('cells.pool', fn ($pool) => $pool->where('upload_scan_capable', true))
            ->orderBy('id')->limit(1000)->get()->each(function (Edge $edge) use (&$lines): void {
                $labels = sprintf('{edge="%s",pop="%s"}', $edge->id, $this->label($edge->name));
                $lines[] = 'cdnfoundry_upload_scanner_ready'.$labels.' '.($edge->uploadScannerLabel() === 'Ready' ? 1 : 0);
                $built = $edge->uploadScannerSignaturesAt();
                if ($built !== null) {
                    $lines[] = 'cdnfoundry_upload_scanner_signature_age_seconds'.$labels.' '.max(0, now()->timestamp - $built->timestamp);
                }
            });

        return $lines;
    }

    /**
     * How long changes take to reach the fleet: purge requests to applied, published edge artifacts to
     * applied, DNS deployments to deployed, and certificate issuance. Each value is derived from rows that
     * clear themselves once the change lands, so none of them is a lifetime counter.
     *
     * @return list<string>
     */
    private function propagationLines(): array
    {
        $age = fn (mixed $timestamp): int => $timestamp === null ? 0 : max(0, (int) CarbonImmutable::parse($timestamp)->diffInSeconds(now(), true));
        $span = fn (mixed $from, mixed $to): int => abs(CarbonImmutable::parse($to)->getTimestamp() - CarbonImmutable::parse($from)->getTimestamp());
        $hour = now()->subHour();
        $lines = [];

        $pendingPurge = CachePurge::query()->whereIn('status', ['pending', 'running'])->min('created_at');
        $settled = CachePurge::query()->where('status', 'succeeded')->where('updated_at', '>=', $hour)->orderByDesc('updated_at')->limit(500)->get(['created_at', 'updated_at']);
        $lines[] = '# HELP cdnfoundry_purge_pending_oldest_seconds Age of the oldest purge not yet applied on every PoP.';
        $lines[] = '# TYPE cdnfoundry_purge_pending_oldest_seconds gauge';
        $lines[] = 'cdnfoundry_purge_pending_oldest_seconds '.$age($pendingPurge);
        $lines[] = '# HELP cdnfoundry_purge_propagation_seconds_max Longest request-to-applied time of purges finished in the last hour.';
        $lines[] = '# TYPE cdnfoundry_purge_propagation_seconds_max gauge';
        $lines[] = 'cdnfoundry_purge_propagation_seconds_max '.(int) $settled->map(fn (CachePurge $purge): int => $span($purge->created_at, $purge->updated_at))->max();

        $unapplied = EdgeArtifact::query()->join('edges', 'edges.id', '=', 'edge_artifacts.edge_id')
            ->where('edges.enabled', true)->whereColumn('edge_artifacts.sequence', '>', 'edges.active_sequence');
        $lines[] = '# HELP cdnfoundry_config_pending_oldest_seconds Age of the oldest published edge artifact an enabled PoP has not applied.';
        $lines[] = '# TYPE cdnfoundry_config_pending_oldest_seconds gauge';
        $lines[] = 'cdnfoundry_config_pending_oldest_seconds '.$age((clone $unapplied)->min('edge_artifacts.created_at'));

        $lines[] = '# HELP cdnfoundry_dns_serial_pending_oldest_seconds Age of the oldest DNS deployment that has not reached its desired revision.';
        $lines[] = '# TYPE cdnfoundry_dns_serial_pending_oldest_seconds gauge';
        $lines[] = 'cdnfoundry_dns_serial_pending_oldest_seconds '.$age(DnsDeployment::query()->where('tombstone', false)->whereIn('status', ['pending', 'deploying', 'failed'])->whereColumn('desired_revision', '>', 'deployed_revision')->min('updated_at'));

        $day = now()->subDay();
        $lines[] = '# HELP cdnfoundry_acme_orders_day Managed certificate orders that finished in the last 24 hours, by result.';
        $lines[] = '# TYPE cdnfoundry_acme_orders_day gauge';
        foreach (['succeeded', 'failed'] as $status) {
            $lines[] = sprintf('cdnfoundry_acme_orders_day{status="%s"} %d', $status, TlsOrder::query()->where('status', $status)->where('finished_at', '>=', $day)->count());
        }
        $issued = TlsOrder::query()->where('status', 'succeeded')->where('finished_at', '>=', $day)->whereNotNull('started_at')->orderByDesc('finished_at')->limit(500)->get(['started_at', 'finished_at']);
        $lines[] = '# HELP cdnfoundry_acme_issuance_seconds_max Longest issuance of a managed certificate finished in the last 24 hours.';
        $lines[] = '# TYPE cdnfoundry_acme_issuance_seconds_max gauge';
        $lines[] = 'cdnfoundry_acme_issuance_seconds_max '.(int) $issued->map(fn (TlsOrder $order): int => $span($order->started_at, $order->finished_at))->max();

        return $lines;
    }

    /**
     * What the database recovery service last recorded. Without a record recovery is off, and no line is written, so its
     * alerts stay quiet. Ages grow while the record stands still, so a stopped service is noticed.
     *
     * @return list<string>
     */
    private function databaseRecoveryLines(): array
    {
        $row = DB::table('database_recovery_status')->where('id', 1)->first();
        if ($row === null) {
            return [];
        }
        $status = json_decode((string) $row->data, true) ?: [];
        $since = CarbonImmutable::parse($row->updated_at);
        // What never happened is as old as the service's watching of it.
        $age = fn (string $key): int => (int) max(0, now()->getTimestamp() - (int) (($status[$key] ?? 0) ?: ($status['watching_since'] ?? $since->getTimestamp())));
        $lines = [];
        foreach ([
            'cdnfoundry_database_log_stored_age_seconds' => ['Seconds since the backup repository last confirmed new write-ahead log.', $age('log_stored_at')],
            'cdnfoundry_database_log_waiting_bytes' => ['Write-ahead log waiting on the database host to be stored.', (int) ($status['waiting_log_bytes'] ?? 0)],
            'cdnfoundry_database_copy_age_seconds' => ['Age of the newest backup of the control database in the repository.', $age('newest_copy_at')],
            'cdnfoundry_database_copies' => ['Backups of the control database held in the repository.', (int) ($status['copies'] ?? 0)],
        ] as $name => [$help, $value]) {
            array_push($lines, "# HELP {$name} {$help}", "# TYPE {$name} gauge", "{$name} {$value}");
        }
        if (isset($status['trial_at'])) {
            foreach ([
                'cdnfoundry_database_trial_restore_success' => ['Whether the last trial restore of the control database succeeded.', ($status['trial_ok'] ?? false) ? 1 : 0],
                'cdnfoundry_database_trial_restore_age_seconds' => ['Seconds since the last trial restore of the control database.', $age('trial_at')],
                'cdnfoundry_database_trial_restore_duration_seconds' => ['How long the last trial restore of the control database took.', (float) ($status['trial_seconds'] ?? 0)],
            ] as $name => [$help, $value]) {
                array_push($lines, "# HELP {$name} {$help}", "# TYPE {$name} gauge", "{$name} {$value}");
            }
        }

        return $lines;
    }

    private function newNetworkAdminLogins(): int
    {
        $recent = AuditLog::query()->where('action', 'auth.login')->where('created_at', '>=', now()->subMinutes(15))
            ->whereHas('actor', fn ($query) => $query->where('type', 'admin'))->orderBy('id')->limit(200)->get(['id', 'actor_id', 'ip_address', 'created_at']);
        $count = 0;
        foreach ($recent as $login) {
            $network = ClientNetwork::key($login->ip_address);
            if ($network === null) {
                continue;
            }
            $seen = AuditLog::query()->where('action', 'auth.login')->where('actor_id', $login->actor_id)->where('id', '<', $login->id)
                ->where('created_at', '>=', CarbonImmutable::parse($login->created_at)->subDays(30))->whereNotNull('ip_address')->distinct()->limit(500)->pluck('ip_address')
                ->contains(fn (string $address): bool => ClientNetwork::key($address) === $network);
            $count += $seen ? 0 : 1;
        }

        return $count;
    }

    /** @return list<string> */
    private function protectionLines(): array
    {
        // Only the newest entries are looked at, so a scrape costs the same however long the audit log is.
        $floor = (int) AuditLog::query()->max('id') - 20000;
        $recent = fn () => AuditLog::query()->where('id', '>', $floor)->where('created_at', '>=', now()->subMinutes(10))
            ->whereHas('actor', fn ($query) => $query->where('type', UserType::Admin));

        return [
            '# HELP cdnfoundry_destructive_actions_recent Deletions and typed overrides by administrators in the last 10 minutes.',
            '# TYPE cdnfoundry_destructive_actions_recent gauge',
            'cdnfoundry_destructive_actions_recent{kind="deletion"} '.$recent()->where('action', 'like', '%delete%')->count(),
            'cdnfoundry_destructive_actions_recent{kind="override"} '.$recent()->where('action', 'platform.safeguard_overridden')->count(),
            '# HELP cdnfoundry_protection_weakened_recent Times an account protection setting was weakened in the last 15 minutes.',
            '# TYPE cdnfoundry_protection_weakened_recent gauge',
            'cdnfoundry_protection_weakened_recent '.AuditLog::query()->where('action', 'protection.weakened')->where('created_at', '>=', now()->subMinutes(15))->count(),
            '# HELP cdnfoundry_audit_chain_broken Whether a check found a removed or changed audit entry.',
            '# TYPE cdnfoundry_audit_chain_broken gauge',
            'cdnfoundry_audit_chain_broken '.(int) AuditChain::isBroken(),
            '# HELP cdnfoundry_platform_frozen Whether changes to desired state are frozen.',
            '# TYPE cdnfoundry_platform_frozen gauge',
            'cdnfoundry_platform_frozen '.(int) Freeze::active(),
        ];
    }

    /** A value safe inside a Prometheus label: one line, with quotes and backslashes escaped. */
    private function label(string $value): string
    {
        return addcslashes(str_replace(["\n", "\r"], ' ', $value), '"\\');
    }

    /** Scoring failures cells reported in the last 15 minutes, from the per-minute slots of the hourly event rows. */
    private function recentScoringFailures(): int
    {
        $since = intdiv(now()->timestamp, 60) - 15;
        $total = 0;
        SecurityEvent::query()->where('reason_code', 'waf_inspection_failed')->where('occurred_at', '>=', now()->subMinutes(75))
            ->select(['id', 'details'])->cursor()->each(function (SecurityEvent $event) use ($since, &$total): void {
                foreach ((array) ($event->details['minutes'] ?? []) as $minute => $count) {
                    if ((int) $minute >= $since) {
                        $total += (int) $count;
                    }
                }
            });

        return $total;
    }
}
