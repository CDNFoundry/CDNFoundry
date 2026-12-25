#!/usr/bin/env python3
"""The Investigate totals and breakdowns from one read equal those of one query for each table, on a disposable ClickHouse.

Stores 200,000 generated requests with errors, refusals, sizes, several countries, IPv4 and IPv6 addresses and a domain whose
rows are sampled. For every kind of subject, each window, an administrator and a domain user, it compares
AnalyticsStore::subjectTraffic with a reference that reads the totals and each breakdown with a query of its own over the
same stored events. A domain user's figures must also hold only their domains. No development data is read or written.

    python3 tests/e2e/investigate_parity.py
"""
from __future__ import annotations

from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import investigate_query_cost as cost  # noqa: E402

ROWS = 200_000
SUFFIX = uuid.uuid4().hex[:8]
CLICKHOUSE, CORE, NETWORK = (f'cdnf-investigate-parity-{part}-{SUFFIX}' for part in ('ch', 'core', 'net'))

SEED = f"""
INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, method, path, status, security_action, security_reason, client_ip, country, asn, event_type, request_id, bytes_sent, sample_weight)
SELECT now64(3) - toIntervalSecond(cityHash64(number, 1) % 604000), 1 + cityHash64(number, 2) % 8 AS d,
    concat(if(cityHash64(number, 3) % 4 = 0, 'www.', ''), 'd', toString(d), '.example'), 'GET', concat('/p', toString(cityHash64(number, 4) % 40)),
    [200, 200, 200, 404, 500, 502][1 + cityHash64(number, 5) % 6], if(cityHash64(number, 6) % 9 = 0, 'block', 'allow') AS action, if(action = 'block', 'waf_block', ''),
    multiIf(cityHash64(number, 7) % 3 = 0, concat('2001:db8:', toString(cityHash64(number, 8) % 3), '::', toString(1 + cityHash64(number, 9) % 300)),
        concat('198.51.', toString(100 + cityHash64(number, 8) % 3), '.', toString(1 + cityHash64(number, 9) % 250))),
    ['SG', 'DE', 'US', 'JP', ''][1 + cityHash64(number, 10) % 5], 64496 + cityHash64(number, 11) % 6,
    if(cityHash64(number, 12) % 50 = 0, 'tls', 'request'), lower(hex(cityHash64(number % 1000))), cityHash64(number, 13) % 100000,
    if(d = 2 AND action = 'allow', 10, 1)
FROM numbers({ROWS})
"""

