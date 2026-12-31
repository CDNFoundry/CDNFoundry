#!/usr/bin/env python3
"""Qualify the response time breakdown on a disposable ClickHouse: every measure, the cache filter, and each source.

Events with known timings go through the real materialized views into the latency rollup pair and the traffic rollups, and
the application's own AnalyticsStore reads them back from raw events (paths), the hourly rollups, and the hourly plus daily
rollups. A second domain has history from before the histograms, kept as percentile states only, which must add up with the
newer days. Missing timings must stay out of every state and never read as 0. The development ClickHouse and databases are
never touched. Run from the repository root:

    python3 tests/e2e/response_time_breakdown.py
"""
from __future__ import annotations

import json

from response_time_queries import PRELUDE, isolated_store

DOMAIN = 998
OLDER = 997
# The rollups keep a histogram whose steps are 19 percent wide, so a time reads up to about 9 percent off.
STEP = 0.1
MIGRATION = '2026_12_31_response_time_histograms.sql'

SEED = """
INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, method, path, status, event_type, server_protocol, cache_status, country, edge_id,
    request_time_ms, edge_ttfb_ms, upstream_connect_ms, upstream_header_ms, origin_latency_ms, waf_processing_us)
SELECT now64(3) - INTERVAL {age}, {domain}, 'timing.example.test', 'GET', '/known', 200, 'request', 'h2', {cache}, 'SG', 'edge-1',
    {request_time}, {edge_ttfb}, {connect}, {header}, {origin}, {waf}
FROM numbers({count})
"""

# name: (count, cache, request_time, edge_ttfb, connect, header, origin, waf microseconds)
GROUPS = {
    # 60 requests to the origin: 20 on a new connection, 40 on a reused one. Edge processing is 150 - 100 = 50 ms, transfer 200 ms.
    'miss_new_connection': (20, "'MISS'", 350, 150, 30, 100, 130, 400),
    'miss_reused_connection': (40, "'MISS'", 350, 150, 0, 100, 130, 0),
    # 40 hits answered by the edge: no origin timing, 5 ms to the first byte, 7 ms in total.
    'hit': (40, "'HIT'", 7, 5, 'NULL', 'NULL', 'NULL', 0),
    # The origin was contacted but never sent headers: it has a first byte and a total, but no edge processing sample.
    'miss_origin_failed': (5, "'MISS'", 1200, 900, 3, 'NULL', 'NULL', 0),
    # Rows from before the cell reported the first byte: a total, and nothing else.
    'before_first_byte': (10, "'MISS'", 80, 'NULL', 'NULL', 'NULL', 'NULL', 0),
}

READS = r"""
$known = $domain(%(domain)d);
$ranges = ['hourly' => ['from' => $to->subDay(), 'to' => $to], 'daily' => ['from' => $to->subDays(6), 'to' => $to]];
foreach ($ranges as $source => $range) {
    foreach ([null, 'HIT', 'MISS'] as $cache) {
        echo 'RESULT ' . json_encode([$source, $cache ?? 'ALL', null, $store->responseTimes($known, $range, null, 'total', null, $cache)]) . "\n";
        foreach (['processing', 'origin_ttfb', 'connect', 'waf', 'transfer', 'ttfb'] as $order) {
            foreach (['hostname', 'country', 'edge'] as $by) {
                echo 'RESULT ' . json_encode([$source, $cache ?? 'ALL', "{$by}:{$order}", $store->responseTimes($known, $range, $by, $order, null, $cache)]) . "\n";
                // The panel reads both in one query: the same overall figures and the same groups in the same order.
                $card = $store->responseTimesWithBreakdown($known, $range, $by, $order, null, $cache);
                $groups = $store->responseTimes($known, $range, $by, $order, null, $cache);
                $same = $card['overall'] == $store->responseTimes($known, $range, null, 'total', null, $cache)[0]
                    && array_map(fn (array $row, array $group): array => array_intersect_key($row, $group), $card['rows'], $groups) == $groups;
                echo 'CARD ' . ($same ? 'same' : json_encode([$source, $cache, $by, $order, $card, $groups])) . "\n";
            }
        }
    }
}
$day = ['from' => $to->subDay(), 'to' => $to];
foreach ([null, 'HIT', 'MISS'] as $cache) {
    echo 'RESULT ' . json_encode(['path', $cache ?? 'ALL', null, $store->responseTimes($known, $day, null, 'total', null, $cache)]) . "\n";
    foreach (['processing', 'origin_ttfb', 'connect', 'waf', 'transfer', 'ttfb'] as $order) {
        echo 'RESULT ' . json_encode(['path', $cache ?? 'ALL', "path:{$order}", $store->responseTimes($known, $day, 'path', $order, null, $cache)]) . "\n";
    }
}
"""

