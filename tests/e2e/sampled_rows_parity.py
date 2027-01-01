#!/usr/bin/env python3
"""A domain that keeps only some raw rows must still count every request, per minute, exactly.

Runs a real cell, the production Vector pipeline and a throwaway ClickHouse (production schema and accounts) on their own
dual-stack network. The cell serves one domain that keeps every row and one that keeps errors, security events and 20 %
of the rest. The cell's configuration gets one extra access log that writes every request (the full log). The same traffic
(cache hits and misses, origin 404s and 502s, blocked requests, IPv4 and IPv6) is sent while everything is up, with a cell
reload in the middle, while ClickHouse is down, and while Vector is down with a cell reload.

For the sampled domain every rollup must equal the full log, minute by minute, with no tolerance, over all of it. For the
domain that keeps every row the rollups must equal the full log of what was sent while Vector ran: its rows travel as
datagrams, so the ones sent to a stopped Vector are lost, with sampling off as before. Raw rows: every error and blocked
request sent while Vector ran has its row, and the other requests of the sampled domain are a sample of the stated share.
The queries the panels and the API run over weighted rows are then run by a control-plane container.

    python3 tests/e2e/sampled_rows_parity.py [--edge-image IMAGE]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import pathlib
import random
import sys
import tempfile
import threading
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
import managed_waf  # noqa: E402  (the cell runtime host fixture)
from telemetry_count_parity import CLICKHOUSE, COMPOSE, CURL, PASSWORDS, TOKEN, VECTOR, run  # noqa: E402

EDGE, CELL = "e2e-sampled-edge", "cell-sampled"
FULL, SAMPLED = 1, 2
FLOOD, FLOOD_REQUESTS = 93, 4000
PERCENT = 20
# Requests per host and address family in one batch: cache hits, cacheable misses, 404, 502, blocked.
HITS, MISSES, MISSING, BROKEN, BLOCKED = 40, 20, 4, 4, 4

CONTROL = r"""
use App\Models\Domain;
if (config('database.default') !== 'sqlite' || config('database.connections.sqlite.database') !== ':memory:') {
    throw new RuntimeException('Refusing to run outside in-memory SQLite.');
}
Illuminate\Support\Facades\Artisan::call('migrate', ['--force' => true]);
$to = Carbon\CarbonImmutable::now('UTC');
$from = $to->subHours(2);
$domain = Domain::query()->forceCreate(['id' => %(domain)d, 'name' => 'sampled.test', 'display_name' => 'sampled', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => $from->subDay(), 'created_at' => $from->subDay(), 'raw_log_sample_percent' => %(percent)d]);
$store = app(App\Support\AnalyticsStore::class);
$raw = ['from' => $from, 'to' => $to, 'raw' => true];
$hours = ['from' => $from->startOfHour(), 'to' => $to->addHour()->startOfHour(), 'raw' => false, 'requested_from' => $from, 'requested_to' => $to];
$filters = App\Support\LogFilters::none();
echo 'SUMMARY ' . json_encode($store->summary($domain, $hours)) . "\n";
echo 'LOGS ' . json_encode(['api' => count($store->logs($domain, $raw, 'requests', null)['items']), 'page' => count($store->logEvents($domain, $raw, $filters, null, false)['items']),
    'export' => iterator_count($store->exportLogEvents($domain, $raw, $filters, null, false, 10000)),
    'chart' => array_sum(array_map(fn (array $b): int => $b['cache'] + $b['origin'] + $b['blocked'] + $b['edge'], $store->logOutcomes($domain, $raw, $filters, 3600)))]) . "\n";
