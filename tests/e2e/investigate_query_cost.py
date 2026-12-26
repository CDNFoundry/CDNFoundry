#!/usr/bin/env python3
"""What the Investigate report costs over 10 million stored requests, on a disposable ClickHouse.

Starts a throwaway ClickHouse (1 GB, 2 CPUs) on its own network, applies docker/clickhouse/init.sql, stores generated requests
of 1,000 domains spread over 7 days, and builds real reports through App\\Support\\Investigate\\Investigation with the shipped
limits, as an administrator and as a domain user. The report decides which cases exist: a domain user's address is widened to
the masked network, and a URL or domain is read in one domain.
Each query's rows, time and memory come from ClickHouse's query log. It requires that every part of every report answers, and
that the searches for one address or one request ID read under a tenth of the table per query. The development stack is only
used for the core image; no development data is read or written.

The summary the page opens with is measured the same way for both viewers: it must answer every part, name what the stored
events hold, and answer again from the kept result without a query. With --one-day every request falls in the last 24 hours and
only the summary is measured, which is its worst case. A few domains and networks then send most requests, as in real traffic, and
the day is filled with more memory than it is measured with, because merging one partition that fast needs more than 1 GB.

    python3 tests/e2e/investigate_query_cost.py [--rows 10000000] [--repeats 5] [--index-granularity N] [--one-day]

Each report is built --repeats times. The table gives the median and the worst time and the load average of the machine, which
is not reserved for the run. The background merges of the inserts finish before the first report. A report for an IPv4 /24, an IPv6 /48 or an AS number must finish under 4 seconds every time.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
from pathlib import Path
import statistics
import subprocess
import tempfile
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
use App\Support\Investigate\RefusalSummary;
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
foreach (['admin' => $admin, 'domain user' => $user] as $role => $viewer) {
    foreach (['read', 'kept'] as $turn) {
        $started = microtime(true);
        $summary = app(RefusalSummary::class)->for($viewer);
        $ended = microtime(true);
        echo 'SUMMARY '.json_encode(['viewer' => $role, 'turn' => $turn, 'ms' => (int) (($ended - $started) * 1000), 'started' => $started, 'ended' => $ended, 'summary' => $summary])."\n";
        usleep(50000);
    }
}
$subjects = %(one_day)s ? [] : ['address' => '%(address)s', 'network' => '%(network)s', 'IPv6 network' => '%(network6)s', 'asn' => 'AS64500', 'request' => '%(request)s', 'url' => 'https://d7.example/p1', 'domain' => 'd7.example'];
for ($turn = 0; $turn < %(repeats)d; $turn++) foreach (['24h', '7d'] as $asked) {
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
                'states' => $states, 'found' => $report['traffic']['totals']['requests'] ?? null, 'load' => sys_getloadavg()[0],
                'ms' => (int) (($ended - $started) * 1000), 'started' => $started, 'ended' => $ended])."\n";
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


def start_core(name: str, network: str, server: str) -> None:
    """The application on the run's own network only, so it needs no free address on a development network."""
    with tempfile.NamedTemporaryFile('w', suffix='.yml') as override:
        override.write(f"services: {{core: {{networks: !override [run]}}}}\nnetworks: {{run: {{external: true, name: {network}}}}}\n")
        override.flush()
        run(*COMPOSE, '-f', override.name, 'run', '-d', '--no-deps', '--name', name, '-e', f'CLICKHOUSE_URL=http://{server}:8123', '-e', 'CLICKHOUSE_USER=cdnf',
            '-e', f'CLICKHOUSE_PASSWORD={PASSWORD}', '-e', 'CLICKHOUSE_CLUSTER=', '--entrypoint', 'sleep', 'core', '5400')
    run('docker', 'update', '--memory', '768m', '--memory-swap', '768m', '--cpus', '2', name)


def image() -> str:
    for line in (ROOT / 'compose.dev.yml').read_text().splitlines():
        if line.strip().startswith('image: clickhouse/clickhouse-server:'):
            return line.split('image: ', 1)[1].strip()
    raise AssertionError('no ClickHouse image in compose.dev.yml')


