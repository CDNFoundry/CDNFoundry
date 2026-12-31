#!/usr/bin/env python3
"""Size and speed of the latency rollup pair on a disposable ClickHouse.

Size: loads the deterministic traffic of `scripts/observability/seed.py` as raw events, so the traffic rollups and the latency
pair fill through their own materialized views, merges every part, and requires the pair (hourly and daily) to add at most
25 percent to the bytes of the hourly and daily traffic rollups together.

Speed: seeds 31 days of hourly history of both rollups for a portfolio of domains, then times the response time panel (the
overall figures plus one breakdown) over 30 days for every measure, with and without the cache filter, for one domain, the
portfolio and the whole platform. The 95th percentile must be under 1 second in every scope.

The development ClickHouse and databases are never touched. Run from the repository root:

    python3 tests/e2e/latency_rollup_gates.py [--domains 5000] [--repeat 3] [--scale 1] [--only size|speed]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys

import yaml

from response_time_queries import PASSWORD, isolated_store

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/observability'))
import seed  # noqa: E402

PAIR = ('edge_latency_hourly', 'edge_latency_daily')
TRAFFIC = ('edge_traffic_hourly', 'edge_traffic_daily')
SIZE_LIMIT = 0.25
P95_LIMIT_MS = 1000
# Both measurements run at the memory limit of the production ClickHouse service. ClickHouse starts one thread per free
# gigabyte, so a smaller limit would time a server no installation runs, and a denser seed does not fit in one gigabyte.
CLICKHOUSE_MEMORY = yaml.safe_load((ROOT / 'compose.prod.yml').read_text())['services']['clickhouse']['mem_limit']
CHUNK_ROWS = 50_000
SEED_HOURS = 2
# Small blocks and one thread, so the seeding inserts and their materialized views stay small in memory.
INSERT_SETTINGS = ('--max_threads=1', '--max_block_size=8192', '--max_insert_block_size=65536', '--min_insert_block_size_bytes=33554432')

PANEL = r"""
ini_set('memory_limit', '1G');
$created = now()->subYear();
foreach (array_chunk(range(1, %(domains)d), 500) as $chunk) {
    Domain::query()->insert(array_map(fn (int $id): array => ['id' => $id, 'name' => "d{$id}.example.test", 'display_name' => "d{$id}", 'revision' => 1,
        'lifecycle_state' => 'active', 'created_at' => $created, 'updated_at' => $created], $chunk));
}
$set = Domain::query()->orderBy('id')->limit(AnalyticsStore::MAX_SCOPE_DOMAINS)->get()->all();
$scopes = ['one domain' => Domain::query()->findOrFail(1), 'portfolio' => $set, 'platform' => null];
$range = ['from' => $to->subDays(30), 'to' => $to];
foreach ($scopes as $name => $scope) {
    foreach (array_keys(AnalyticsStore::RESPONSE_TIME_MEASURES) as $measure) {
        foreach ([null, 'MISS'] as $cache) {
            foreach (['hostname', 'country', 'edge'] as $by) {
                for ($i = 0; $i < %(repeat)d; $i++) {
                    $component = $store->withinWidgetBudget();
                    $started = hrtime(true);
                    try {
                        $overall = $component->responseTimes($scope, $range, cache: $cache);
                        $rows = $component->responseTimes($scope, $range, $by, $measure, null, $cache);
                        $outcome = $overall === [] || $rows === [] ? 'empty' : 'ok';
                    } catch (Throwable $error) {
                        $outcome = 'FAIL '.class_basename($error);
                    }
                    echo 'CALL '.json_encode(['scope' => $name, 'call' => "{$measure} by {$by}".($cache ? " {$cache}" : ''),
                        'ms' => round((hrtime(true) - $started) / 1e6, 1), 'outcome' => $outcome])."\n";
                }
            }
        }
    }
}
echo 'SCOPE '.count($set)."\n";
"""


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]


def stored_bytes(query, table: str) -> tuple[int, int]:
    query(f'OPTIMIZE TABLE cdnf.{table} FINAL')
    values = query(f"SELECT sum(rows), sum(bytes_on_disk) FROM system.parts WHERE active AND database = 'cdnf' AND table = '{table}'").split()
    return int(values[0]), int(values[1])


def chunks(sql: str) -> list[str]:
    """The same rows in bounded inserts: an insert that reads `numbers(N)` is split into consecutive ranges of it."""
    found = re.search(r'FROM numbers\((\d+)\)', sql)
    if found is None:
        return [sql]
    total = int(found[1])
    return [sql.replace(found[0], f'FROM numbers({start}, {min(CHUNK_ROWS, total - start)})') for start in range(0, total, CHUNK_ROWS)]


def size(scale: int) -> float:
    statements: list[str] = []
    seed.clickhouse = statements.append
    seed.backfill_clickhouse()
    with isolated_store(memory=CLICKHOUSE_MEMORY) as (query, _):
        # Each repetition moves the hash inputs, so a larger scale adds different requests instead of repeating the same rows.
        for copy in range(scale):
            for sql in statements:
                for chunk in chunks(sql.replace('SELECT number AS n,', f'SELECT number + {copy * 10_000_000} AS n,')):
                    subprocess.run(['docker', 'exec', '-i', query.container, 'clickhouse-client', '--user', 'cdnf', '--password', PASSWORD, '--multiquery',
                                    *INSERT_SETTINGS], input=chunk, text=True, check=True, timeout=600)
        print('table|rows|bytes on disk')
        sizes = {}
        for table in (*TRAFFIC, *PAIR):
            rows, sizes[table] = stored_bytes(query, table)
            assert rows > 0, f'{table} is empty'
            print(f'{table}|{rows}|{sizes[table]}')
    ratio = sum(sizes[t] for t in PAIR) / sum(sizes[t] for t in TRAFFIC)
    print(f'latency pair is {ratio:.1%} of the traffic rollups (limit {SIZE_LIMIT:.0%}), scale {scale}')
    return ratio


def explained(query, sql: str) -> None:
    """Runs a seeding statement and, when the server refuses it, says why."""
    try:
        query(sql)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f'seeding stopped: {error.stderr[:600]}') from None


def seed_history(query, domains: int) -> None:
    """One row per domain and hour in both hourly rollups for 31 days, three requests each; the daily views follow."""
    quantile = 'quantilesTDigestState(0.5, 0.95, 0.99)'
    settings = ' SETTINGS ' + ', '.join(setting.removeprefix('--') for setting in INSERT_SETTINGS)
    # A few hours at a time, so no insert needs more memory than the server has.
    for day, first in ((day, first) for day in range(31) for first in range(0, 24, SEED_HOURS)):
        source = (f'FROM (SELECT number, intDiv(number, 3) AS g, 1 + g % {domains} AS d, '
                  f'toStartOfDay(now()) - INTERVAL {day} DAY + toIntervalHour(intDiv(g, {domains})) AS hour '
                  f'FROM numbers({first * domains * 3}, {SEED_HOURS * domains * 3})) WHERE hour <= now() GROUP BY hour, d')
        keys = "hour, d, concat('h', toString(d % 200), '.example.test'), concat('C', toString(d % 50)), concat('edge-', toString(d % 8))"
        value = lambda salt, modulus: f'{quantile}(toUInt32(cityHash64(number, {salt}) % {modulus}))'
        explained(query, 'INSERT INTO cdnf.edge_traffic_hourly (interval_start, domain_id, hostname, country, edge_id, cache_status, protocol, status, requests, '
              'origin_latency_samples, edge_latency_q, origin_latency_q, ttfb_q) '
              f"SELECT {keys}, if(d % 2 = 0, 'HIT', 'MISS'), 'h2', 200, count(), count(), {value(1, 2000)}, {value(2, 1500)}, {value(3, 1000)} {source}{settings}")
        # Three requests of eight measures each, in the slots the rollup view writes (measure * 256 + step).
        slot = lambda measure, salt, modulus: f'toUInt16({measure * 256} + if(cityHash64(number, {salt}) % {modulus} = 0, 0, 1 + floor(4 * log2(cityHash64(number, {salt}) % {modulus}))))'
        slots = ', '.join(slot(*of) for of in ((0, 1, 2000), (1, 4, 900), (2, 5, 40), (3, 8, 3000), (4, 7, 200), (5, 3, 1000), (6, 2, 1500), (7, 6, 800)))
        explained(query, 'INSERT INTO cdnf.edge_latency_hourly (interval_start, domain_id, hostname, country, edge_id, cache_status, timings) '
              f"SELECT {keys}, if(d % 2 = 0, 'HIT', 'MISS'), sumMap(mapFromArrays([{slots}], arrayMap(n -> toUInt64(1), range(8)))) {source}{settings}")


def speed(domains: int, repeat: int) -> list[str]:
    with isolated_store(memory=CLICKHOUSE_MEMORY) as (query, tinker):
        seed_history(query, domains)
        print('seeded rows: ' + json.dumps({t: int(query(f'SELECT count() FROM cdnf.{t}')) for t in (*TRAFFIC, *PAIR)}))
        try:
            output = tinker(PANEL % {'domains': domains, 'repeat': repeat}).splitlines()
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f'panel timing stopped: {error.stdout[-2000:]}{error.stderr[-2000:]}') from None
    calls = [json.loads(line.removeprefix('CALL ')) for line in output if line.startswith('CALL ')]
    assert calls, output[-20:]
    wrong = sorted({(c['scope'], c['call'], c['outcome']) for c in calls if c['outcome'] != 'ok'})
    print(f"30 days, portfolio of {next(line.split()[1] for line in output if line.startswith('SCOPE '))} domains")
    print('scope|calls|failed|p50 ms|p95 ms|max ms|slowest call')
    failed = [f'{len(wrong)} calls failed or returned nothing, first {wrong[:5]}'] if wrong else []
    for scope in ('one domain', 'portfolio', 'platform'):
        rows = [c for c in calls if c['scope'] == scope]
        times = [c['ms'] for c in rows]
        slowest = max(rows, key=lambda c: c['ms'])
        print(f"{scope}|{len(rows)}|{sum(c['outcome'] != 'ok' for c in rows)}|{statistics.median(times):.0f}|{p95(times):.0f}|{max(times):.0f}|{slowest['call']}")
        if p95(times) >= P95_LIMIT_MS:
            failed.append(f'{scope}: p95 {p95(times):.0f} ms')
    return failed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--domains', type=int, default=5000, help='domains in the seeded history')
    parser.add_argument('--repeat', type=int, default=3, help='runs of every panel call')
    parser.add_argument('--scale', type=int, default=1, help='copies of the seeded traffic in the size measurement')
    parser.add_argument('--only', choices=['size', 'speed'], help='run one of the two measurements')
    options = parser.parse_args()
    ratio = None if options.only == 'speed' else size(options.scale)
    failed = [] if options.only == 'size' else speed(options.domains, options.repeat)
    if ratio is not None and ratio > SIZE_LIMIT:
        failed.append(f'latency pair adds {ratio:.1%} to the traffic rollups')
    assert not failed, '; '.join(failed)
    print('e2e latency rollup gates passed')


if __name__ == '__main__':
    main()
