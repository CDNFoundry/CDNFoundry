<?php

use App\Octane\LimitRequestTime;
use App\Octane\ResetWorkerState;
use App\Octane\RestoreClientAddress;
use Laravel\Octane\Contracts\OperationTerminated;
use Laravel\Octane\Events\RequestReceived;
use Laravel\Octane\Events\TaskReceived;
use Laravel\Octane\Events\TickReceived;
use Laravel\Octane\Events\WorkerErrorOccurred;
use Laravel\Octane\Events\WorkerStarting;
use Laravel\Octane\Events\WorkerStopping;
use Laravel\Octane\Listeners\CloseMonologHandlers;
use Laravel\Octane\Listeners\EnsureUploadedFilesAreValid;
use Laravel\Octane\Listeners\EnsureUploadedFilesCanBeMoved;
use Laravel\Octane\Listeners\FlushOnce;
use Laravel\Octane\Listeners\FlushTemporaryContainerInstances;
use Laravel\Octane\Listeners\ReportException;
use Laravel\Octane\Listeners\StopWorkerIfNecessary;
use Laravel\Octane\Octane;

/*
 * The optional Octane mode. Nothing here is used while PHP-FPM serves: the package's service provider is registered
 * only when CDNF_APPLICATION_SERVER is `octane`, which only the `octane` service of the Compose release sets.
 */
// A checkout whose dependencies were installed before the package was added keeps serving with PHP-FPM.
if (! class_exists(Octane::class)) {
    return ['application_server' => 'fpm'];
}

return [
    'application_server' => env('CDNF_APPLICATION_SERVER', 'fpm'),
    'server' => 'swoole',
    'https' => false,

    'listeners' => [
        WorkerStarting::class => [
            EnsureUploadedFilesAreValid::class,
            EnsureUploadedFilesCanBeMoved::class,
        ],
        RequestReceived::class => [
            ...Octane::prepareApplicationForNextOperation(),
            ...Octane::prepareApplicationForNextRequest(),
            LimitRequestTime::class,
            RestoreClientAddress::class,
            ResetWorkerState::class,
        ],
        TaskReceived::class => [
            ...Octane::prepareApplicationForNextOperation(),
            ResetWorkerState::class,
        ],
        TickReceived::class => [
            ...Octane::prepareApplicationForNextOperation(),
            ResetWorkerState::class,
        ],
        OperationTerminated::class => [
            LimitRequestTime::class,
            FlushOnce::class,
            FlushTemporaryContainerInstances::class,
            // Every request ends with the application's static state and its database and Valkey connections released, so
            // the next request behaves as the first request of a new PHP-FPM process.
            ResetWorkerState::class,
        ],
        WorkerErrorOccurred::class => [
            ReportException::class,
            StopWorkerIfNecessary::class,
        ],
        WorkerStopping::class => [
            CloseMonologHandlers::class,
        ],
    ],

    'warm' => Octane::defaultServicesToWarm(),
    'flush' => [],
    'tables' => [],
    'tick' => false,

    // Megabytes of worker memory above which PHP collects cycles after a request.
    'garbage' => 50,
    // No task workers. Octane reads `--task-workers=0` as "not given" and would start one for every CPU instead,
    // each a whole application in memory.
    'task_workers' => 0,

    // Seconds; the same bound the web server gives PHP-FPM. Octane's own limit stays off, see LimitRequestTime.
    'request_time_limit' => 60,
    'max_execution_time' => 0,
    'state_file' => '/tmp/octane-server-state.json',

    'swoole' => [
        'options' => [
            'log_file' => '/dev/stderr',
            'http_compression' => false,
            // A stopping worker finishes its request before it is replaced or the container stops.
            'max_wait_time' => 60,
        ],
    ],
];