def seed(rows: int, seconds: int, skewed: bool = False) -> None:
    """Requests spread evenly, or as real traffic is: a few domains and networks send most, and an address keeps its AS number."""
    def pick(count: int, salt: int) -> str:
        return f'toUInt64(floor({count} * pow(cityHash64(number, {salt}) / 18446744073709551616., 3)))' if skewed else f'cityHash64(number, {salt}) % {count}'

    domain = pick(1000, 8) if skewed else 'cityHash64(number) % 1000'
    asn = f'intDiv({pick(500_000, 4)}, 500)' if skewed else pick(1000, 5)
    # One address in five is IPv6: 256 of them in each /48, as the IPv4 ones fill each /24.
    client = pick(500_000, 4)
    address = (f"if({client} % 5 = 0, IPv6NumToString(IPv6StringToNum(concat('2001:db8:', lower(hex(intDiv({client}, 1280))), '::', lower(hex(intDiv({client}, 5) % 256 + 1))))), "
               f"IPv4NumToString(toUInt32(754974720 + {client})))")
    for start in range(0, rows, BATCH):
        clickhouse(
            "INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, method, path, status, security_action, security_reason, security_rule, client_ip, country, asn, event_type, request_id, bytes_sent) "
            f"SELECT now64(3) - toIntervalSecond(cityHash64(number, 1) % {seconds}), d, concat('d', toString(d), '.example'), 'GET', concat('/p', toString(cityHash64(number, 2) % 500)), 200, "
            "if(cityHash64(number, 3) % 50 = 0, 'block', 'allow') AS action, "
            "multiIf(action = 'allow', '', cityHash64(number, 7) % 4 = 0, 'challenge_required', cityHash64(number, 7) % 4 = 1, 'client_rate_exceeded', 'waf_block') AS reason, "
            f"if(reason = 'waf_block', 'waf', ''), {address}, 'SG', 64496 + {asn}, 'request', "
            f"lower(hex(cityHash64(number, 6))), 512 FROM (SELECT number, 1 + {domain} AS d FROM numbers({start}, {min(BATCH, rows - start)})) "
            'SETTINGS max_threads = 1, max_insert_threads = 1, max_block_size = 50000, max_insert_block_size = 50000')


def wait_for_clickhouse() -> None:
    for _ in range(60):
        if run('docker', 'exec', CLICKHOUSE, 'clickhouse-client', '--user', 'cdnf', '--password', PASSWORD, '--query', 'SELECT 1', check=False).returncode == 0:
            return
        time.sleep(1)
    raise AssertionError('ClickHouse did not start')


def settle() -> None:
    """Wait for the background merges of the inserts to finish, as they do between the inserts of a day."""
    deadline = time.monotonic() + 600
    idle = 0
    # One idle moment is not the end: the next merge is chosen a few seconds after the last one.
    while idle < 4 and time.monotonic() < deadline:
        idle = idle + 1 if int(clickhouse('SELECT count() FROM system.merges')) == 0 else 0
        time.sleep(3)


def settle_and_limit() -> None:
    """Let the merges of the filled day finish, then measure within 1 GB."""
    settle()
    run('docker', 'update', '--memory', '1g', '--memory-swap', '1g', CLICKHOUSE)
    run('docker', 'restart', CLICKHOUSE)
    wait_for_clickhouse()
    print('stored parts and rows:', clickhouse("SELECT table, count(), sum(rows) FROM system.parts WHERE active AND database = 'cdnf' AND table IN ('edge_events', 'edge_usage_hourly', 'refused_hourly') GROUP BY table ORDER BY table").replace(chr(9), ' ').replace(chr(10), '; '))