# Three days ago, before the histograms: 200 requests of 1 to 200 ms in total, and half of that to the first byte of the origin.
STATES = """
INSERT INTO cdnf.edge_traffic_hourly (interval_start, domain_id, hostname, country, edge_id, cache_status, protocol, status, requests, origin_latency_samples,
    edge_latency_q, origin_latency_q, ttfb_q)
SELECT toStartOfHour(now() - INTERVAL 3 DAY), {domain}, 'timing.example.test', 'SG', 'edge-1', 'MISS', 'h2', 200, 200, 200,
    quantilesTDigestState(0.5, 0.95, 0.99)(toUInt32(number + 1)), quantilesTDigestState(0.5, 0.95, 0.99)(toUInt32(number + 1)),
    quantilesTDigestState(0.5, 0.95, 0.99)(toUInt32(intDiv(number + 1, 2))) FROM numbers(200);
INSERT INTO cdnf.edge_latency_hourly (interval_start, domain_id, hostname, country, edge_id, cache_status, ttfb_samples, origin_ttfb_samples, waf_samples, edge_ttfb_q, waf_q)
SELECT toStartOfHour(now() - INTERVAL 3 DAY), {domain}, 'timing.example.test', 'SG', 'edge-1', 'MISS', 200, 200, 200,
    quantilesTDigestState(0.5, 0.95, 0.99)(toUInt32(number + 1)), quantilesTDigestState(0.5, 0.95, 0.99)(toUInt32(1000 * (number + 1))) FROM numbers(200);
INSERT INTO cdnf.edge_latency_daily SELECT toStartOfDay(interval_start) AS interval_start, * EXCEPT interval_start FROM cdnf.edge_latency_hourly WHERE domain_id = {domain};
INSERT INTO cdnf.schema_migrations (name, checksum, applied_at) VALUES ('{migration}', '', now() - INTERVAL 2 DAY)
"""

OLDER_READS = r"""
$older = $domain(%(domain)d);
$range = ['from' => $to->subDays(6), 'to' => $to];
echo 'RESULT ' . json_encode($store->responseTimes($older, $range)) . "\n";
echo 'RESULT ' . json_encode($store->responseTimes($older, $range, 'country', 'waf')) . "\n";
echo 'RESULT ' . json_encode($store->responseTimes($older, ['from' => $to->subDay(), 'to' => $to])) . "\n";
"""


def close(row: dict, measure: str, requests: int, median: int, tolerance: int = 1, every_percentile: bool = True) -> None:
    """The requests measured, and the median (and, for a measure that is constant, the other percentiles) within a tolerance."""
    tolerance = max(tolerance, median * STEP)
    assert row[f'{measure}_requests'] == requests, (measure, row)
    if requests == 0:
        assert row[f'{measure}_p50_ms'] is None and row[f'{measure}_p95_ms'] is None and row[f'{measure}_p99_ms'] is None, (measure, row)
        return
    for percentile in ('p50', 'p95', 'p99') if every_percentile else ('p50',):
        assert abs(row[f'{measure}_{percentile}_ms'] - median) <= tolerance, (measure, percentile, row)


def older(query, tinker) -> None:
    """States from before the histograms and the histograms after them read as one: every request once, and the right percentiles."""
    for sql in STATES.format(domain=OLDER, migration=MIGRATION).split(';'):
        query(sql)
    # One hour ago, 200 more requests of the same 1 to 200 ms, through the views.
    query("INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, method, path, status, event_type, server_protocol, cache_status, country, edge_id, "
          "request_time_ms, edge_ttfb_ms, upstream_connect_ms, upstream_header_ms, origin_latency_ms, waf_processing_us) "
          f"SELECT now64(3) - INTERVAL 1 HOUR, {OLDER}, 'timing.example.test', 'GET', '/', 200, 'request', 'h2', 'MISS', 'SG', 'edge-1', "
          "number + 1, number + 1, 0, intDiv(number + 1, 2), number + 1, 1000 * (number + 1) FROM numbers(200)")
    long, countries, day = (json.loads(line.removeprefix('RESULT ')) for line in tinker(OLDER_READS % {'domain': OLDER}).splitlines() if line.startswith('RESULT '))
    for rows, requests in ((long, 400), (countries, 400), (day, 200)):
        row = rows[0]
        for measure, half in (('total', 1), ('origin', 1), ('waf', 1), ('ttfb', 1), ('origin_ttfb', 2)):
            if f'{measure}_requests' not in row:
                continue
            assert row[f'{measure}_requests'] == requests, (measure, row)
            for percentile, value in (('p50', 100), ('p95', 190), ('p99', 198)):
                assert abs(row[f'{measure}_{percentile}_ms'] - value / half) <= max(2, STEP * value / half), (measure, percentile, row)