PHP = r"""
use App\Models\Domain;
use App\Models\User;
use App\Support\AnalyticsStore;
use App\Support\Investigate\Subject;
use App\Support\Investigate\Viewer;
use App\Support\RawRequestRows;
use Carbon\CarbonImmutable;
if (config('database.default') !== 'sqlite' || config('database.connections.sqlite.database') !== ':memory:') {
    throw new RuntimeException('Refusing to run outside in-memory SQLite.');
}
Illuminate\Support\Facades\Artisan::call('migrate', ['--force' => true]);
foreach (range(1, 8) as $id) {
    Domain::query()->insert(['id' => $id, 'name' => "d{$id}.example", 'display_name' => "d{$id}.example", 'revision' => 1, 'lifecycle_state' => 'active',
        'raw_log_sample_percent' => $id === 2 ? 10 : null, 'created_at' => now()->subYear(), 'updated_at' => now()]);
}
$account = fn (string $type): User => User::query()->forceCreate(['name' => $type, 'email' => $type.'@example.test', 'password' => bcrypt(Illuminate\Support\Str::random(32)), 'type' => $type]);
$admin = $account('admin');
$user = $account('user');
foreach ([2, 3, 4] as $id) {
    Illuminate\Support\Facades\DB::table('domain_user')->insert(['domain_id' => $id, 'user_id' => $user->id, 'created_at' => now()]);
}
$store = app(AnalyticsStore::class);
$private = fn (string $method, mixed ...$arguments): mixed => (new ReflectionMethod($store, $method))->invoke($store, ...$arguments);

// One query for the totals and one for each breakdown, over the same events.
$reference = function ($scope, array $range, Subject $subject, array $columns) use ($private): array {
    [$source, $parameters, $weighted] = $private('subjectSource', $scope, $range, $subject);
    $row = $private('query', 'SELECT '.RawRequestRows::count($weighted).' AS requests, '.RawRequestRows::count($weighted, "security_action = 'block'").' AS blocked, '
        .RawRequestRows::count($weighted, 'status >= 500').' AS errors, '.RawRequestRows::sum($weighted, 'bytes_sent').' AS sent_bytes, uniq(client_ip) AS addresses, '
        ."toString(min(occurred_at)) AS first_seen, toString(max(occurred_at)) AS last_seen FROM {$source}", $parameters)[0] ?? [];
    $requests = (int) ($row['requests'] ?? 0);
    $totals = ['requests' => $requests, 'blocked' => (int) ($row['blocked'] ?? 0), 'errors' => (int) ($row['errors'] ?? 0), 'bytes_sent' => (int) ($row['sent_bytes'] ?? 0),
        'addresses' => (int) ($row['addresses'] ?? 0), 'first_seen' => $requests > 0 ? (string) $row['first_seen'] : null, 'last_seen' => $requests > 0 ? (string) $row['last_seen'] : null];
    $breakdowns = [];
    foreach ($columns as $column) {
        $rows = $private('query', "SELECT toString({$column}) AS value, ".RawRequestRows::count($weighted).' AS requests, '.RawRequestRows::count($weighted, "security_action = 'block'").' AS blocked '
            ."FROM {$source} GROUP BY value ORDER BY requests DESC, value LIMIT {limit:UInt16}", [...$parameters, 'limit' => $column === 'client_ip' ? 200 : 10]);
        $merged = [];
        foreach ($rows as $found) {
            $value = $column === 'client_ip' ? $private('maskAddress', (string) $found['value']) : (string) $found['value'];
            $merged[$value] ??= ['value' => $value, 'requests' => 0, 'blocked' => 0];
            $merged[$value]['requests'] += (int) $found['requests'];
            $merged[$value]['blocked'] += (int) $found['blocked'];
        }
        usort($merged, fn (array $a, array $b): int => $b['requests'] <=> $a['requests']);
        $breakdowns[$column] = array_slice($merged, 0, 10);
    }

    return ['totals' => $totals, 'breakdowns' => $breakdowns];
};

$subjects = ['198.51.100.7', '198.51.100.0/24', '198.51.100.0/22', '198.51.100.128/25', '2001:db8:1::7', '2001:db8:1::/48', '2001:db8::/32', 'AS64500',
    '%(request)s', 'https://d2.example/p1', 'https://www.d3.example/p2', 'd2.example', 'www.d4.example', 'd1.example', '203.0.113.9'];
$to = CarbonImmutable::now('UTC')->addSecond();
$counts = ['compared' => 0, 'with requests' => 0, 'sampled' => 0, 'with errors' => 0];
foreach (['admin' => $admin, 'domain user' => $user] as $role => $account) {
    $viewer = new Viewer($account);
    foreach ($subjects as $text) {
        $asked = Subject::parse($text);
        $subject = $viewer->platform ? $asked : $asked->masked();
        $domain = $subject->host === null ? null : $viewer->domainFor($subject->host);
        if ($subject->host !== null && $domain === null) {
            continue;
        }
        $scope = $domain ?? $viewer->scope();
        foreach ([3600, 86400, 7 * 86400] as $seconds) {
            $range = ['from' => $to->subSeconds($seconds + 1), 'to' => $to];
            $columns = AnalyticsStore::SUBJECT_BREAKDOWNS;
            $expected = $reference($scope, $range, $subject, $columns);
            $actual = $store->subjectTraffic($scope, $range, $subject, $columns);
            if ($actual !== $expected) {
                echo 'DIFFERENT '.json_encode(['viewer' => $role, 'subject' => $text, 'seconds' => $seconds, 'expected' => $expected, 'actual' => $actual])."\n";
                exit(1);
            }
            if ($role === 'domain user') {
                foreach ($actual['breakdowns']['domain_id'] as $row) {
                    if (! in_array((int) $row['value'], [2, 3, 4], true)) {
                        echo "DIFFERENT a domain user read domain {$row['value']}\n";
                        exit(1);
                    }
                }
            }
            $counts['compared']++;
            $counts['with requests'] += $actual['totals']['requests'] > 0 ? 1 : 0;
            $counts['with errors'] += $actual['totals']['errors'] > 0 ? 1 : 0;
            $counts['sampled'] += RawRequestRows::anyPartial($scope) ? 1 : 0;
        }
    }
}
echo 'PARITY '.json_encode($counts)."\n";
"""


def main() -> None:
    cost.CLICKHOUSE = CLICKHOUSE
    try:
        cost.run('docker', 'network', 'create', NETWORK)
        cost.run('docker', 'run', '-d', '--name', CLICKHOUSE, '--network', NETWORK, '--memory', '1g', '--cpus', '2', '--ulimit', 'nofile=262144:262144',
                 '-e', 'CLICKHOUSE_USER=cdnf', '-e', f'CLICKHOUSE_PASSWORD={cost.PASSWORD}', '-e', 'CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1', cost.image())
        cost.wait_for_clickhouse()
        cost.clickhouse('', stdin=(cost.ROOT / 'docker/clickhouse/init.sql').read_text())
        cost.clickhouse(SEED)
        request = cost.clickhouse("SELECT request_id FROM cdnf.edge_events WHERE domain_id = 2 AND event_type = 'request' ORDER BY request_id LIMIT 1")
        cost.run(*cost.COMPOSE, 'run', '-d', '--no-deps', '--name', CORE, '-e', f'CLICKHOUSE_URL=http://{CLICKHOUSE}:8123', '-e', 'CLICKHOUSE_USER=cdnf',
                 '-e', f'CLICKHOUSE_PASSWORD={cost.PASSWORD}', '-e', 'CLICKHOUSE_CLUSTER=', '--entrypoint', 'sleep', 'core', '600')
        cost.run('docker', 'update', '--memory', '768m', '--memory-swap', '768m', '--cpus', '2', CORE)
        cost.run('docker', 'network', 'connect', NETWORK, CORE)
        result = cost.run('docker', 'exec', CORE, 'php', 'artisan', 'tinker', '--execute', PHP.replace('%(request)s', request), check=False)
        lines = [line for line in result.stdout.splitlines() if line.startswith(('PARITY ', 'DIFFERENT '))]
        assert len(lines) == 1 and lines[0].startswith('PARITY '), (lines[:1], result.stdout[-3000:], result.stderr[-3000:])
        print(lines[0])
        print('e2e investigate parity passed')
    finally:
        cost.run('docker', 'rm', '-fv', CORE, CLICKHOUSE, check=False)
        cost.run('docker', 'network', 'rm', NETWORK, check=False)


if __name__ == '__main__':
    main()