def check_summaries(summaries: list[dict]) -> None:
    assert [(entry['viewer'], entry['turn']) for entry in summaries] == [('admin', 'read'), ('admin', 'kept'), ('domain user', 'read'), ('domain user', 'kept')], summaries
    print('summary for|answer|ms|queries|most rows one query read|most memory MiB')
    for entry in summaries:
        cost = json.loads(clickhouse(
            "SELECT count() AS queries, max(read_rows) AS rows, max(memory_usage) AS memory FROM system.query_log WHERE type != 'QueryStart' AND query_kind = 'Select' "
            "AND hasAny(tables, ['cdnf.edge_events', 'cdnf.refused_hourly']) AND toUnixTimestamp64Micro(query_start_time_microseconds) BETWEEN "
            f"{int(entry['started'] * 1e6)} AND {int(entry['ended'] * 1e6)} FORMAT JSONEachRow"))
        for line in clickhouse(
                "SELECT query_duration_ms, read_rows, length(ProfileEvents) > 0 ? ProfileEvents['SelectedParts'] : 0, ProfileEvents['OSCPUVirtualTimeMicroseconds'] / 1000, substring(query, 1, 90) FROM system.query_log "
                "WHERE type != 'QueryStart' AND query_kind = 'Select' AND hasAny(tables, ['cdnf.edge_events', 'cdnf.refused_hourly']) AND toUnixTimestamp64Micro(query_start_time_microseconds) BETWEEN "
                f"{int(entry['started'] * 1e6)} AND {int(entry['ended'] * 1e6)} ORDER BY query_start_time_microseconds").splitlines():
            print('  ms, rows, parts, cpu ms, query:', line.replace(chr(9), ', '))
        print(f"{entry['viewer']}|{entry['turn']}|{entry['ms']}|{cost['queries']}|{cost['rows']}|{int(cost['memory']) / 1048576:.0f}")
        summary = entry['summary']
        parts = ('totals', 'networks', 'hostnames', 'as_numbers', 'rules')
        assert all(summary[part]['state'] == 'ok' for part in parts), summary
        assert int(cost['queries']) == (2 if entry['turn'] == 'read' else 0), cost
        # One domain of a thousand has only a few refused requests in a small run.
        assert 1 <= len(summary['networks']['items']) <= 5 and all(row['value'].endswith(('.0/24', '/48')) for row in summary['networks']['items']), summary['networks']
        rules = {row['label']: row for row in summary['rules']['items']}
        assert rules and set(rules) <= {'Managed WAF', 'Rate limit', 'Challenge'} and (entry['viewer'] != 'admin' or len(rules) == 3), rules
        # The tables and the totals cover the same hours.
        assert sum(row['blocked'] for row in rules.values()) == summary['totals']['blocked']['now'], (rules, summary['totals'])
        assert rules.get('Challenge', {'challenged': 0})['challenged'] == summary['totals']['challenged']['now'], (rules, summary['totals'])
        hostnames = [row['value'] for row in summary['hostnames']['items']]
        assert hostnames == ['d7.example'] if entry['viewer'] == 'domain user' else len(hostnames) == 5, hostnames


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--rows', type=int, default=10_000_000)
    parser.add_argument('--index-granularity', type=int, help='rebuild the two search indexes with this granularity, to compare')
    parser.add_argument('--repeats', type=int, default=5, help='how often each report is built')
    parser.add_argument('--one-day', action='store_true', help='store every request in the last 24 hours and measure the summary only')
    options = parser.parse_args()
    try:
        run('docker', 'network', 'create', NETWORK)
        run('docker', 'run', '-d', '--name', CLICKHOUSE, '--network', NETWORK, '--memory', '3g' if options.one_day else '1g', '--cpus', '2', '--ulimit', 'nofile=262144:262144',
            '-e', 'CLICKHOUSE_USER=cdnf', '-e', f'CLICKHOUSE_PASSWORD={PASSWORD}', '-e', 'CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1', image())
        start_core(CORE, NETWORK, CLICKHOUSE)
        wait_for_clickhouse()
        clickhouse('', stdin=(ROOT / 'docker/clickhouse/init.sql').read_text())
        if options.index_granularity:
            for index, column in (('client_address', 'client_ip'), ('request_identity', 'request_id')):
                clickhouse(f'ALTER TABLE cdnf.edge_events DROP INDEX {index}')
                clickhouse(f'ALTER TABLE cdnf.edge_events ADD INDEX {index} {column} TYPE bloom_filter(0.01) GRANULARITY {options.index_granularity}')
        # The report reads the stored events only, so the rollup views are dropped to seed within the memory limit.
        for view in clickhouse("SELECT name FROM system.tables WHERE database = 'cdnf' AND engine = 'MaterializedView'").split():
            clickhouse(f'DROP VIEW cdnf.{view}')
        seed(options.rows, 86_400 if options.one_day else 604_800, options.one_day)
        # The rollups the summary reads: requests let through as the dropped view would have stored them, and refused requests as
        # the migration rolls up what an existing installation holds, within the same memory limit.
        clickhouse("INSERT INTO cdnf.edge_usage_hourly SELECT toStartOfHour(occurred_at), domain_id, count(), 0, sum(bytes_sent), 0 "
                   "FROM cdnf.edge_events WHERE security_action = 'allow' GROUP BY 1, 2 SETTINGS max_threads = 1")
        began = time.monotonic()
        clickhouse('', stdin=(ROOT / 'docker/clickhouse/migrations/2026_12_25_refused_hourly.sql').read_text())
        print(f'migration of stored refused requests: {time.monotonic() - began:.1f} s')
        # Both tables keep 7 days, but the rollup counts them from the start of the hour, so the oldest hours are left out here.
        recent = 'toStartOfHour(now()) - INTERVAL 6 DAY'
        rolled = clickhouse(f'SELECT sum(requests), (SELECT sum(requests) FROM cdnf.refused_hourly) FROM cdnf.refused_hourly WHERE interval_start >= {recent}')
        raw = clickhouse("SELECT countIf(occurred_at >= " + recent + "), count() FROM cdnf.edge_events WHERE security_action = 'block'")
        print('refused requests, last 6 days and all: rolled up', rolled.split(), 'raw', raw.split())
        assert rolled.split()[0] == raw.split()[0], (rolled, raw)
        if options.one_day:
            settle_and_limit()
        else:
            settle()
        stored = int(clickhouse('SELECT count() FROM cdnf.edge_events'))
        print('index|granularity|size bytes|table bytes on disk')
        print(clickhouse("SELECT name, granularity, data_compressed_bytes, (SELECT sum(bytes_on_disk) FROM system.parts WHERE database = 'cdnf' AND table = 'edge_events' AND active) "
                         "FROM system.data_skipping_indices WHERE table = 'edge_events' AND name IN ('client_address', 'request_identity') FORMAT TabSeparated").replace('\t', '|'))
        address, request = clickhouse('SELECT client_ip, request_id FROM cdnf.edge_events WHERE domain_id = 7 ORDER BY request_id LIMIT 1 FORMAT TabSeparated').split('\t')
        while ':' in address:
            address, request = clickhouse(f"SELECT client_ip, request_id FROM cdnf.edge_events WHERE domain_id = 7 AND request_id > '{request}' ORDER BY request_id LIMIT 1 FORMAT TabSeparated").split('\t')
        network = address.rsplit('.', 1)[0] + '.0/24'
        address6 = clickhouse("SELECT client_ip FROM cdnf.edge_events WHERE domain_id = 7 AND position(client_ip, ':') > 0 ORDER BY request_id LIMIT 1")
        network6 = str(ipaddress.ip_network(f'{address6}/48', strict=False))
        clickhouse('SYSTEM FLUSH LOGS')
        result = run('docker', 'exec', CORE, 'php', 'artisan', 'tinker', '--execute', PHP % {'address': address, 'network': network, 'request': request, 'network6': network6, 'repeats': options.repeats,
                                                                              'one_day': 'true' if options.one_day else 'false'}, check=False)
        cases = [json.loads(line.removeprefix('CASE ')) for line in result.stdout.splitlines() if line.startswith('CASE ')]
        assert len(cases) == (0 if options.one_day else 24 * options.repeats), (len(cases), result.stdout[-3000:], result.stderr[-3000:])
        clickhouse('SYSTEM FLUSH LOGS')
        summaries = [json.loads(line.removeprefix('SUMMARY ')) for line in result.stdout.splitlines() if line.startswith('SUMMARY ')]
        check_summaries(summaries)
        print(f'stored rows: {stored}\nsearch|asked|viewer|read window|requests found|median ms|worst ms|load average|unavailable parts|queries|most rows one query read|most memory MiB')
        failed = []
        grouped: dict[str, list[dict]] = {}
        for case in cases:
            grouped.setdefault(case['case'], []).append(case)
        for name, runs in grouped.items():
            costs = [json.loads(clickhouse(
                "SELECT count() AS queries, max(read_rows) AS rows, max(memory_usage) AS memory FROM system.query_log WHERE type != 'QueryStart' AND query_kind = 'Select' "
                "AND has(tables, 'cdnf.edge_events') AND toUnixTimestamp64Micro(query_start_time_microseconds) BETWEEN "
                f"{int(case['started'] * 1e6)} AND {int(case['ended'] * 1e6)} FORMAT JSONEachRow")) for case in runs]
            times = [case['ms'] for case in runs]
            loads = [case['load'] for case in runs]
            missing = sorted({part for case in runs for part, state in case['states'].items() if state == 'unavailable'})
            queries, rows_read = min(int(cost['queries']) for cost in costs), max(int(cost['rows']) for cost in costs)
            print(f"{name}|{runs[0]['window']}|{runs[0]['found']}|{statistics.median(times):.0f}|{max(times)}|{min(loads):.1f} to {max(loads):.1f}|{','.join(missing) or 'none'}|"
                  f"{queries}|{rows_read}|{max(int(cost['memory']) for cost in costs) / 1048576:.0f}")
            kind = runs[0]['type']
            if missing:
                failed.append(f"{name}: {','.join(missing)} unavailable")
            if kind in ('network', 'asn') and max(times) >= 4000:
                failed.append(f'{name}: {max(times)} ms')
            # A wide search of all domains always has requests to add up, so an empty one would measure nothing.
            empty = not missing and kind in ('network', 'asn') and name.endswith('|admin') and not runs[0]['found']
            if empty or queries == 0 or (kind in ('address', 'request') and rows_read > stored / 10):
                failed.append(f"{name}: {runs[0]['found']} requests found, {queries} queries, {rows_read} rows read by one")
        assert not failed, 'not met:\n' + '\n'.join(failed)
        print('e2e investigate query cost passed')
    finally:
        run('docker', 'rm', '-fv', CORE, CLICKHOUSE, check=False)
        run('docker', 'network', 'rm', NETWORK, check=False)


if __name__ == '__main__':
    main()