def main() -> None:
    with isolated_store() as (query, tinker):
        for age in ('1 HOUR', '3 DAY'):
            for name, (count, cache, request_time, ttfb, connect, header, origin, waf) in GROUPS.items():
                query(SEED.format(age=age, domain=DOMAIN, cache=cache, request_time=request_time, edge_ttfb=ttfb, connect=connect,
                                  header=header, origin=origin, waf=waf, count=count))
        # A TLS failure carries no request timing and must not enter any state.
        query("INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, event_type, edge_ttfb_ms) "
              f"SELECT now64(3) - INTERVAL 1 HOUR, {DOMAIN}, 'timing.example.test', 'tls', 1 FROM numbers(7)")

        results: dict[tuple, list] = {}
        cards = 0
        for line in tinker(READS % {'domain': DOMAIN}).splitlines():
            if line.startswith('CARD '):
                assert line == 'CARD same', line
                cards += 1
            if line.startswith('RESULT '):
                source, cache, order, rows = json.loads(line.removeprefix('RESULT '))
                results[(source, cache, order)] = rows
        assert results, 'no results were read'

        # The path read is raw events from one hour ago; the rollup reads hold both ages, so daily doubles.
        assert cards == 2 * 3 * 6 * 3, cards
        for source, copies in (('hourly', 1), ('daily', 2), ('path', 1)):
            everything = results[(source, 'ALL', None)][0]
            hits = results[(source, 'HIT', None)][0]
            misses = results[(source, 'MISS', None)][0]
            # Edge TTFB: every row that reported it (not the 10 old rows, not the TLS rows).
            assert everything['ttfb_requests'] == 105 * copies
            close(hits, 'ttfb', 40 * copies, 5)
            assert everything['ttfb_requests'] == hits['ttfb_requests'] + misses['ttfb_requests']
            # Edge processing: hits (5 ms) and answered origin requests (50 ms); the failed origin requests have no split.
            close(hits, 'processing', 40 * copies, 5)
            close(misses, 'processing', 60 * copies, 50)
            # Origin connect covers new connections only; reused ones and hits have no sample, and the connect of a failed origin
            # attempt that did open one (3 ms) is a sample.
            close(misses, 'connect', 25 * copies, 30, 3, every_percentile=False)
            close(hits, 'connect', 0, 0)
            # Origin first byte and response time, only for requests that reached the origin and got an answer.
            close(misses, 'origin_ttfb', 60 * copies, 100)
            close(misses, 'origin', 60 * copies, 130)
            close(hits, 'origin_ttfb', 0, 0)
            # WAF time is stored in microseconds and read in milliseconds: 400 microseconds is under one millisecond.
            close(misses, 'waf', 20 * copies, 0)
            close(hits, 'waf', 0, 0)
            # Content transfer: total minus the first byte.
            close(hits, 'transfer', 40 * copies, 2)
            close(misses, 'transfer', 65 * copies, 200, 1, every_percentile=False)
            close(misses, 'ttfb', 65 * copies, 150, 1, every_percentile=False)
            # The total counts the old rows too, and a hit plus a miss total is the whole.
            assert everything['total_requests'] == hits['total_requests'] + misses['total_requests'] == 115 * copies
            # The TLS rows added nothing.
            assert everything['ttfb_requests'] == 105 * copies

        # Breakdown rows carry the measure that ranks them.
        for source in ('hourly', 'daily', 'path'):
            for order in ('processing', 'origin_ttfb', 'connect', 'waf', 'transfer', 'ttfb'):
                by = 'path' if source == 'path' else 'hostname'
                rows = results[(source, 'MISS', f'{by}:{order}')]
                assert len(rows) == 1 and rows[0][f'{order}_requests'] > 0 and 'total_requests' in rows[0], (source, order, rows)
            assert results[(source, 'HIT', f'{"path" if source == "path" else "country"}:connect')] == [], 'a measure without a sample leaves the group out'
        older(query, tinker)
        print('response time breakdown passed')


if __name__ == '__main__':
    main()
