#!/usr/bin/env python3
"""Qualify trace export from a real edge cell to a real OpenTelemetry Collector, with disposable containers only.

A cell, the production Vector pipeline, ClickHouse with the platform schema, an origin server that records the headers it
receives, the control-plane push job, and the Collector run on their own dual-stack network. The run proves that the origin
receives the edge's traceparent over IPv4 and IPv6, that a visitor's own header passes only for a domain that trusts it and
stays unchanged for a domain that does not trace, that the span the origin was told about is the one the Collector receives,
and that the log record of a traced request carries its trace id.

    python3 tests/e2e/otlp_traces.py --edge-image IMAGE [--core-image IMAGE] [--measure] [--baseline REVISION]

--measure also prints the cell CPU per request with tracing off and on and the stored bytes per traced request. With
--baseline, the cell files of that revision are measured as well, which is the cost of the feature while it is off. These are
local comparisons on a shared host, not the benchmark gate.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import itertools
import json
import pathlib
import random
import secrets
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
import managed_waf  # noqa: E402  (the cell runtime host fixture)
import otlp_export as otlp  # noqa: E402

VECTOR = "timberio/vector:0.58.0-debian@sha256:1c1ea358c617ea0b23003d5af87f7a678b30f8f7096437e680380c47fc13d2d9"
PYTHON = "python:3.13-alpine@sha256:399babc8b49529dabfd9c922f2b5eea81d611e4512e3ed250d75bd2e7683f4b0"
CURL = "curlimages/curl:8.16.0"
TOKEN = "otlp-trace-token"
DOMAIN_ID = 90
VISITOR_TRACE, VISITOR_SPAN = "a" * 32, "b" * 16
# The cell files a build without the feature would hold, and where the image keeps them.
CELL_FILES = {"docker/openresty/runtime.lua": "/etc/cdnfoundry/runtime.lua", "docker/nginx/edge-runtime.conf": "/etc/nginx/conf.d/default.conf",
              "docker/nginx/openresty.conf": "/usr/local/openresty/nginx/conf/nginx.conf", "docker/nginx/cache-upstream.conf": "/etc/nginx/cache-upstream.conf",
              "docker/nginx/origin-proxy.conf": "/etc/nginx/origin-proxy.conf"}

ORIGIN = r'''
import collections, json, socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
seen = collections.deque(maxlen=200)
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True  # headers and body are two writes; without this each answer waits 40 ms for a delayed ACK
    def log_message(self, *args): pass
    def do_GET(self):
        if self.path == "/seen":
            body = json.dumps(list(seen)).encode()
        else:
            seen.append({"path": self.path, "traceparent": self.headers.get("traceparent"), "tracestate": self.headers.get("tracestate"), "marker": self.headers.get("X-CDN-Trace")})
            body = b"ok"
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
class Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()
Server(("::", 80), Handler).serve_forever()
'''


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--edge-image", required=True)
    parser.add_argument("--core-image")
    parser.add_argument("--measure", action="store_true")
    parser.add_argument("--baseline")
    options = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("stopped"))  # a stopped run still removes its containers
    run, step, clickhouse, wait_for = otlp.run, otlp.step, otlp.clickhouse, otlp.wait_for
    name = lambda part: f"{otlp.RUN}-{part}"
    third = secrets.randbelow(200) + 20
    directory = pathlib.Path(tempfile.mkdtemp(prefix=f"{otlp.RUN}-"))
    directory.chmod(0o755)
    (directory / "out").mkdir()
    (directory / "out").chmod(0o777)

    def address(part: str, family: str = "4") -> str:
        network = json.loads(run("docker", "inspect", name(part)))[0]["NetworkSettings"]["Networks"][otlp.RUN]
        return network["IPAddress" if family == "4" else "GlobalIPv6Address"]

    def curl(*args: str) -> str:
        return run("docker", "run", "--rm", "--network", otlp.RUN, "--memory", "128m", "--cpus", "2", CURL, "-s", *args)

    def start_cell(runtime: pathlib.Path, files: list[str]) -> None:
        run("docker", "rm", "-f", name("cell"), check=False)
        run("docker", "run", "-d", "--name", name("cell"), "--network", otlp.RUN, "--network-alias", "cell", "--memory", "768m", "--cpus", "2",
            "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", "EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS=172.16.0.0/12", "-e", f"EDGE_STATUS_TOKEN={TOKEN}", "-e", "EDGE_CELL_NAME=cell-otlp",
            "-v", f"{runtime}:/var/lib/cdnfoundry/runtime/active.json:ro", "-v", f"{directory / 'runtime.stamp'}:/var/lib/cdnfoundry/runtime/active.stamp:ro", "-v", f"{directory / 'cert.pem'}:/run/edge/tls.crt:ro",
            "-v", f"{directory / 'key.pem'}:/run/edge/tls.key:ro", "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", *files, options.edge_image)
        wait_for(lambda: subprocess.run(["docker", "exec", name("cell"), "wget", "-qO-", "http://127.0.0.1:8080/healthz"], capture_output=True, stdin=subprocess.DEVNULL).returncode == 0, "the cell", 30)
        time.sleep(3)

    def cell_cpu() -> int:
        stat = run("docker", "exec", name("cell"), "cat", "/sys/fs/cgroup/cpu.stat")
        return int(dict(line.split() for line in stat.splitlines())["usage_usec"])

    clients = itertools.count(1)

    def cpu_per_request(hostname: str, count: int) -> float:
        # A cell's fixed rate limit holds one client address to 100 requests a second with a burst of 200. The load therefore
        # arrives on the PROXY protocol listener, as from the gateway, with a new client address for every 200 requests. It
        # connects over IPv4 because the cell trusts a PROXY header only from the IPv4 range above; over IPv6 the header is
        # ignored and every request counts against the one load container.
        addresses = [f"10.{(n >> 16) & 255}.{(n >> 8) & 255}.{n & 255}" for n in (next(clients) for _ in range(count // 200))]
        script = ("printf '%s\\n' " + " ".join(addresses) + " | xargs -P 4 -I CLIENT curl -4 -s -o /dev/null -w '%{http_code}\\n' --haproxy-clientip CLIENT "
                  f"-H 'Host: {hostname}' 'http://cell:8081/m#[1-200]'")
        before = cell_cpu()
        codes = run("docker", "run", "--rm", "--network", otlp.RUN, "--memory", "256m", "--cpus", "2", "--entrypoint", "sh", CURL, "-c", script).split()
        used = cell_cpu() - before
        if len(codes) != count or set(codes) != {"200"}:
            time.sleep(5)
            why = clickhouse("SELECT status, security_reason, count() FROM cdnf.edge_events WHERE hostname = '" + hostname + "' AND status != 200 GROUP BY status, security_reason", check=False)
            raise AssertionError((hostname, {code: codes.count(code) for code in set(codes)}, why))
        return used / count

    try:
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(directory / "key.pem"), "-out", str(directory / "cert.pem"), "-days", "1",
            "-subj", "/CN=cdnf-collector", "-addext", "subjectAltName=DNS:cdnf-collector")
        (directory / "key.pem").chmod(0o644)
        (directory / "collector.yaml").write_text(otlp.COLLECTOR_CONFIG)
        (directory / "step.php").write_text(otlp.STEP)
        (directory / "origin.py").write_text(ORIGIN)
        # The cell trusts 172.16.0.0/12, and Docker hands out whole /16 ranges of it to other networks, so try each until one is free.
        for second in random.sample(range(16, 32), 16):
            created = subprocess.run(["docker", "network", "create", "--ipv6", "--subnet", f"172.{second}.{third}.0/24",
                                      "--subnet", f"fd00:cdf:{secrets.token_hex(2)}::/64", otlp.RUN], capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if created.returncode == 0:
                break
        else:
            raise RuntimeError(f"no free range for the test network: {created.stderr[-500:]}")
        run("docker", "run", "-d", "--name", name("clickhouse"), "--network", otlp.RUN, "--network-alias", "clickhouse", "--memory", "1g", "--cpus", "2",
            "-e", "CLICKHOUSE_DB=cdnf", "-e", "CLICKHOUSE_USER=cdnf", "-e", "CLICKHOUSE_PASSWORD=cdnf-dev-only", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1",
            "-e", "GRAFANA_CLICKHOUSE_PASSWORD=cdnf-grafana-dev-only", "-e", "CLICKHOUSE_INGEST_PASSWORD=cdnf-ingest-dev-only",
            "-e", "CLICKHOUSE_READER_PASSWORD=cdnf-reader-dev-only", "-e", "CLICKHOUSE_ZONES_PASSWORD=cdnf-zones-dev-only",
            "-v", f"{ROOT}/docker/clickhouse/init.sql:/docker-entrypoint-initdb.d/10-init.sql:ro",
            "-v", f"{ROOT}/docker/clickhouse/users.d/telemetry.xml:/etc/clickhouse-server/users.d/telemetry.xml:ro", otlp.CLICKHOUSE)
        wait_for(lambda: clickhouse("EXISTS TABLE cdnf.edge_volume_1m", check=False) == "1", "ClickHouse")
        run("docker", "run", "-d", "--name", name("vector"), "--network", otlp.RUN, "--network-alias", "vector", "--memory", "512m", "--cpus", "1",
            "-e", "CDNF_TELEMETRY_EDGE_ID=e2e-otlp-edge", "-e", "CDNF_TELEMETRY_POP=e2e-pop", "-e", "CDNF_TELEMETRY_REGION=e2e-region",
            "-e", "CLICKHOUSE_ENDPOINT=http://clickhouse:8123", "-e", "CLICKHOUSE_USER=cdnf_ingest", "-e", "CLICKHOUSE_PASSWORD=cdnf-ingest-dev-only",
            "-e", f"EDGE_STATUS_TOKEN={TOKEN}", "-e", "VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true",
            "--tmpfs", "/vector-data-dir", "-v", f"{ROOT}/docker/vector/vector.yaml:/etc/vector/vector.yaml:ro", VECTOR)
        run("docker", "run", "-d", "--name", name("origin"), "--network", otlp.RUN, "--network-alias", "origin", "--memory", "128m", "--cpus", "1",
            "-v", f"{directory}:/srv:ro", PYTHON, "python", "/srv/origin.py")
        run("docker", "run", "-d", "--name", name("collector"), "--network", otlp.RUN, "--network-alias", "cdnf-collector", "--memory", "256m", "--cpus", "1",
            "-v", f"{directory}:/srv:ro", "-v", f"{directory}/out:/out", otlp.COLLECTOR, "--config=/srv/collector.yaml")

        def host(tracing: dict | None, origin: str, cached: bool = False, raw: int | None = None) -> dict:
            value = managed_waf.host("off", False, 0, origin)
            value["domain"] = "otlp.test"
            value["security"]["limits"].update({"requests_per_second": 100000, "request_burst": 100000})
            value["origin"]["private_allowlist"] = ["172.16.0.0/12", "fd00::/8"]
            if cached:
                value["cache"] = {"enabled": True, "edge_ttl_seconds": 600, "browser_ttl_seconds": 0, "maximum_object_bytes": 1048576, "respect_origin_headers": False,
                                  "include_query_string": True, "ignore_cookie_names": [], "stale_if_error_seconds": 0, "stale_while_revalidate_seconds": 0,
                                  "status_ttl_seconds": {"200": 600}, "epoch": 1}
            if tracing is not None:
                value["tracing"] = tracing
            if raw is not None:
                value["raw_log"] = {"sample_percent": raw}
            return value

        traced = {"sample_percent": 100, "trust_visitor": False}
        origin4, origin6 = address("origin"), address("origin", "6")
        assert origin6, "the origin has no IPv6 address"
        hosts = {"traced.test": host(traced, origin4), "six.test": host(traced, origin6), "trusted.test": host({"sample_percent": 100, "trust_visitor": True}, origin4),
                 "plain.test": host(None, origin4), "cached.test": host(traced, origin4, cached=True), "sampled.test": host(traced, origin4, raw=50),
                 "bench-off.test": host(None, origin4, cached=True), "bench-on.test": host(traced, origin4, cached=True),
                 "miss-off.test": host(None, origin4), "miss-on.test": host(traced, origin4)}
        runtime = directory / "runtime.json"
        runtime.write_text(json.dumps({"schema_version": 1, "sequence": 1, "generation_id": "e2e-otlp", "certificates": {}, "hosts": hosts}))
        runtime.chmod(0o644)
        # The agent writes this stamp beside the file. Without it a cell decodes the whole state again every second.
        (directory / "runtime.stamp").write_text(hashlib.sha256(runtime.read_bytes()).hexdigest())
        (directory / "runtime.stamp").chmod(0o644)
        start_cell(runtime, [])
        cell4, cell6 = address("cell"), address("cell", "6")

        visitor = ["-H", f"traceparent: 00-{VISITOR_TRACE}-{VISITOR_SPAN}-01", "-H", "tracestate: vendor=1", "-H", "X-CDN-Trace: 1"]

        def request(hostname: str, path: str, target: str = "", extra: list[str] | None = None) -> str:
            base = f"http://{target or cell4}:8080" if ":" not in target else f"http://[{target}]:8080"
            return curl("-g", "-D", "-", "-o", "/dev/null", "-H", f"Host: {hostname}", *(extra if extra is not None else visitor), base + path).lower()

        answers = [request("traced.test", "/traced"), request("six.test", "/six", cell6), request("trusted.test", "/trusted"), request("plain.test", "/plain"),
                   request("cached.test", "/cached"), request("cached.test", "/cached")]
        for _ in range(20):
            request("sampled.test", "/sampled")
        for answer in answers:
            assert answer.startswith("http/1.1 200"), answer
            assert "x-cdnf-origin-connect" not in answer and "traceparent" not in answer, "an internal header reached the visitor"
        seen = {item["path"]: item for item in json.loads(curl(f"http://{origin4}/seen"))}
        for path in ("/traced", "/six", "/cached"):
            parts = seen[path]["traceparent"].split("-")
            assert parts[0] == "00" and len(parts[1]) == 32 and len(parts[2]) == 16 and parts[3] == "01" and parts[1] != VISITOR_TRACE, seen[path]
            assert seen[path]["tracestate"] is None, seen[path]
        assert seen["/trusted"]["traceparent"].startswith(f"00-{VISITOR_TRACE}-") and VISITOR_SPAN not in seen["/trusted"]["traceparent"] and seen["/trusted"]["tracestate"] == "vendor=1", seen["/trusted"]
        assert seen["/plain"]["traceparent"] == f"00-{VISITOR_TRACE}-{VISITOR_SPAN}-01" and seen["/plain"]["tracestate"] == "vendor=1", seen["/plain"]
        assert all(item["marker"] is None for item in seen.values()), "the internal marker reached the origin"

        def rows() -> list[dict]:
            out = clickhouse("SELECT path, trace_id, parent_span_id, trace_start_ms, request_time_ms, origin_connect_ms, request_id, sample_weight, cache_status FROM cdnf.edge_events "
                             "WHERE event_type = 'request' AND path != '/seen' ORDER BY occurred_at FORMAT JSONEachRow", check=False)
            return [json.loads(line) for line in out.splitlines()]

        stored = wait_for(lambda: (lambda all_rows: all_rows if {"/traced", "/six", "/trusted", "/plain", "/cached"} <= {r["path"] for r in all_rows}
                          and sum(r["path"] == "/cached" for r in all_rows) == 2 else None)(rows()), "the rows", 60)
        time.sleep(5)
        stored = rows()
        hit_rows = [row for row in stored if row["cache_status"] == "HIT"]
        assert hit_rows and all(row["origin_connect_ms"] is None for row in hit_rows), f"a cache hit reports the origin connection of the request that filled it: {hit_rows}"
        by_path = {row["path"]: row for row in stored if row["cache_status"] != "HIT"}
        for path in ("/traced", "/six", "/cached"):
            row = by_path[path]
            assert row["trace_id"] == seen[path]["traceparent"].split("-")[1] and row["parent_span_id"] == "" and int(row["trace_start_ms"]) > 0, row
        assert by_path["/trusted"]["trace_id"] == VISITOR_TRACE and by_path["/trusted"]["parent_span_id"] == VISITOR_SPAN
        assert by_path["/plain"]["trace_id"] == "" and by_path["/plain"]["origin_connect_ms"] is None
        assert by_path["/traced"]["origin_connect_ms"] is not None and by_path["/six"]["origin_connect_ms"] is not None, by_path["/traced"]
        sampled = [row for row in stored if row["path"] == "/sampled"]
        assert 0 < len(sampled) < 20 and all(row["trace_id"] and row["sample_weight"] == 2 for row in sampled), f"tracing added rows beyond the raw sample: {sampled}"

        run("docker", "run", "-d", "--name", name("core"), "--network", otlp.RUN, "--memory", "512m", "--cpus", "2", "--user", "0:0", "--entrypoint", "sleep",
            *([] if options.core_image else ["-v", f"{ROOT}/core:/app:ro", "-v", f"{otlp.VENDOR}:/app/vendor:ro", "-v", f"{ROOT}/VERSION:/VERSION:ro", "--tmpfs", "/app/bootstrap/cache:size=16m"]),
            "-v", f"{directory}:/srv:ro", "--tmpfs", "/tmp:size=64m", "--tmpfs", "/app/storage:size=64m",
            "-e", "APP_ENV=testing", "-e", "APP_KEY=base64:" + base64.b64encode(secrets.token_bytes(32)).decode(), "-e", "APP_CONFIG_CACHE=/tmp/config.php",
            "-e", "DB_CONNECTION=sqlite", "-e", "DB_DATABASE=/tmp/otlp.sqlite", "-e", "CACHE_STORE=array", "-e", "QUEUE_CONNECTION=sync", "-e", "LOG_CHANNEL=stderr",
            "-e", "OBJECT_STORE_ENABLED=false", "-e", "LOG_PUSH_TEST_CA_FILE=/srv/cert.pem",
            "-e", "CLICKHOUSE_URL=http://clickhouse:8123", "-e", "CLICKHOUSE_DATABASE=cdnf", "-e", "CLICKHOUSE_USER=cdnf_reader", "-e", "CLICKHOUSE_PASSWORD=cdnf-reader-dev-only",
            options.core_image or otlp.DEVELOPMENT_CORE, "600")
        run("docker", "exec", name("core"), "sh", "-c", "mkdir -p /app/storage/framework/views /app/storage/framework/cache /app/storage/logs && touch /tmp/otlp.sqlite")
        collector = address("collector")
        # The collector's name resolves to both of its private addresses, and every one of them has to be allowed.
        state = step("setup", {"collector": collector, "collector6": address("collector", "6"), "domain_id": DOMAIN_ID, "destination": {"kind": "otlp", "name": "traces", "signal": "traces", "sample_percent": 100,
                     "url": "https://cdnf-collector:4318", "headers": [{"name": "X-Api-Key", "value": otlp.API_KEY}]}})
        # The destination starts at its creation; move it back so that it reads the requests sent above.
        run("docker", "exec", name("core"), "php", "-r", "$d=new PDO('sqlite:/tmp/otlp.sqlite');$d->exec(\"update log_push_destinations set created_at=datetime('now','-10 minutes')\");")
        assert step("test", state)["status"] == "succeeded"
        time.sleep(6)
        result = step("push", state)
        traced_rows = [row for row in stored if row["trace_id"]]
        assert result["rows_pushed"] == len(traced_rows) and result["rejected_rows"] == 0, (result, len(traced_rows))

        def spans() -> list[dict]:
            return [span for span in otlp.received(directory, "resourceSpans", "scopeSpans") if otlp.attributes(span).get("url.path") != "/cdnfoundry-log-push-test"]

        received = wait_for(lambda: (lambda all_spans: all_spans if len([s for s in all_spans if s["kind"] == 2]) >= len(traced_rows) else None)(spans()), "the spans", 20)
        for path, header in ((path, seen[path]["traceparent"]) for path in ("/traced", "/six", "/trusted", "/cached")):
            _, trace_id, origin_span, _ = header.split("-")
            root = next(s for s in received if s["kind"] == 2 and otlp.attributes(s)["url.path"] == path and s["traceId"].lower() == trace_id and otlp.attributes(s)["cdnfoundry.cache_status"] != "HIT")
            origin = next(s for s in received if s["name"] == "origin" and s["spanId"].lower() == origin_span)
            assert origin["traceId"].lower() == trace_id and origin["kind"] == 3, origin
            assert int(root["startTimeUnixNano"]) <= int(origin["startTimeUnixNano"]) <= int(origin["endTimeUnixNano"]) <= int(root["endTimeUnixNano"]), (root, origin)
            assert otlp.attributes(root)["received.api_key"] == otlp.API_KEY
            if path == "/trusted":
                assert root["parentSpanId"].lower() == VISITOR_SPAN, root
        assert {"origin.connect", "origin.response", "cache"} <= {s["name"] for s in received}
        hits = [s for s in received if s["kind"] == 2 and otlp.attributes(s).get("cdnfoundry.cache_status") == "HIT"]
        assert len(hits) == 1 and not any(s["name"] == "origin" and s["traceId"] == hits[0]["traceId"] for s in received), "a cache hit has no origin span"

        # The log record of a traced request carries the trace id and the id of its root span.
        logs = step("add", {"domain": state["domain"], "destination": {"kind": "otlp", "name": "logs", "datasets": ["http_requests"], "url": "https://cdnf-collector:4318"}})
        step("push", logs)
        records = wait_for(lambda: otlp.received(directory, "resourceLogs", "scopeLogs"), "the log records", 20)
        by_log = {otlp.attributes(r).get("path"): r for r in records}
        roots = {s["spanId"].lower(): s["traceId"].lower() for s in received if s["kind"] == 2}
        assert roots[by_log["/traced"]["spanId"].lower()] == by_log["/traced"]["traceId"].lower() == by_path["/traced"]["trace_id"], by_log["/traced"]
        assert "traceId" not in by_log["/plain"] or not by_log["/plain"]["traceId"]
        print("OTLP trace qualification passed")

        if options.measure:
            measure(options, run, clickhouse, start_cell, cpu_per_request, runtime, directory)
    except BaseException:
        for part in ("vector", "cell", "collector"):
            tail = subprocess.run(["docker", "logs", "--tail", "15", name(part)], capture_output=True, text=True, stdin=subprocess.DEVNULL)
            print(f"-- last lines of {part}\n{(tail.stdout + tail.stderr)[-3000:]}", file=sys.stderr)
        raise
    finally:
        for part in ("core", "collector", "origin", "cell", "vector", "clickhouse"):
            run("docker", "rm", "-f", "-v", name(part), check=False)
        run("docker", "network", "rm", otlp.RUN, check=False)
        shutil.rmtree(directory, ignore_errors=True)


def measure(options, run, clickhouse, start_cell, cpu_per_request, runtime: pathlib.Path, directory: pathlib.Path) -> None:
    run("docker", "stop", "-t", "2", f"{otlp.RUN}-collector", check=False)
    baseline_files: list[str] = []
    if options.baseline:
        for source, target in CELL_FILES.items():
            path = directory / ("baseline-" + pathlib.Path(source).name)
            path.write_text(run("git", "show", f"{options.baseline}:{source}") + "\n")
            path.chmod(0o644)
            baseline_files += ["-v", f"{path}:{target}:ro"]
    cases = ["bench-off.test", "bench-on.test", "miss-off.test", "miss-on.test"]
    results: dict[str, list[float]] = {}
    for round_number in range(3):
        builds = [("feature", [])] + ([("baseline", baseline_files)] if options.baseline else [])
        for build, files in builds if round_number % 2 == 0 else builds[::-1]:
            start_cell(runtime, files)
            for hostname in cases:
                if build == "baseline" and "-on" in hostname:
                    continue
                count = 10000 if hostname.startswith("bench") else 4000
                cpu_per_request(hostname, 600)
                for _ in range(3):
                    results.setdefault(f"{build} {hostname}", []).append(cpu_per_request(hostname, count))
    print("cell CPU microseconds per request, median of 9 (lowest to highest), and every sample:")
    for case, values in sorted(results.items()):
        print(f"  {case:28} {statistics.median(values):7.2f}  ({min(values):.2f} to {max(values):.2f})  {' '.join(f'{value:.1f}' for value in values)}")

    # Stored bytes: the worst case, where every traced request has a visitor parent, against rows that are not traced.
    for traced, label in ((True, "traced"), (False, "untraced")):
        clickhouse("CREATE OR REPLACE TABLE cdnf.trace_cost AS cdnf.edge_events")
        values = ("lower(hex(randomString(16))), lower(hex(randomString(8))), toUnixTimestamp64Milli(now64(3)) - number * 7, rand() % 200" if traced else "'', '', 0, NULL")
        clickhouse("INSERT INTO cdnf.trace_cost (occurred_at, domain_id, request_id, trace_id, parent_span_id, trace_start_ms, origin_connect_ms) "
                   f"SELECT now64(3) - number / 100, 90, lower(hex(randomString(16))), {values} FROM numbers(500000)")
        clickhouse("OPTIMIZE TABLE cdnf.trace_cost FINAL")
        columns = clickhouse("SELECT name, data_compressed_bytes / 500000 FROM system.columns WHERE database = 'cdnf' AND table = 'trace_cost' "
                             "AND name IN ('trace_id', 'parent_span_id', 'trace_start_ms', 'origin_connect_ms') ORDER BY name")
        total = sum(float(line.split("\t")[1]) for line in columns.splitlines())
        print(f"stored bytes per {label} request, compressed: {total:.2f}  [{' '.join(columns.split())}]")


if __name__ == "__main__":
    main()
