#!/usr/bin/env python3
"""What the Investigate queries cost over 10 million stored requests, on a disposable ClickHouse.

Starts a throwaway ClickHouse (1 GB) on its own network, applies docker/clickhouse/init.sql, stores generated requests of
1,000 domains spread over 7 days, and runs the AnalyticsStore queries of one report through PHP with the shipped limits.
It reads rows, time and memory from ClickHouse's query log. It requires that the searches for one address and one request
ID read under a tenth of the table through their indexes, and that no query fails. On 2 CPUs and 1 GB this is not met
yet: some searches of all domains over 7 days reach the 3 second limit and the report says that part is unavailable. The development stack is only used for
the core image; no development data is read or written.

    python3 tests/e2e/investigate_query_cost.py [--rows 10000000]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ['docker', 'compose', '-f', 'compose.dev.yml', '-f', 'compose.test.yml']
SUFFIX = uuid.uuid4().hex[:8]
CLICKHOUSE, CORE, NETWORK = (f'cdnf-investigate-{part}-{SUFFIX}' for part in ('ch', 'core', 'net'))
PASSWORD = uuid.uuid4().hex
BATCH = 200_000

PHP = r"""
use App\Models\Domain;
use App\Support\AnalyticsStore;
use App\Support\Investigate\Subject;
use Carbon\CarbonImmutable;
if (config('database.default') !== 'sqlite' || config('database.connections.sqlite.database') !== ':memory:') {
    throw new RuntimeException('Refusing to run outside in-memory SQLite.');
}
Illuminate\Support\Facades\Artisan::call('migrate', ['--force' => true]);
Domain::query()->insert(['id' => 7, 'name' => 'd7.example', 'display_name' => 'd7.example', 'revision' => 1, 'lifecycle_state' => 'active',
    'created_at' => now()->subYear(), 'updated_at' => now()]);