echo 'ESTIMATE ' . json_encode([
    'urls' => array_sum(array_column($store->topUrls($domain, $raw), 'requests')),
    'paths' => count($store->aggregate($domain, $raw, 'security-paths')),
    'agents' => count($store->aggregate($domain, $raw, 'security-agents')),
    'compression' => count($store->aggregate($domain, $hours, 'compression')),
    'times' => count($store->responseTimes($domain, $raw, 'path')),
    'overall' => $store->responseTimes($domain, $hours)[0]['total_requests'],
    'investigation' => count($store->investigation($domain, $hours, $raw, 'traffic')) + count($store->investigation($domain, $hours, $raw, 'cache')) + count($store->investigation($domain, $hours, $raw, 'origin')),
    'examined' => $store->countEvents($domain->id, $from, '1', [])['examined'],
]) . "\n";
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--edge-image", default=os.environ.get("CDNF_WAF_IMAGE", "cdnfoundry/edge-runtime:waf-qualification"))
    options = parser.parse_args()
    suffix = uuid.uuid4().hex[:8]
    network = f"cdnf-e2e-sampled-{suffix}"
    names = {key: f"cdnf-e2e-sampled-{key}-{suffix}" for key in ("ch", "vector", "origin", "cell", "control")}

    def clickhouse(sql: str) -> list[list[str]]:
        out = run("docker", "exec", names["ch"], "clickhouse-client", "-u", "cdnf", "--password", PASSWORDS["cdnf"], "-q", sql).stdout
        return [line.split("\t") for line in out.splitlines()]

    def address(container: str, field: str) -> str:
        return json.loads(run("docker", "inspect", container).stdout)[0]["NetworkSettings"]["Networks"][network][field]

    # The collector needs a fixed address, so the network needs a chosen subnet: take one nothing else holds.
    for third in random.sample(range(20, 220), 20):
        if run("docker", "network", "create", "--ipv6", "--subnet", f"10.231.{third}.0/24", "--subnet", f"fd00:cda:{suffix[:4]}::/64", network, check=False).returncode == 0:
            break
    else:
        raise RuntimeError("no free test subnet in 10.231.0.0/16")
    vector_ip = f"10.231.{third}.10"
    try:
        with tempfile.TemporaryDirectory(prefix="cdnf-e2e-sampled-") as directory:
            tmp = pathlib.Path(directory)
            tmp.chmod(0o755)
            run("docker", "run", "-d", "--name", names["ch"], "--network", network, "--network-alias", "clickhouse",
                "-e", "CLICKHOUSE_DB=cdnf", "-e", "CLICKHOUSE_USER=cdnf", "-e", f"CLICKHOUSE_PASSWORD={PASSWORDS['cdnf']}",
                "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", "-e", f"GRAFANA_CLICKHOUSE_PASSWORD={PASSWORDS['cdnf_grafana']}",
                "-e", f"CLICKHOUSE_INGEST_PASSWORD={PASSWORDS['cdnf_ingest']}", "-e", f"CLICKHOUSE_READER_PASSWORD={PASSWORDS['cdnf_reader']}",
                "-e", f"CLICKHOUSE_ZONES_PASSWORD={PASSWORDS['cdnf_zones']}",
                "-v", f"{ROOT}/docker/clickhouse/init.sql:/docker-entrypoint-initdb.d/10-init.sql:ro",
                "-v", f"{ROOT}/docker/clickhouse/users.d/grafana.xml:/etc/clickhouse-server/users.d/grafana.xml:ro",
                "-v", f"{ROOT}/docker/clickhouse/users.d/telemetry.xml:/etc/clickhouse-server/users.d/telemetry.xml:ro", CLICKHOUSE)
            for _ in range(90):
                if run("docker", "exec", names["ch"], "clickhouse-client", "-u", "cdnf", "--password", PASSWORDS["cdnf"], "-q", "EXISTS TABLE cdnf.edge_count_volume_hourly_mv", check=False).stdout.strip() == "1":
                    break
                time.sleep(1)
            else:
                raise RuntimeError("ClickHouse did not finish creating the schema")
            time.sleep(6)
            run("docker", "run", "-d", "--name", names["vector"], "--network", network, "--ip", vector_ip, "--network-alias", "vector",
                "-e", f"CDNF_TELEMETRY_EDGE_ID={EDGE}", "-e", "CDNF_TELEMETRY_POP=e2e-pop", "-e", "CDNF_TELEMETRY_REGION=e2e-region",
                "-e", "CLICKHOUSE_ENDPOINT=http://clickhouse:8123", "-e", "CLICKHOUSE_USER=cdnf_ingest", "-e", f"CLICKHOUSE_PASSWORD={PASSWORDS['cdnf_ingest']}",
                "-e", f"EDGE_STATUS_TOKEN={TOKEN}", "-e", "VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true",
                "-v", "/vector-data-dir", "-v", f"{ROOT}/docker/vector/vector.yaml:/etc/vector/vector.yaml:ro", VECTOR)
            run("docker", "run", "-d", "--name", names["origin"], "--network", network, "nginx:1.30.3-alpine")
            origin_ip = address(names["origin"], "IPAddress")

            hosts = {}
            for name, domain_id in (("full", FULL), ("sampled", SAMPLED), ("flood", FLOOD)):
                record = managed_waf.host("off", False, 0, origin_ip)
                record.update({"domain": f"{name}.test", "domain_id": domain_id})
                record["origin"]["private_allowlist"] = ["10.231.0.0/16"]
                record["cache"] = {"enabled": True, "edge_ttl_seconds": 600, "browser_ttl_seconds": 0, "maximum_object_bytes": 1048576,
                                   "respect_origin_headers": False, "include_query_string": True, "ignore_cookie_names": [], "stale_if_error_seconds": 0,
                                   "stale_while_revalidate_seconds": 0, "status_ttl_seconds": {"200": 600}, "epoch": 1}
                if domain_id == SAMPLED:
                    record["raw_log"] = {"sample_percent": PERCENT}
                broken = json.loads(json.dumps(record))
                broken["cache"]["enabled"] = False
                # Nothing listens on this port: the origin connection fails and the cell answers 502.
                broken["origin"].update({"port": 81, "connect_timeout_ms": 300})
                hosts[f"{name}.test"] = record
                hosts[f"broken.{name}.test"] = broken
            runtime = tmp / "runtime.json"
            runtime.write_text(json.dumps({"schema_version": 1, "sequence": 1, "generation_id": "e2e-sampled", "certificates": {}, "hosts": hosts}))
            runtime.chmod(0o644)
            # The production configuration plus one access log that writes every request.
            config = (ROOT / "docker/nginx/openresty.conf").read_text()
            marker = "edge_json if=$cdn_log_line;\n"
            assert config.count(marker) == 1
            config_file = tmp / "nginx.conf"
            config_file.write_text(config.replace(marker, marker + "    access_log /var/cache/nginx/full.log edge_json;\n"))
            config_file.chmod(0o644)
            run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=full.test",
                "-keyout", str(tmp / "tls.key"), "-out", str(tmp / "tls.crt"))
            for item in (tmp / "tls.key", tmp / "tls.crt"):
                item.chmod(0o644)
            run("docker", "run", "-d", "--name", names["cell"], "--network", network, "--add-host", f"vector:{vector_ip}",
                "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", f"EDGE_STATUS_TOKEN={TOKEN}", "-e", f"EDGE_CELL_NAME={CELL}",
                "-v", f"{config_file}:/usr/local/openresty/nginx/conf/nginx.conf:ro",
                "-v", f"{runtime}:/var/lib/cdnfoundry/runtime/active.json:ro",
                "-v", f"{tmp / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{tmp / 'tls.key'}:/run/edge/tls.key:ro",
                "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=128m,mode=0777", options.edge_image)
            time.sleep(6)
            targets = [address(names["cell"], "IPAddress"), f"[{address(names['cell'], 'GlobalIPv6Address')}]"]
            assert targets[1] != "[]", "the cell has no IPv6 address on the test network"
            sent = 0

            def traffic(phase: str, rounds: int = 1) -> None:
                nonlocal sent
                lines = []
                for attempt in range(rounds):
                    for target in targets:
                        for name in ("full", "sampled"):
                            curl = f"curl -s -o /dev/null -w '%{{http_code}}\\n' -A phase-{phase} -H 'Host: {name}.test'"
                            base = f"http://{target}:8080"
                            lines += [f"{curl} {base}/"] * HITS
                            lines += [f"{curl} '{base}/?n={phase}-{attempt}-{i}'" for i in range(MISSES)]
                            lines += [f"{curl} {base}/missing-{phase}-{i}" for i in range(MISSING)]
                            lines += [f"curl -s -o /dev/null -w '%{{http_code}}\\n' -A phase-{phase} -H 'Host: broken.{name}.test' {base}/"] * BROKEN
                            lines += [f"{curl} -X DELETE {base}/"] * BLOCKED
                out = run("docker", "run", "--rm", "--network", network, "--entrypoint", "sh", CURL, "-c", "\n".join(lines), timeout=300).stdout.split()
                assert len(out) == len(lines) and "000" not in out, collections.Counter(out)
                sent += len(out)

            def reload() -> None:
                run("docker", "exec", names["cell"], "/usr/local/openresty/bin/openresty", "-s", "reload")

            # Everything up, with a reload while requests run and another right after the last one, before a flush.
            sender = threading.Thread(target=traffic, args=("a", 2))
            sender.start()
            time.sleep(1.5)
            reload()
            sender.join()
            reload()
            time.sleep(3)
            traffic("a2")
            time.sleep(5)
            run("docker", "stop", names["ch"])
            traffic("b")
            time.sleep(6)
            run("docker", "start", names["ch"])
            # Let the collector empty its buffer first. Delivery is at least once: a collector stopped while it is still
            # sending that backlog can send a batch a second time, which would count it twice.
            for _ in range(180):
                got = run("docker", "exec", names["ch"], "clickhouse-client", "-u", "cdnf", "--password", PASSWORDS["cdnf"], "-q",
                          f"SELECT sum(requests) FROM cdnf.edge_traffic_1m WHERE domain_id = {SAMPLED}", check=False).stdout.strip()
                if got.isdigit() and int(got) >= sent // 2:
                    break
                time.sleep(1)
            else:
                raise RuntimeError("the counts of the ClickHouse outage did not arrive")
            time.sleep(16)
            run("docker", "stop", names["vector"])
            traffic("c")
            reload()
            time.sleep(4)
            traffic("c2")
            time.sleep(6)
            run("docker", "start", names["vector"])
            for _ in range(60):
                if run("docker", "exec", names["vector"], "sh", "-c", "grep -q ':2328 ' /proc/net/udp", check=False).returncode == 0:
                    break
                time.sleep(1)

            # One client far over its limit: the cell writes a few lines a second for the refusals and counts the others.
            out = run("docker", "run", "--rm", "--network", network, CURL, "-s", "-Z", "--parallel-max", "50", "-A", "phase-flood", "-H", "Host: flood.test",
                      "-o", "/dev/null", "-w", "%{http_code}\\n", f"http://{targets[0]}:8080/?n=[1-{FLOOD_REQUESTS}]", timeout=300).stdout.split()
            assert len(out) == FLOOD_REQUESTS and "000" not in out, collections.Counter(out)
            sent += len(out)
            time.sleep(3)

            log = [json.loads(line) for line in run("docker", "exec", names["cell"], "cat", "/var/cache/nginx/full.log").stdout.splitlines()]
            assert len(log) == sent, f"the full log holds {len(log)} requests, the client sent {sent}"

            def lost(line: dict) -> bool:
                return line["user_agent"].startswith("phase-c")

            def address_family(client: str) -> str:
                """Empty for a request refused before the cell worked out the client address."""
                return ("6" if ":" in client else "4") if client else ""

            def per_minute(lines: list[dict]) -> dict[tuple, list[int]]:
                totals: dict[tuple, list[int]] = collections.defaultdict(lambda: [0, 0, 0])
                for line in lines:
                    key = (line["occurred_at"][:16].replace("T", " "), str(line["status"]), line["cache_status"], address_family(line["client_ip"]))
                    totals[key][0] += 1
                    totals[key][1] += line["bytes_in"]
                    totals[key][2] += line["bytes_sent"]
                return dict(totals)

            def rollup(domain: int) -> dict[tuple, list[int]]:
                rows = clickhouse("SELECT formatDateTime(interval_start, '%Y-%m-%d %H:%i'), status, cache_status, ip_version, sum(requests), sum(bytes_in), sum(bytes_sent) "
                                  f"FROM cdnf.edge_traffic_1m WHERE domain_id = {domain} GROUP BY interval_start, status, cache_status, ip_version HAVING sum(requests) > 0")
                return {tuple(row[:4]): [int(value) for value in row[4:]] for row in rows}

            def stored() -> list[dict]:
                """What a domain that keeps every row is counted from. Vector delivers a row at least once: an insert that
                ClickHouse committed while it was stopping is sent again, and then counts twice, with sampling off as before."""
                sent_lines = {line["request_id"]: line for line in log if line["domain_id"] == FULL and not lost(line)}
                ids = collections.Counter(row[0] for row in clickhouse(f"SELECT request_id FROM cdnf.edge_events WHERE domain_id = {FULL} AND event_type = 'request'"))
                return list(sent_lines.values()) + [sent_lines[key] for key, count in ids.items() if key in sent_lines for _ in range(count - 1)]

            for _ in range(240):
                expected = {domain: per_minute([line for line in log if line["domain_id"] == domain]) for domain in (SAMPLED, FLOOD)} | {FULL: per_minute(stored())}
                actual = {domain: rollup(domain) for domain in expected}
                if actual == expected:
                    break
                time.sleep(1)
            for domain in expected:
                difference = {key: (expected[domain].get(key), actual[domain].get(key)) for key in set(expected[domain]) | set(actual[domain])
                              if expected[domain].get(key) != actual[domain].get(key)}
                assert not difference, f"domain {domain}: (full log, rollup) differ: {dict(list(difference.items())[:12])}"
            time.sleep(5)
            assert {domain: rollup(domain) for domain in expected} == expected, "a count arrived twice"
            print(f"client sent {sent} requests over IPv4 and IPv6; per-minute counts, request bytes and sent bytes equal the full log "
                  f"(sampled domain: {len(expected[SAMPLED])} minute groups over all of it; full domain: {len(expected[FULL])} groups, without the Vector outage)")

            for domain, lines in ((SAMPLED, [x for x in log if x["domain_id"] == SAMPLED]), (FULL, stored())):
                allowed = [x for x in lines if x["security_action"] == "allow"]
                blocked = len(lines) - len(allowed)
                totals = [len(lines), sum(x["bytes_in"] for x in lines), sum(x["bytes_sent"] for x in lines)]
                for table, out_column in (("edge_hourly", "bytes_out"), ("edge_traffic_hourly", "bytes_sent"), ("edge_traffic_daily", "bytes_sent"),
                                          ("edge_usage_5m", "bytes_sent"), ("edge_volume_1m", "bytes_sent"), ("edge_volume_hourly", "bytes_sent"), ("edge_daily", "bytes_out")):
                    value = [int(x) for x in clickhouse(f"SELECT sum(requests), sum(bytes_in), sum({out_column}) FROM cdnf.{table} WHERE domain_id = {domain}")[0]]
                    assert value == totals, f"{table}, domain {domain}: {value}, full log {totals}"
                usage = [int(x) for x in clickhouse(f"SELECT sum(requests), sum(bytes_in), sum(bytes_out), sum(cache_hits) FROM cdnf.edge_usage_hourly WHERE domain_id = {domain}")[0]]
                wanted = [len(allowed), sum(x["bytes_in"] for x in allowed), sum(x["bytes_sent"] for x in allowed), sum(x["cache_status"] == "HIT" for x in allowed)]
                assert usage == wanted and wanted[3] > 0, f"usage of domain {domain}: {usage}, full log {wanted}"
                for table, column in (("edge_hourly", "security_blocks"), ("edge_traffic_1m", "security_blocks")):
                    value = int(clickhouse(f"SELECT sum({column}) FROM cdnf.{table} WHERE domain_id = {domain}")[0][0])
                    assert value == blocked > 0, f"{table} blocks of domain {domain}: {value}, full log {blocked}"
                value = int(clickhouse(f"SELECT sum(requests) FROM cdnf.security_hourly WHERE domain_id = {domain} AND action = 'blocked'")[0][0])
                assert value == blocked, f"security_hourly of domain {domain}: {value}, full log {blocked}"
                value = int(clickhouse(f"SELECT sum(requests) FROM cdnf.refused_hourly WHERE domain_id = {domain}")[0][0])
                expected = blocked - sum(lost(x) for x in lines if x["security_action"] == "block")
                assert value == expected > 0, f"refused_hourly of domain {domain}: {value}, refused raw rows {expected}"
                print(f"domain {domain}: rollups {totals[0]} requests, {totals[2]} bytes; usage {usage[0]} allowed; {blocked} blocked")

            refused = sum(x["security_action"] == "block" or x["status"] in (429, 503) for x in log if x["domain_id"] == FLOOD)
            lines = int(clickhouse(f"SELECT count() FROM cdnf.edge_events WHERE domain_id = {FLOOD} AND event_type = 'request' AND security_action = 'block'")[0][0])
            blocks = int(clickhouse(f"SELECT sum(security_blocks) FROM cdnf.edge_traffic_1m WHERE domain_id = {FLOOD}")[0][0])
            assert blocks == refused > FLOOD_REQUESTS / 2, f"blocks {blocks}, refused in the full log {refused}"
            assert 0 < lines < refused / 2, f"{lines} raw rows for {refused} refused requests"
            print(f"flood: {refused} of {FLOOD_REQUESTS} requests refused and counted, {lines} raw rows")

            # Raw rows, of what was sent while Vector ran.
            up = {domain: [x for x in log if x["domain_id"] == domain and not lost(x)] for domain in (FULL, SAMPLED)}
            rows = {domain: clickhouse(f"SELECT user_agent, status, sample_weight, counted, security_action, request_id FROM cdnf.edge_events WHERE domain_id = {domain} AND event_type = 'request'") for domain in up}
            assert {row[5] for row in rows[FULL]} == {x["request_id"] for x in up[FULL]}, "the full domain lost a raw row"
            assert {(row[2], row[3]) for row in rows[FULL]} == {("1", "0")}
            sampled_ids = {row[5] for row in rows[SAMPLED]}
            kept_always = {x["request_id"] for x in up[SAMPLED] if x["status"] >= 400 or x["security_action"] != "allow"}
            plain = {x["request_id"] for x in up[SAMPLED]} - kept_always
            assert kept_always <= sampled_ids, f"{len(kept_always - sampled_ids)} errors or blocked requests have no row"
            share = len(sampled_ids & plain) / len(plain)
            assert PERCENT / 200 < share < PERCENT / 50, f"sampled share {share:.3f} of {len(plain)} plain requests"
            assert {row[2] for row in rows[SAMPLED] if row[5] in kept_always} == {"1"}
            assert {row[2] for row in rows[SAMPLED] if row[5] in plain} == {str(100 // PERCENT)}
            assert {row[3] for row in rows[SAMPLED]} == {"1"}
            print(f"raw rows: full domain {len(rows[FULL])} of {len(up[FULL])}; sampled domain all {len(kept_always)} errors and blocked, "
                  f"{len(sampled_ids & plain)} of {len(plain)} others ({share:.1%})")
            percentiles = clickhouse(f"SELECT sum(total) FROM (SELECT sumIf(requests, protocol != '') AS total FROM cdnf.edge_traffic_hourly WHERE domain_id = {SAMPLED})")
            assert int(percentiles[0][0]) == sum(x["domain_id"] == SAMPLED for x in log)

            run(*COMPOSE, "run", "-d", "--no-deps", "--name", names["control"], "--entrypoint", "sleep", "core", "900")
            run("docker", "network", "connect", network, names["control"])
            code = CONTROL % {"domain": SAMPLED, "percent": PERCENT}
            result = run("docker", "exec", "-e", "CLICKHOUSE_URL=http://clickhouse:8123", "-e", "CLICKHOUSE_USER=cdnf_reader",
                         "-e", f"CLICKHOUSE_PASSWORD={PASSWORDS['cdnf_reader']}", names["control"], "php", "artisan", "tinker", "--execute", code, check=False, timeout=600)
            assert result.returncode == 0, (result.stdout[-3000:], result.stderr[-3000:])
            answers = {line.split(" ", 1)[0]: json.loads(line.split(" ", 1)[1]) for line in result.stdout.splitlines() if line.split(" ", 1)[0] in ("SUMMARY", "LOGS", "ESTIMATE")}
            assert set(answers) == {"SUMMARY", "LOGS", "ESTIMATE"}, result.stdout[-3000:]
            summary, logs, estimate = answers["SUMMARY"], answers["LOGS"], answers["ESTIMATE"]
            total = sum(x["domain_id"] == SAMPLED for x in log)
            assert int(summary["requests"]) == total, f"analytics summary {summary['requests']}, full log {total}"
            assert logs["export"] == len(rows[SAMPLED]), (logs, len(rows[SAMPLED]))
            # Estimates from weighted rows cover the traffic sent while Vector ran; they are near it, not equal to it.
            for name in ("chart", "examined", "overall"):
                value = logs[name] if name == "chart" else estimate[name]
                assert 0.6 * len(up[SAMPLED]) < int(value) < 1.4 * len(up[SAMPLED]), f"{name} estimates {value} of {len(up[SAMPLED])}"
            print(f"analytics summary {summary['requests']} of {total}; {logs['export']} exported rows; weighted estimate {estimate['examined']} of {len(up[SAMPLED])}; {json.dumps(estimate)}")
    finally:
        run("docker", "rm", "-fv", *names.values(), check=False)
        run("docker", "network", "rm", network, check=False)
    print("e2e sampled rows parity passed")


if __name__ == "__main__":
    main()
