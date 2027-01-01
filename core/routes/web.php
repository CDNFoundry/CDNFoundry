<?php

use App\Http\Controllers\Admin\UsageController as AdminUsageController;
use App\Http\Controllers\AlertmanagerReceiverController;
use App\Http\Controllers\ChangeLogDeliveryController;
use App\Http\Controllers\EdgeAgentController;
use App\Http\Controllers\EdgeUsageReportController;
use App\Http\Controllers\HealthController;
use App\Http\Controllers\LogExportController;
use App\Http\Controllers\MetricsController;
use App\Http\Controllers\PurgeLogController;
use App\Http\Controllers\UsageController;
use App\Support\Impersonation;
use Illuminate\Cookie\Middleware\AddQueuedCookiesToResponse;
use Illuminate\Cookie\Middleware\EncryptCookies;
use Illuminate\Foundation\Http\Middleware\PreventRequestForgery;
use Illuminate\Http\Request;
use Illuminate\Session\Middleware\StartSession;
use Illuminate\Support\Facades\Route;
use Illuminate\View\Middleware\ShareErrorsFromSession;

Route::prefix('edge/v1')->middleware(['api', 'control.epoch'])->group(function (): void {
    Route::post('/register', [EdgeAgentController::class, 'register'])->middleware('throttle:edge-register');
    Route::middleware(['edge.auth', 'throttle:edge-agent'])->group(function (): void {
        Route::post('/identity/renew', [EdgeAgentController::class, 'renewIdentity']);
    });
    Route::middleware(['edge.auth', 'edge.serving:pop,hub', 'throttle:change-log-delivery'])->group(function (): void {
        // The signed change log: regional hubs read it here, and agents fall back to it when no hub answers.
        Route::get('/change-log/segments', [ChangeLogDeliveryController::class, 'segments']);
        Route::get('/change-log/snapshot', [ChangeLogDeliveryController::class, 'snapshot']);
        Route::get('/change-log/segments/{first}', [ChangeLogDeliveryController::class, 'segment'])->whereNumber('first');
        Route::get('/change-log/objects/{digest}', [ChangeLogDeliveryController::class, 'object'])->where('digest', '[0-9a-f]{64}');
        Route::post('/hub/heartbeat', [ChangeLogDeliveryController::class, 'hubHeartbeat']);
    });
    // Every enrolled host follows the control nodes; a DNS node follows nothing else of the change log.
    Route::get('/control-addresses', [EdgeAgentController::class, 'controlAddresses'])->middleware(['edge.auth', 'throttle:change-log-delivery']);
    Route::get('/identity-authorities', [EdgeAgentController::class, 'identityAuthorities'])->middleware(['edge.auth', 'throttle:change-log-delivery']);
    // Zone transfers: a PoP with DNS, or a DNS-only node, reads the transfer settings and the changed zones.
    Route::middleware(['edge.auth', 'edge.serving:pop,dns', 'throttle:edge-agent'])->group(function (): void {
        Route::get('/dns/transfer', [EdgeAgentController::class, 'dnsTransfer']);
        Route::get('/dns/changes', [EdgeAgentController::class, 'dnsChanges']);
    });
    Route::post('/dns/heartbeat', [EdgeAgentController::class, 'dnsHeartbeat'])->middleware(['edge.auth', 'edge.serving:dns', 'throttle:edge-agent']);
    // The purge log: an agent that keeps purge markers in its store reads it here, and so does a hub that relays it.
    Route::get('/purge-log', [PurgeLogController::class, 'entries'])->middleware(['edge.auth', 'edge.serving:pop,hub', 'throttle:purge-log']);
    Route::middleware(['edge.auth', 'edge.serving', 'throttle:purge-log'])->group(function (): void {
        Route::post('/purge-log/applied', [PurgeLogController::class, 'applied']);
    });
    Route::middleware(['edge.auth', 'edge.serving', 'throttle:edge-agent'])->group(function (): void {
        Route::post('/heartbeat', [EdgeAgentController::class, 'heartbeat']);
        Route::post('/usage/reports', [EdgeUsageReportController::class, 'store']);
        Route::get('/probes/targets', [EdgeAgentController::class, 'probeTargets']);
        Route::post('/probes', [EdgeAgentController::class, 'probeResults']);
        Route::get('/gateway/config', [EdgeAgentController::class, 'gatewayConfig']);
        Route::get('/challenge-keys', [EdgeAgentController::class, 'challengeKeys']);
        Route::get('/crawler-ranges', [EdgeAgentController::class, 'crawlerRanges']);
        Route::get('/listed-networks', [EdgeAgentController::class, 'listedNetworks']);
        Route::get('/rate-mitigations', [EdgeAgentController::class, 'rateMitigations']);
        Route::get('/origin-policy', [EdgeAgentController::class, 'originPolicy']);
        Route::get('/config/manifest', [EdgeAgentController::class, 'manifest']);
        Route::get('/config/artifacts/{checksum}', [EdgeAgentController::class, 'artifact']);
        Route::get('/key-epochs', [EdgeAgentController::class, 'keyEpochs']);
        Route::get('/certificates/{certificate}/key', [EdgeAgentController::class, 'certificateKey']);
        Route::get('/config/full', [EdgeAgentController::class, 'full']);
        Route::post('/config/applied', [EdgeAgentController::class, 'applied']);
        Route::post('/config/rejected', [EdgeAgentController::class, 'rejected']);
        Route::get('/tasks', [EdgeAgentController::class, 'tasks']);
        Route::post('/tasks/{task}/result', [EdgeAgentController::class, 'taskResult']);
    });
});

Route::get('/', function () {
    return view('welcome');
});
Route::get('/health', [HealthController::class, 'page'])->name('service-health');
Route::get('/metrics', MetricsController::class);
// Alertmanager's private receiver; it answers 404 without the monitoring token.
Route::post('/internal/alertmanager', AlertmanagerReceiverController::class)->withoutMiddleware([
    EncryptCookies::class, AddQueuedCookiesToResponse::class, StartSession::class, ShareErrorsFromSession::class, PreventRequestForgery::class,
]);
// Public and secret-free: lets a node and an operator learn the epoch before starting services.
Route::get('/control-state', [HealthController::class, 'controlState'])->withoutMiddleware([
    EncryptCookies::class, AddQueuedCookiesToResponse::class, StartSession::class, ShareErrorsFromSession::class, PreventRequestForgery::class,
]);

Route::middleware(['auth', 'account.active'])->group(function (): void {
    Route::get('/log-exports/{operation}/download', [LogExportController::class, 'download'])->name('log-exports.download');
    Route::get('/app/analytics/domains/{domain}/usage.csv', [UsageController::class, 'csv'])
        ->name('app.analytics.usage.csv');
    Route::get('/admin/telemetry/usage.csv', [AdminUsageController::class, 'csv'])
        ->middleware('admin')
        ->name('admin.telemetry.usage.csv');
});

// Back from acting as a domain user to the administrator who started it.
Route::post('/impersonation/leave', function (Request $request) {
    abort_unless(Impersonation::leave($request), 403, 'This session is not acting as another user.');

    return redirect('/admin/users');
})->middleware('auth')->name('impersonation.leave');
