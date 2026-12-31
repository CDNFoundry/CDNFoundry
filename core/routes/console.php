<?php

use App\Jobs\PublishChangeLogSegments;
use App\Jobs\ReconcilePlatformDnsIdentity;
use App\Jobs\RunScheduledCommand;
use App\Jobs\SealAuditChain;
use App\Models\IdempotencyKey;
use App\Support\Cluster;
use App\Support\ControlPlane;
use App\Support\Protection\Freeze;
use App\Support\ResticBackupRepository;
use Illuminate\Foundation\Inspiring;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Schedule;

Artisan::command('inspire', function () {
    $this->comment(Inspiring::quote());
})->purpose('Display an inspiring quote');

// With several application nodes a queue worker runs the minute commands, which saves a PHP process start each, and work on the
// control host's local files goes to the lane only that host consumes. A single node runs each command from the scheduler.
$run = fn (string $command, string $lane = 'scheduled') => Cluster::enabled()
    ? Schedule::job(new RunScheduledCommand($command, $lane))->name($command)
    : Schedule::command($command);

Schedule::command('horizon:snapshot')->everyFiveMinutes()->withoutOverlapping();
Schedule::command('model:prune', ['--model' => IdempotencyKey::class])->hourly()->withoutOverlapping();
$run('cdnf:rate-limits:aggregate')->everyMinute()->withoutOverlapping();
$run('cdnf:client-reputation:aggregate')->everyMinute()->withoutOverlapping();
Schedule::command('cdnf:challenge-keys:maintain')->everyFiveMinutes()->withoutOverlapping();
// Queues the download of the crawler address lists; nothing happens while the feature is off.
Schedule::command('cdnf:crawlers:refresh')->everySixHours()->withoutOverlapping();
$run('cdnf:dns:deprovision-due')->everyMinute()->withoutOverlapping();
$run('cdnf:analytics:publish-zones')->everyMinute()->withoutOverlapping();
Schedule::command('cdnf:dns:repair-drift')->everyFiveMinutes()->withoutOverlapping();
$run('cdnf:domains:expire-claims')->everyMinute()->withoutOverlapping();
$run('cdnf:domains:dispatch-nameserver-checks')->everyMinute()->withoutOverlapping();
Schedule::command('cdnf:domains:dispatch-registration-checks')->everyFiveMinutes()->withoutOverlapping();
$run('cdnf:domains:finalize-deprovisioning')->everyMinute()->withoutOverlapping();
$run('cdnf:edge:complete-placement-drains')->everyMinute()->withoutOverlapping();
$run('cdnf:edge:promote-placements')->everyMinute()->withoutOverlapping();
$run('cdnf:edge:reconcile-stale-placements')->everyMinute()->withoutOverlapping();
$run('cdnf:edge:dispatch-origin-checks')->everyMinute()->withoutOverlapping();
$run('cdnf:edge:expire-origin-probes')->everyMinute()->withoutOverlapping();
Schedule::job(new PublishChangeLogSegments)->everyMinute()->withoutOverlapping();
Schedule::job(new SealAuditChain)->everyMinute()->withoutOverlapping();
Schedule::command('cdnf:change-log:recompile')->everyFiveMinutes()->withoutOverlapping();
$run('cdnf:change-log:snapshot')->everyFiveMinutes()->withoutOverlapping();
Schedule::command('cdnf:change-log:prune')->hourly()->withoutOverlapping();
Schedule::command('cdnf:edge:prune-revisions')->dailyAt('02:30')->withoutOverlapping();
Schedule::job(new ReconcilePlatformDnsIdentity)->everyMinute()->withoutOverlapping();
Schedule::command('cdnf:tls:dispatch-maintenance')->hourly()->withoutOverlapping();
Schedule::command('cdnf:tls:dispatch-maintenance --orders-only')->everyFiveMinutes()->withoutOverlapping();
$run('cdnf:security:expire-incidents')->everyMinute()->withoutOverlapping();
$run('cdnf:security:reconcile-readiness')->everyMinute()->withoutOverlapping();
Schedule::command('cdnf:notifications:origin-errors')->everyFiveMinutes()->withoutOverlapping();
Schedule::command('cdnf:telemetry:enforce-disk-budget')->everyFiveMinutes()->withoutOverlapping();
Schedule::command('cdnf:notifications:traffic-jumps')->everyFiveMinutes()->withoutOverlapping();
$run('cdnf:client-security:sync-scripts')->everyMinute()->withoutOverlapping();
$run('cdnf:notifications:security-mitigations')->everyMinute()->withoutOverlapping();
$run('cdnf:log-exports:prune', 'log_exports')->hourly()->withoutOverlapping();
$run('cdnf:log-push:dispatch')->everyMinute()->withoutOverlapping();
$run('cdnf:health:publish')->everyMinute()->withoutOverlapping();
$run('cdnf:metrics:snapshot')->everyMinute()->withoutOverlapping();
$run('cdnf:waf:expire-exclusions')->everyMinute()->withoutOverlapping();
// Watched addresses of Internet Intelligence; nothing is measured or asked while it is off.
$run('cdnf:internet:run')->everyMinute()->withoutOverlapping();
// Public lists an administrator turned on; each source is read on its own interval.
$run('cdnf:threat-lists:update')->everyFiveMinutes()->withoutOverlapping();
Schedule::command('cdnf:usage:finalize')->hourlyAt(20)->withoutOverlapping();
Schedule::command('cdnf:usage:reconcile')->hourlyAt(35)->withoutOverlapping();
Schedule::command('cdnf:audit:prune', ['--batches' => 1000])->dailyAt('03:10')->withoutOverlapping();
Schedule::command('cdnf:security-events:prune', ['--batches' => 1000])->dailyAt('03:20')->withoutOverlapping();
Schedule::command('cdnf:operations:prune', ['--batches' => 1000])->dailyAt('03:30')->withoutOverlapping();
Schedule::command('cdnf:assistant:publish-usage')->dailyAt('04:35')->withoutOverlapping();
Schedule::command('cdnf:history:prune', ['--batches' => 1000])->dailyAt('03:35')->withoutOverlapping();
Schedule::command('cdnf:usage:compact')->dailyAt('03:45')->withoutOverlapping();
Schedule::command('queue:prune-failed', ['--hours' => 2160])->dailyAt('03:50')->withoutOverlapping();
Schedule::command('sanctum:prune-expired', ['--hours' => 24])->dailyAt('03:55')->withoutOverlapping();
// The monthly usage report waits a day after month end, so the last hour's rollup is final. The operations report is weekly.
$run('cdnf:reports:build usage', 'log_exports')->monthlyOn(2, '03:40')->withoutOverlapping();
$run('cdnf:reports:build operations', 'log_exports')->weeklyOn(1, '06:00')->withoutOverlapping();
Schedule::command('cdnf:backups:create')->dailyAt('01:30')->withoutOverlapping()
    ->when(fn (): bool => app(ResticBackupRepository::class)->configured());
