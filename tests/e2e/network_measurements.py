#!/usr/bin/env python3
"""Network measurements of the real worker on a small routed network, stored and judged on a disposable PostgreSQL.

The agent image is built from the working tree and its worker runs with the limits Compose gives it: read-only root, no
capabilities, no new privileges, 128 MB, 0.25 CPU. It measures a web server behind a router, a port where nothing listens, an
address where nothing answers and an address that is not allowed, all over private test networks and never over the Internet.
The same worker must still answer an origin check while a slow measurement runs, and refuse a burst it has no room for.

The answers of the worker then go through the real migration, models and incident rules on PostgreSQL, which also has to refuse
rows that break the constraints. Needs Docker and a host PHP with pdo_pgsql. Run from the repository root.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

STARTED = time.monotonic()
ROOT = Path(__file__).resolve().parents[2]
SUFFIX = uuid.uuid4().hex[:10]
IMAGE = 'cdnfoundry/edge-agent:measurement-e2e'
NGINX = 'nginx:1.30.3-alpine'
NEAR, FAR = f'cdnf-measure-near-{SUFFIX}', f'cdnf-measure-far-{SUFFIX}'
WORKER, ROUTER, TARGET, DATABASE = (f'cdnf-measure-{name}-{SUFFIX}' for name in ('worker', 'router', 'target', 'postgres'))
POSTGRES = 'postgres@sha256:9a8afca54e7861fd90fab5fdf4c42477a6b1cb7d293595148e674e0a3181de15'

PHP = r'''<?php
require getenv('CDNF_QUALIFICATION_ROOT').'/core/vendor/autoload.php';
$app = require getenv('CDNF_QUALIFICATION_ROOT').'/core/bootstrap/app.php';
$app->useStoragePath(getenv('CDNF_QUALIFICATION_STORAGE'));
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
if (app()->environment() !== 'qualification' || config('database.connections.pgsql.host') !== '127.0.0.1' || config('database.connections.pgsql.database') !== 'cdnf_measurement_qualification') {
    throw new RuntimeException('Disposable database identity guard failed');
}
use App\Models\{NetworkIncident, NetworkMeasurement, NetworkTarget};
use App\Support\Internet\{IncidentRules, RouteObserver};
use Illuminate\Support\Facades\{Artisan, DB, Queue};
Queue::fake();
Artisan::call('migrate', ['--force' => true]);
$results = json_decode((string) file_get_contents(getenv('CDNF_RESULTS')), true, 32, JSON_THROW_ON_ERROR);
$checks = [];
$target = NetworkTarget::query()->create(['kind' => 'address', 'value' => '8.8.8.8', 'checks' => ['ping', 'tcp'], 'expected_origins' => [64500]])->refresh();
$row = fn (string $edge, array $result): NetworkMeasurement => tap(NetworkMeasurement::query()->create(['network_target_id' => $target->id, 'edge_id' => sprintf('00000000-0000-4000-8000-%012d', ord($edge)), 'edge_name' => $edge, 'region' => $edge,
    'address' => '8.8.8.8', 'family' => 4, 'status' => 'pending']), fn (NetworkMeasurement $row) => $row->finish(true, $result, null));
$good = $row('a', $results['answered']);
$checks['a real answer is stored as reachable'] = $good->refresh()->reachable === true && $good->latency_ms > 0 && $good->result['trace']['state'] === 'reached';
foreach (['a', 'b', 'a', 'b'] as $edge) {
    $silent = $row($edge, $results['silent']);
}
$checks['a real silence is stored as unreachable'] = $silent->refresh()->reachable === false;
IncidentRules::evaluate($target);
$incident = NetworkIncident::query()->where('status', 'open')->first();
$checks['two edges open one incident'] = $incident?->kind === 'unreachable' && $incident->confidence === 'medium';
$row('a', $results['answered']);
$row('b', $results['answered']);
IncidentRules::evaluate($target);
$checks['an answer closes it'] = $incident?->refresh()->status === 'recovered';
$route = ['resource' => '8.8.8.0/24', 'state' => 'announced', 'covering_prefix' => null, 'origins' => [64500], 'upstreams' => [['asn' => 64510, 'share' => 95.0]], 'networks' => [], 'paths' => [], 'seen' => 3, 'observers' => 4, 'rpki_state' => 'valid', 'roas' => [], 'observed_at' => ''];
RouteObserver::record($target, 'ris', $route);
RouteObserver::record($target, 'ris', $route);
RouteObserver::record($target, 'ris', [...$route, 'origins' => [64666]]);
$checks['routes compare after a round trip through jsonb'] = $target->routes()->count() === 2 && $target->events()->pluck('kind')->all() === ['origin_changed'];
foreach ([
    'an unknown kind' => "INSERT INTO network_targets (kind, value, checks, expected_origins) VALUES ('shell', 'x', '[]', '[]')",
    'a free interval' => "UPDATE network_targets SET interval_minutes = 1",
    'an object as a list' => "UPDATE network_targets SET checks = '{}'",
    'a finished row without a time' => "UPDATE network_measurements SET finished_at = null WHERE status = 'completed'",
    'an open incident without a key' => "UPDATE network_incidents SET status = 'open'",
    'a third route source' => "UPDATE network_routes SET source = 'other'",
] as $name => $statement) {
    try {
        DB::statement($statement);
        $checks["{$name} is refused"] = false;
    } catch (Illuminate\Database\QueryException $exception) {
        $checks["{$name} is refused"] = in_array($exception->errorInfo[0] ?? null, ['23514'], true);
    }
}
$migration = require getenv('CDNF_QUALIFICATION_ROOT').'/core/database/migrations/2026_12_31_000100_add_internet_intelligence.php';
$migration->down();
$checks['the migration goes back and forward'] = ! Illuminate\Support\Facades\Schema::hasTable('network_targets');
$migration->up();
$checks['the feature is off after it'] = json_decode(DB::table('system_settings')->where('group', 'internet')->value('values'), true)['enabled'] === false;
echo json_encode($checks);
'''


def run(*command: str, check: bool = True, timeout: int = 300, env: dict | None = None) -> subprocess.CompletedProcess:
    done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env)
    if check and done.returncode:
        raise SystemExit(f"{' '.join(command[:4])}\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}")
    return done


def call(path: str, worker: str, task: dict) -> tuple[str, dict]:
    out = run('curl', '-s', '--max-time', '100', '--unix-socket', worker, '-X', 'POST', f'http://worker/{path}', '-d', json.dumps(task), '-w', '\n%{http_code}', check=False).stdout
    body, _, code = out.rpartition('\n')
    try:
        return code, json.loads(body)
    except ValueError:
        return code, {}


def address(container: str, network: str) -> str:
    return run('docker', 'inspect', '-f', f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}', container).stdout.strip()


def expect(name: str, passed: bool, detail: object = '') -> None:
    print(f"{time.monotonic() - STARTED:6.1f}s {'passed' if passed else 'FAILED'}: {name}", flush=True)
    if not passed:
        raise SystemExit(f'{name}: {detail}')


def measure(directory: Path) -> dict:
    worker = str(directory / 'probe.sock')
    for network in (NEAR, FAR):
        run('docker', 'network', 'create', '--internal', network)
    run('docker', 'run', '-d', '--name', ROUTER, '--network', NEAR, '--sysctl', 'net.ipv4.ip_forward=1', '--cap-add', 'NET_ADMIN', NGINX, 'sleep', '600')
    run('docker', 'network', 'connect', FAR, ROUTER)
    run('docker', 'run', '-d', '--name', TARGET, '--network', FAR, '--cap-add', 'NET_ADMIN', NGINX)
    run('docker', 'run', '-d', '--name', WORKER, '--network', NEAR, '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--memory', '128m', '--cpus', '0.25',
        '--pids-limit', '128', '--tmpfs', '/tmp:size=8m', '-e', 'EDGE_PROBE_SOCKET=/run/probe/probe.sock', '-v', f'{directory}:/run/probe', IMAGE, '--origin-probe-worker')
    target = address(TARGET, FAR)
    # The worker has no privilege to set a route, so a helper in its network does what a data centre gateway would.
    run('docker', 'run', '--rm', '--network', f'container:{WORKER}', '--cap-add', 'NET_ADMIN', NGINX, 'ip', 'route', 'add', f'{target}/32', 'via', address(ROUTER, NEAR))
    run('docker', 'exec', TARGET, 'ip', 'route', 'add', address(WORKER, NEAR) + '/32', 'via', address(ROUTER, FAR))
    deadline = time.monotonic() + 30
    while run('docker', 'exec', WORKER, '/usr/local/bin/edge-agent', '--origin-probe-worker-healthcheck', check=False).returncode:
        if time.monotonic() > deadline:
            raise SystemExit('the worker starts: not within the time limit')
        time.sleep(.5)
    capabilities = json.loads(run('curl', '-s', '--unix-socket', worker, 'http://worker/capabilities').stdout)
    expect('the worker says that it measures', capabilities.get('measures') is True, capabilities)

    def task(name: str, host: str = target, port: int = 80, checks: tuple = ('ping', 'tcp', 'trace', 'mtu', 'http'), allowed: bool = True, seconds: int = 150) -> dict:
        return {'id': name, 'type': 'network_measurement', 'payload': {'measurement': {'host': '', 'address': host, 'port': port, 'scheme': 'http', 'checks': list(checks)},
                'private_allowlist': [host + '/32'] if allowed else [], 'blocked_networks': [], 'probe_expires_at': int(time.time()) + seconds}}

    code, answered = call('measure', worker, task('answered'))
    expect('a server behind a router answers every check', code == '200' and answered['ping']['received'] == 10 and answered['tcp']['state'] == 'answered'
           and answered['http']['status_code'] == 200 and answered['mtu']['bytes'] == 1500, answered)
    hops = [hop.get('address') for hop in answered['trace']['hops']]
    expect('the path names the router and then the server', answered['trace']['state'] == 'reached' and hops[-2:] == [address(ROUTER, NEAR), target], hops)
    expect('a closed port reads as refused, not as silence', call('measure', worker, task('closed', port=81, checks=('tcp',)))[1]['tcp']['state'] == 'refused')
    expect('an address outside the private list is refused', call('measure', worker, task('blocked', allowed=False))[1].get('failure_reason') == 'blocked_destination')
    expect('loopback is refused even when listed', call('measure', worker, task('loopback', host='127.0.0.1'))[1].get('failure_reason') == 'blocked_destination')
    expect('a repeated task does not run again', call('measure', worker, task('answered'))[1].get('failure_reason') == 'task_replayed')
    expect('a late task does not run', call('measure', worker, task('late', seconds=-5))[1].get('failure_reason') == 'task_expired')
    expect('no other kind of task runs', call('measure', worker, {**task('other'), 'type': 'origin_test'})[0] == '400')

    # From here on the server drops everything the worker sends.
    run('docker', 'exec', TARGET, 'ip', 'route', 'replace', 'blackhole', address(WORKER, NEAR) + '/32')
    code, silent = call('measure', worker, task('silent'))
    expect('silence reads as no answer', silent['ping']['state'] == 'no_answer' and silent['tcp']['state'] == 'no_answer' and silent['http']['state'] == 'connect_failed', silent)
    expect('the path still names the last router', address(ROUTER, NEAR) in [hop.get('address') for hop in silent['trace']['hops']] and silent['trace']['state'] == 'partial', silent['trace'])

    codes: list[str] = []
    threads = [threading.Thread(target=lambda index=index: codes.append(call('measure', worker, task(f'burst-{index}', checks=('tcp',)))[0])) for index in range(16)]
    [thread.start() for thread in threads]
    time.sleep(1)
    started = time.monotonic()
    # No address family is named: these test networks have no default route, and the worker would rightly refuse the task.
    origin = {'id': 'origin', 'type': 'origin_test', 'payload': {'addresses': [address(ROUTER, NEAR)], 'private_allowlist': [address(ROUTER, NEAR) + '/32'], 'blocked_networks': [], 'probe_expires_at': int(time.time()) + 60,
              'origin': {'host': address(ROUTER, NEAR), 'scheme': 'http', 'host_header': 'origin.example', 'sni': '', 'port': 80, 'verify_tls': False, 'connect_timeout_ms': 1000, 'response_timeout_ms': 1000, 'health_check': {'path': '/'}}}}
    code, result = call('probe', worker, origin)
    expect('an origin check is answered while measurements wait', result.get('failure_reason') == 'connect_failed' and time.monotonic() - started < 5, (code, result))
    [thread.join() for thread in threads]
    expect('a burst is refused instead of queued without end', len(codes) == 16 and '429' in codes and set(codes) <= {'200', '429'}, codes)
    memory = run('docker', 'stats', '--no-stream', '--format', '{{.MemUsage}}', WORKER).stdout.strip()
    print(f'worker memory after the burst: {memory}')
    return {'answered': answered, 'silent': silent}


def judge(directory: Path, results: dict) -> None:
    (directory / 'qualification.php').write_text(PHP)
    (directory / 'results.json').write_text(json.dumps(results))
    for name in ('framework/cache/data', 'framework/sessions', 'framework/views', 'logs'):
        (directory / 'storage' / name).mkdir(parents=True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = str(listener.getsockname()[1])
    run('docker', 'run', '-d', '--name', DATABASE, '--network', 'host', '--memory', '512m', '--tmpfs', '/var/lib/postgresql:rw,size=512m', '-e', 'POSTGRES_PASSWORD=isolated-fixture-only',
        '-e', 'POSTGRES_DB=cdnf_measurement_qualification', POSTGRES, '-c', 'listen_addresses=127.0.0.1', '-c', f'port={port}')
    deadline = time.monotonic() + 60
    while run('docker', 'exec', DATABASE, 'pg_isready', '-h', '127.0.0.1', '-p', port, '-U', 'postgres', check=False).returncode:
        if time.monotonic() > deadline:
            raise SystemExit('PostgreSQL starts: not within the time limit')
        time.sleep(.5)
    environment = {**os.environ, 'APP_ENV': 'qualification', 'APP_KEY': 'base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=', 'APP_CONFIG_CACHE': str(directory / 'config.php'), 'DB_CONNECTION': 'pgsql', 'DB_URL': '',
                   'DB_HOST': '127.0.0.1', 'DB_PORT': port, 'DB_DATABASE': 'cdnf_measurement_qualification', 'DB_USERNAME': 'postgres', 'DB_PASSWORD': 'isolated-fixture-only', 'CACHE_STORE': 'array',
                   'QUEUE_CONNECTION': 'database', 'SESSION_DRIVER': 'array', 'LOG_CHANNEL': 'stderr', 'CDNF_QUALIFICATION_ROOT': str(ROOT), 'CDNF_QUALIFICATION_STORAGE': str(directory / 'storage'), 'CDNF_RESULTS': str(directory / 'results.json')}
    report = run('php', str(directory / 'qualification.php'), env=environment).stdout
    expect('the qualification reports', report.lstrip().startswith('{'), report[-1500:])
    for name, passed in json.loads(report).items():
        expect(name, passed is True)


def main() -> None:
    run('docker', 'build', '-q', '-t', IMAGE, str(ROOT / 'edge-agent'))
    try:
        with tempfile.TemporaryDirectory(prefix='cdnf-measure-') as sockets, tempfile.TemporaryDirectory(prefix='cdnf-measure-') as storage:
            os.chown(sockets, 10101, 10101)  # the identity of the agent and its worker in production
            results = measure(Path(sockets))
            judge(Path(storage), results)
        print('network measurements e2e passed')
    finally:
        for name in (WORKER, ROUTER, TARGET, DATABASE):
            run('docker', 'rm', '-f', name, check=False)
        for network in (NEAR, FAR):
            run('docker', 'network', 'rm', network, check=False)


if __name__ == '__main__':
    sys.exit(main())
