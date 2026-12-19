#!/usr/bin/env python3
"""Panel and API analytics queries on the development ClickHouse: rollups only across domains, time per query.

Takes the busiest domains of the development ClickHouse (about 20,000 domains of generated traffic), creates them in an in-memory
SQLite control database (the development PostgreSQL is never touched) and runs the store calls behind every analytics screen for
three scopes: the whole platform, a set of domains (a user's portfolio) and one domain. Each call runs several times. It then
reads ClickHouse's own query log and requires

- no query that reads the raw event tables (edge_events, dns_events) outside one domain, in the platform or portfolio scopes,
- the server time of every query to be under 1 second at the 95th percentile.

A call is the work of one card and may run several queries in sequence; calls over 1 second at the 95th percentile are printed as slow
and are not a failure by themselves, because the cards of a page load separately.

The measured numbers are printed and never fixed. This measures the data layer a page waits for, not the browser, and the volume is
what the development stack holds, not 1,000,000 domains. ClickHouse is only read, except for the rollup `edge_compression_hourly`,
whose reader grant is added by the stack's user configuration; the script reads it as the administrator account in the same stack.

Run from the repository root with the development stack up:

    python3 tests/e2e/panel_rollup_latency.py [--domains 5000] [--repeat 5] [--days 7]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics
import subprocess
import uuid

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ['docker', 'compose', '-f', 'compose.dev.yml', '-f', 'compose.test.yml']
P95_LIMIT_MS = 1000

PHP = r"""
use App\Models\Domain;
use App\Models\User;
use App\Support\AnalyticsStore;
use Carbon\CarbonImmutable;
use Illuminate\Validation\ValidationException;
if (config('database.default') !== 'sqlite' || config('database.connections.sqlite.database') !== ':memory:') {
    throw new RuntimeException('Refusing to run outside in-memory SQLite.');
}
Illuminate\Support\Facades\Artisan::call('migrate', ['--force' => true]);
$ids = json_decode('%(ids)s', true);
$repeat = %(repeat)d;
$user = User::query()->forceCreate(['name' => 'latency', 'email' => 'latency@example.test', 'password' => bcrypt(Illuminate\Support\Str::random(32)), 'type' => 'user']);
$created = now()->subYear();
foreach (array_chunk($ids, 500) as $chunk) {
    Domain::query()->insert(array_map(fn (int $id): array => ['id' => $id, 'name' => "d{$id}.latency.test", 'display_name' => "d{$id}", 'revision' => 1,
        'lifecycle_state' => 'active', 'created_at' => $created, 'updated_at' => $created], $chunk));
}
$set = Domain::query()->orderBy('id')->limit(AnalyticsStore::MAX_SCOPE_DOMAINS)->get()->all();
$one = Domain::query()->findOrFail($ids[0]);
$store = app(AnalyticsStore::class);
$now = CarbonImmutable::now('UTC');
$week = [...AnalyticsStore::coveringHours($now->subDays(%(days)d), $now), 'raw' => false];
$day = ['from' => $now->subDay(), 'to' => $now, 'raw' => true];
$views = ['timeseries', 'status-codes', 'cache', 'countries', 'hostnames', 'origin', 'edges', 'domains', 'compression', 'security-bands', 'security-actions', 'security-countries', 'security-asns', 'security-paths', 'security-agents', 'dns'];
foreach (['platform' => null, 'portfolio' => $set, 'one domain' => $one] as $scope => $domain) {
    $calls = ['summary' => fn () => $store->summary($domain, $week)];
    foreach ($views as $view) {
        $raw = in_array($view, ['security-paths', 'security-agents'], true);
        $calls["aggregate {$view}"] = function () use ($store, $domain, $week, $day, $view, $raw) {
            if ($view === 'compression') {
                // The reader grant for the new rollup comes with the stack's user configuration; read it as the administrator account here.
                config(['services.clickhouse.username' => 'cdnf', 'services.clickhouse.password' => 'cdnf-dev-only']);
            }
            try {
                return $store->aggregate($domain, $raw ? $day : $week, $view);
            } finally {
                config(['services.clickhouse.username' => env('CLICKHOUSE_READER_USER', config('services.clickhouse.username')), 'services.clickhouse.password' => env('CLICKHOUSE_READER_PASSWORD', config('services.clickhouse.password'))]);
            }
        };
    }
    $calls['operationalTrafficSeries'] = fn () => $store->operationalTrafficSeries($domain, $week);
    $calls['operationalDnsSeries'] = fn () => $store->operationalDnsSeries($domain, $week);
    foreach (['hostname', 'country', 'path'] as $by) {
        $calls["responseTimes {$by}"] = fn () => $store->responseTimes($domain, $by === 'path' ? $day : $week, $by);
    }
    $calls['responseTimes overall'] = fn () => $store->responseTimes($domain, $week);
    foreach (['traffic', 'cache', 'origin', 'dns'] as $focus) {
        $calls["investigation {$focus}"] = fn () => $store->investigation($domain, $week, $day, $focus);
    }
    foreach ($calls as $name => $call) {
        for ($i = 0; $i < $repeat; $i++) {
            $started = hrtime(true);
            $outcome = 'ok';
            try {
                $call();
            } catch (ValidationException) {
                $outcome = 'refused';
            } catch (Throwable $e) {
                $outcome = 'error:'.get_class($e);
            }
            echo 'CALL ' . json_encode(['scope' => $scope, 'call' => $name, 'ms' => round((hrtime(true) - $started) / 1e6, 1), 'outcome' => $outcome]) . "\n";
        }
    }
}
echo 'WINDOW ' . json_encode(['started' => $now->subSecond()->format('Y-m-d H:i:s'), 'ended' => now('UTC')->addSeconds(2)->format('Y-m-d H:i:s'), 'domains' => count($set)]) . "\n";
"""


def run(*args: str, check: bool = True, timeout: int = 1800) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, text=True, capture_output=True, timeout=timeout, cwd=ROOT)


def clickhouse(sql: str) -> str:
    return run('docker', 'compose', '-f', 'compose.dev.yml', 'exec', '-T', 'clickhouse', 'clickhouse-client', '--query', sql).stdout.strip()


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--domains', type=int, default=5000)
    parser.add_argument('--repeat', type=int, default=5)
    parser.add_argument('--days', type=int, default=7, help='the rollup range every call reads')
    options = parser.parse_args()
    ids = [int(value) for value in clickhouse(
        f"SELECT domain_id FROM cdnf.edge_hourly WHERE domain_id > 0 AND interval_start >= now() - INTERVAL 60 DAY GROUP BY domain_id ORDER BY sum(requests) DESC LIMIT {options.domains}").split()]
    total = int(clickhouse('SELECT count(DISTINCT domain_id) FROM cdnf.edge_hourly WHERE domain_id > 0'))
    assert len(ids) == options.domains, f'the development ClickHouse has only {len(ids)} domains with traffic in the range; seed it first'
    name = 'cdnf-panel-latency-' + uuid.uuid4().hex[:8]
    run(*COMPOSE, 'run', '-d', '--no-deps', '--name', name, '--entrypoint', 'sleep', 'core', '1800')
    try:
        addresses = run('docker', 'inspect', '-f', '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}', name).stdout.split()
        result = run('docker', 'exec', name, 'php', '-d', 'memory_limit=1G', 'artisan', 'tinker', '--execute', PHP % {'ids': json.dumps(ids), 'repeat': options.repeat, 'days': options.days}, check=False)
        assert result.returncode == 0, (result.stdout[-3000:], result.stderr[-3000:])
        calls = [json.loads(line.removeprefix('CALL ')) for line in result.stdout.splitlines() if line.startswith('CALL ')]
        window = json.loads(next(line.removeprefix('WINDOW ') for line in result.stdout.splitlines() if line.startswith('WINDOW ')))
        errors = sorted({(c['scope'], c['call'], c['outcome']) for c in calls if c['outcome'].startswith('error')})
        assert not errors, f'calls failed: {errors}'
        clickhouse('SYSTEM FLUSH LOGS')
        mine = ' OR '.join(f"toString(address) LIKE '%{ip}'" for ip in addresses)
        print(f"development ClickHouse: {total} domains with hourly rollup rows; scopes: platform, portfolio of {window['domains']} domains, one domain; {options.repeat} runs per call")
        print('scope|calls|runs|p50 ms|p95 ms|max ms|sum of p95 ms (one page of every call, run in sequence)')
        failed = []
        for scope in ('platform', 'portfolio', 'one domain'):
            per_call: dict[str, list[float]] = {}
            for call in calls:
                if call['scope'] == scope and call['outcome'] == 'ok':
                    per_call.setdefault(call['call'], []).append(call['ms'])
            every = [ms for values in per_call.values() for ms in values]
            sums = sum(p95(values) for values in per_call.values())
            print(f"{scope}|{len(per_call)}|{len(every)}|{statistics.median(every):.1f}|{p95(every):.1f}|{max(every):.1f}|{sums:.0f}")
            for call, values in per_call.items():
                if p95(values) >= P95_LIMIT_MS:
                    failed.append((scope, call, p95(values)))
        refused = sorted({(c['scope'], c['call']) for c in calls if c['outcome'] == 'refused'})
        print('refused with "select one domain":', ', '.join(f'{scope}: {call}' for scope, call in refused) or 'none')
        rows = clickhouse(
            "SELECT query FROM system.query_log WHERE type = 'QueryFinish' AND user IN ('cdnf_reader', 'cdnf') "
            f"AND event_time BETWEEN '{window['started']}' AND '{window['ended']}' AND ({mine}) "
            "AND (has(tables, 'cdnf.edge_events') OR has(tables, 'cdnf.dns_events')) AND query LIKE '%FORMAT JSONEachRow%' FORMAT JSONEachRow").splitlines()
        raw = [json.loads(row)['query'] for row in rows]
        across = [q for q in raw if '_CAST([' in q or ('domain_id = _CAST(' not in q and 'served_domain_id = _CAST(' not in q)]
        print(f'queries that read a raw event table: {len(raw)}; of them across domains: {len(across)}')
        for scope, call, value in failed:
            print(f'slow call (several queries in sequence): {scope}: {call}: p95 {value:.0f} ms')
        durations = [int(value) for value in clickhouse(
            "SELECT query_duration_ms FROM system.query_log WHERE type = 'QueryFinish' AND user IN ('cdnf_reader', 'cdnf') "
            f"AND event_time BETWEEN '{window['started']}' AND '{window['ended']}' AND ({mine}) "
            "AND query LIKE '%FORMAT JSONEachRow%' AND query NOT LIKE '%system.%'").split()]
        print(f'ClickHouse queries of this run: {len(durations)}; server time p50 {statistics.median(durations):.0f} ms, p95 {p95(durations):.0f} ms, max {max(durations)} ms')
        assert not across, 'raw event tables read across domains:\n' + '\n'.join(q[:300] for q in across[:5])
        assert p95(durations) < P95_LIMIT_MS, f'the 95th percentile of query time is {p95(durations):.0f} ms'
        print('e2e panel rollup latency passed')
    finally:
        run('docker', 'rm', '-f', name, check=False)


if __name__ == '__main__':
    main()