Schedule::command('cdnf:backups:maintain prune')->dailyAt('04:10')->withoutOverlapping()
    ->when(fn (): bool => app(ResticBackupRepository::class)->configured());
Schedule::command('cdnf:backups:maintain check')->weeklyOn(0, '05:00')->withoutOverlapping()
    ->when(fn (): bool => app(ResticBackupRepository::class)->configured());
Schedule::call(fn () => Cache::put('operations:scheduler_heartbeat', now()->toIso8601String(), now()->addMinutes(10)))->name('operations.scheduler-heartbeat')->everyMinute()->withoutOverlapping();

Schedule::command('cdnf:control:observe')->everyMinute()->withoutOverlapping();

// Demo PoPs of a development stack have no agent, so this keeps the ones that report current.
// In process and well inside the heartbeat window: one minute apart, every demo PoP would fail between two runs.
Schedule::call(fn () => Artisan::call('cdnf:development:demo', ['--heartbeat' => true]))->name('development-demo-heartbeat')->everyFifteenSeconds()->environments(['local']);

// A node that is not the writable active control node runs no scheduled work: a returning old active
// node or a standby with its scheduler started must not repeat backups, renders, or TLS maintenance.
// With several application nodes, only the scheduler that holds the lease runs them.
foreach (Schedule::events() as $event) {
    $event->when(fn (): bool => ControlPlane::mayRun() && Cluster::leads())->onOneServer();
    // While frozen, nothing that deletes evidence or removes a domain runs.
    foreach (Freeze::SCHEDULE_PAUSED as $paused) {
        if (str_contains($event->command.' '.$event->description, $paused)) {
            $event->skip(fn (): bool => Freeze::active());
        }
    }
    // A command lost with its node must not stay marked as running for the framework's day.
    if (Cluster::enabled() && $event->withoutOverlapping) {
        $event->expiresAt = 10;
    }
}
if (Cluster::enabled()) {
    Schedule::call(Cluster::tick(...))->name('cluster.scheduler-lease')->everyTenSeconds();
}
Schedule::command('cdnf:control:enforce')->everyMinute()->withoutOverlapping();