$one = Domain::query()->findOrFail(7);
$store = app(AnalyticsStore::class);
$now = CarbonImmutable::now('UTC');
$subjects = ['address' => '%(address)s', 'network' => '%(network)s', 'asn' => 'AS64500', 'url' => 'https://d7.example/p1', 'request' => '%(request)s', 'domain' => 'd7.example'];
foreach (['24h' => 1, '7d' => 7] as $window => $days) {
    $range = ['from' => $now->subDays($days), 'to' => $now->addMinute(), 'raw' => true];
    foreach ($subjects as $type => $value) {
        $subject = Subject::parse($value);
        foreach ($type === 'domain' ? ['domain' => [$one]] : ['platform' => null, 'one domain' => [$one]] as $scope => $domains) {
            $domains = $type === 'domain' ? $one : $domains;
            foreach (['totals' => fn () => $store->subjectTotals($domains, $range, $subject), 'paths' => fn () => $store->subjectBreakdown($domains, $range, $subject, 'path'),
                'decisions' => fn () => $store->subjectDecisions($domains, $range, $subject), 'requests' => fn () => $store->subjectRequests($domains, $range, $subject)] as $query => $run) {
                $comment = "{$type}|{$window}|{$scope}|{$query}";
                $started = hrtime(true);
                try {
                    $run();
                    $ok = true;
                } catch (App\Exceptions\AnalyticsUnavailableException) {
                    $ok = false;
                }
                echo 'QUERY '.json_encode(['case' => $comment, 'ok' => $ok, 'ms' => intdiv(hrtime(true) - $started, 1000000)])."\n";
            }
        }
    }
}
"""


def run(*args: str, check: bool = True, timeout: int = 900, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout, cwd=ROOT, input=stdin)
    if check and result.returncode != 0:
        raise AssertionError((args[:4], result.stdout[-2000:], result.stderr[-2000:]))
    return result


def clickhouse(sql: str, stdin: str | None = None) -> str:
    query = [] if stdin is not None else ['--query', sql]
    return run('docker', 'exec', '-i', CLICKHOUSE, 'clickhouse-client', '--user', 'cdnf', '--password', PASSWORD, '--multiquery', *query, stdin=stdin).stdout.strip()


def image() -> str:
    for line in (ROOT / 'compose.dev.yml').read_text().splitlines():
        if line.strip().startswith('image: clickhouse/clickhouse-server:'):
            return line.split('image: ', 1)[1].strip()
    raise AssertionError('no ClickHouse image in compose.dev.yml')


def seed(rows: int) -> None:
    for start in range(0, rows, BATCH):
        clickhouse(
            "INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, method, path, status, security_action, client_ip, country, asn, event_type, request_id, bytes_sent) "
            "SELECT now64(3) - toIntervalSecond(cityHash64(number, 1) % 604800), d, concat('d', toString(d), '.example'), 'GET', concat('/p', toString(cityHash64(number, 2) % 500)), 200, "
            "if(cityHash64(number, 3) % 50 = 0, 'block', 'allow'), IPv4NumToString(toUInt32(754974720 + cityHash64(number, 4) % 500000)), 'SG', 64496 + cityHash64(number, 5) % 1000, 'request', "
            f"lower(hex(cityHash64(number, 6))), 512 FROM (SELECT number, 1 + cityHash64(number) % 1000 AS d FROM numbers({start}, {min(BATCH, rows - start)})) "
            'SETTINGS max_threads = 1, max_insert_threads = 1, max_block_size = 50000, max_insert_block_size = 50000')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--rows', type=int, default=10_000_000)
    rows = parser.parse_args().rows
    try:
        run('docker', 'network', 'create', NETWORK)
        run('docker', 'run', '-d', '--name', CLICKHOUSE, '--network', NETWORK, '--memory', '1g', '--cpus', '2', '--ulimit', 'nofile=262144:262144',
            '-e', 'CLICKHOUSE_USER=cdnf', '-e', f'CLICKHOUSE_PASSWORD={PASSWORD}', '-e', 'CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1', image())
        for _ in range(60):
            if run('docker', 'exec', CLICKHOUSE, 'clickhouse-client', '--user', 'cdnf', '--password', PASSWORD, '--query', 'SELECT 1', check=False).returncode == 0:
                break
            time.sleep(1)
        clickhouse('', stdin=(ROOT / 'docker/clickhouse/init.sql').read_text())
        # The report reads the stored events only, so the rollup views are dropped to seed within the memory limit.
        for view in clickhouse("SELECT name FROM system.tables WHERE database = 'cdnf' AND engine = 'MaterializedView'").split():
            clickhouse(f'DROP VIEW cdnf.{view}')
        seed(rows)
        stored = int(clickhouse('SELECT count() FROM cdnf.edge_events'))
        address, request = clickhouse('SELECT client_ip, request_id FROM cdnf.edge_events WHERE domain_id = 7 LIMIT 1 FORMAT TabSeparated').split('\t')
        network = address.rsplit('.', 1)[0] + '.0/24'
        run(*COMPOSE, 'run', '-d', '--no-deps', '--name', CORE, '-e', f'CLICKHOUSE_URL=http://{CLICKHOUSE}:8123', '-e', 'CLICKHOUSE_USER=cdnf',
            '-e', f'CLICKHOUSE_PASSWORD={PASSWORD}', '-e', 'CLICKHOUSE_CLUSTER=', '--entrypoint', 'sleep', 'core', '600')
        run('docker', 'update', '--memory', '768m', '--memory-swap', '768m', '--cpus', '2', CORE)
        run('docker', 'network', 'connect', NETWORK, CORE)
        clickhouse('SYSTEM FLUSH LOGS; TRUNCATE TABLE system.query_log')
        result = run('docker', 'exec', CORE, 'php', 'artisan', 'tinker', '--execute', PHP % {'address': address, 'network': network, 'request': request}, check=False)
        cases = [json.loads(line.removeprefix('QUERY ')) for line in result.stdout.splitlines() if line.startswith('QUERY ')]
        assert cases, (result.stdout[-3000:], result.stderr[-3000:])
        clickhouse('SYSTEM FLUSH LOGS')
        log = [json.loads(row) for row in clickhouse(
            "SELECT read_rows, query_duration_ms, memory_usage, exception_code FROM system.query_log WHERE type != 'QueryStart' "
            "AND query LIKE '%edge_events%' AND query_kind = 'Select' AND query NOT LIKE '%system.query_log%' ORDER BY event_time_microseconds FORMAT JSONEachRow").splitlines()]
        assert len(log) == len(cases), (len(log), len(cases))
        print(f'stored rows: {stored}\nsearch|range|scope|query|answered|read rows|ms|memory MiB')
        failed = []
        for case, entry in zip(cases, log):
            print(f"{case['case']}|{'yes' if case['ok'] else 'NO'}|{entry['read_rows']}|{entry['query_duration_ms']}|{int(entry['memory_usage']) / 1048576:.0f}")
            indexed = case['case'].split('|')[0] in ('address', 'request')
            if not case['ok'] or (indexed and int(entry['read_rows']) > stored / 10):
                failed.append(case['case'])
        assert not failed, f'unanswered, or an indexed search that read more than a tenth of the table: {failed}'
        print('e2e investigate query cost passed')
    finally:
        run('docker', 'rm', '-f', CORE, CLICKHOUSE, check=False)
        run('docker', 'network', 'rm', NETWORK, check=False)


if __name__ == '__main__':
    main()
