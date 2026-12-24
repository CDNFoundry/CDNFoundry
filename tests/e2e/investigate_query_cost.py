#!/usr/bin/env python3
"""What the Investigate report costs over 10 million stored requests, on a disposable ClickHouse.

Starts a throwaway ClickHouse (1 GB, 2 CPUs) on its own network, applies docker/clickhouse/init.sql, stores generated requests
of 1,000 domains spread over 7 days, and builds real reports through App\\Support\\Investigate\\Investigation with the shipped
limits, as an administrator and as a domain user. The report decides which cases exist: a domain user's address is widened to
the masked network, a URL or domain is read in one domain, and a network or AS number over all domains is cut to 24 hours.
Each query's rows, time and memory come from ClickHouse's query log. It requires that every part of every report answers, and
that the searches for one address or one request ID read under a tenth of the table per query. The development stack is only
used for the core image; no development data is read or written.

    python3 tests/e2e/investigate_query_cost.py [--rows 10000000] [--index-granularity N]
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
use App\Models\User;
use App\Support\Investigate\Investigation;
use App\Support\Investigate\Subject;
use App\Support\PlatformSettings;
if (config('database.default') !== 'sqlite' || config('database.connections.sqlite.database') !== ':memory:') {
    throw new RuntimeException('Refusing to run outside in-memory SQLite.');
}
Illuminate\Support\Facades\Artisan::call('migrate', ['--force' => true]);
app(PlatformSettings::class)->row('investigate')->update(['values' => ['enabled' => true, 'searches_per_minute' => 100000]]);
Domain::query()->insert(['id' => 7, 'name' => 'd7.example', 'display_name' => 'd7.example', 'revision' => 1, 'lifecycle_state' => 'active',
    'created_at' => now()->subYear(), 'updated_at' => now()]);
$account = fn (string $type): User => User::query()->forceCreate(['name' => $type, 'email' => $type.'@example.test', 'password' => bcrypt(Illuminate\Support\Str::random(32)), 'type' => $type]);
$admin = $account('admin');
$user = $account('user');
Illuminate\Support\Facades\DB::table('domain_user')->insert(['domain_id' => 7, 'user_id' => $user->id, 'created_at' => now()]);
$subjects = ['address' => '%(address)s', 'network' => '%(network)s', 'asn' => 'AS64500', 'request' => '%(request)s', 'url' => 'https://d7.example/p1', 'domain' => 'd7.example'];
foreach (['24h', '7d'] as $asked) {
    foreach (['admin' => $admin, 'domain user' => $user] as $role => $viewer) {
        foreach ($subjects as $type => $value) {
            // A URL or domain reads one domain for anyone, so it is measured once.
            if ($role === 'admin' && ($type === 'url' || $type === 'domain')) {
                continue;
            }
            $started = microtime(true);
            $report = app(Investigation::class)->report($viewer, Subject::parse($value), $asked);
            $ended = microtime(true);
            $states = [];
            foreach (['traffic', 'decisions', 'requests', 'dns'] as $part) {
                $states[$part] = $report[$part]['state'];
            }
            echo 'CASE '.json_encode(['case' => "{$type}|{$asked}|{$role}", 'type' => $report['subject']['type'], 'window' => $report['window'],
                'states' => $states, 'ms' => (int) (($ended - $started) * 1000), 'started' => $started, 'ended' => $ended])."\n";
            // A query the report gave up on may still be running; it must not slow the next case.
            usleep(in_array('unavailable', $states, true) ? 3500000 : 50000);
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
    parser.add_argument('--index-granularity', type=int, help='rebuild the two search indexes with this granularity, to compare')
    options = parser.parse_args()
    try:
        run('docker', 'network', 'create', NETWORK)
        run('docker', 'run', '-d', '--name', CLICKHOUSE, '--network', NETWORK, '--memory', '1g', '--cpus', '2', '--ulimit', 'nofile=262144:262144',
            '-e', 'CLICKHOUSE_USER=cdnf', '-e', f'CLICKHOUSE_PASSWORD={PASSWORD}', '-e', 'CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1', image())
        for _ in range(60):
            if run('docker', 'exec', CLICKHOUSE, 'clickhouse-client', '--user', 'cdnf', '--password', PASSWORD, '--query', 'SELECT 1', check=False).returncode == 0:
                break
            time.sleep(1)
        clickhouse('', stdin=(ROOT / 'docker/clickhouse/init.sql').read_text())
        if options.index_granularity:
            for index, column in (('client_address', 'client_ip'), ('request_identity', 'request_id')):
                clickhouse(f'ALTER TABLE cdnf.edge_events DROP INDEX {index}')
                clickhouse(f'ALTER TABLE cdnf.edge_events ADD INDEX {index} {column} TYPE bloom_filter(0.01) GRANULARITY {options.index_granularity}')
        # The report reads the stored events only, so the rollup views are dropped to seed within the memory limit.
        for view in clickhouse("SELECT name FROM system.tables WHERE database = 'cdnf' AND engine = 'MaterializedView'").split():
            clickhouse(f'DROP VIEW cdnf.{view}')
        seed(options.rows)
        stored = int(clickhouse('SELECT count() FROM cdnf.edge_events'))
        print('index|granularity|size bytes|table bytes on disk')
        print(clickhouse("SELECT name, granularity, data_compressed_bytes, (SELECT sum(bytes_on_disk) FROM system.parts WHERE database = 'cdnf' AND table = 'edge_events' AND active) "
                         "FROM system.data_skipping_indices WHERE table = 'edge_events' AND name IN ('client_address', 'request_identity') FORMAT TabSeparated").replace('\t', '|'))
        address, request = clickhouse('SELECT client_ip, request_id FROM cdnf.edge_events WHERE domain_id = 7 ORDER BY request_id LIMIT 1 FORMAT TabSeparated').split('\t')
        network = address.rsplit('.', 1)[0] + '.0/24'
        run(*COMPOSE, 'run', '-d', '--no-deps', '--name', CORE, '-e', f'CLICKHOUSE_URL=http://{CLICKHOUSE}:8123', '-e', 'CLICKHOUSE_USER=cdnf',
            '-e', f'CLICKHOUSE_PASSWORD={PASSWORD}', '-e', 'CLICKHOUSE_CLUSTER=', '--entrypoint', 'sleep', 'core', '600')
        run('docker', 'update', '--memory', '768m', '--memory-swap', '768m', '--cpus', '2', CORE)
        run('docker', 'network', 'connect', NETWORK, CORE)
        clickhouse('SYSTEM FLUSH LOGS')
        result = run('docker', 'exec', CORE, 'php', 'artisan', 'tinker', '--execute', PHP % {'address': address, 'network': network, 'request': request}, check=False)
        cases = [json.loads(line.removeprefix('CASE ')) for line in result.stdout.splitlines() if line.startswith('CASE ')]
        assert len(cases) == 20, (len(cases), result.stdout[-3000:], result.stderr[-3000:])
        clickhouse('SYSTEM FLUSH LOGS')
        print(f'stored rows: {stored}\nsearch|asked|viewer|read window|report ms|unavailable parts|queries|most rows one query read|most memory MiB')
        failed = []
        for case in cases:
            entry = json.loads(clickhouse(
                "SELECT count() AS queries, max(read_rows) AS rows, max(memory_usage) AS memory FROM system.query_log WHERE type != 'QueryStart' AND query_kind = 'Select' "
                "AND has(tables, 'cdnf.edge_events') AND toUnixTimestamp64Micro(query_start_time_microseconds) BETWEEN "
                f"{int(case['started'] * 1e6)} AND {int(case['ended'] * 1e6)} FORMAT JSONEachRow"))
            missing = [part for part, state in case['states'].items() if state == 'unavailable']
            print(f"{case['case']}|{case['window']}|{case['ms']}|{','.join(missing) or 'none'}|{entry['queries']}|{entry['rows']}|{int(entry['memory']) / 1048576:.0f}")
            indexed = case['type'] in ('address', 'request')
            if missing:
                failed.append(f"{case['case']}: {','.join(missing)} unavailable")
            if int(entry['queries']) == 0 or (indexed and int(entry['rows']) > stored / 10):
                failed.append(f"{case['case']}: {entry['queries']} queries, {entry['rows']} rows read by one")
        assert not failed, 'not met:\n' + '\n'.join(failed)
        print('e2e investigate query cost passed')
    finally:
        run('docker', 'rm', '-f', CORE, CLICKHOUSE, check=False)
        run('docker', 'network', 'rm', NETWORK, check=False)


if __name__ == '__main__':
    main()
