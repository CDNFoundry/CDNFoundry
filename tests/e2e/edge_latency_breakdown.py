#!/usr/bin/env python3
"""Real-cell qualification of the edge time to first byte and the origin timings behind the response time panel.

A cell built from this checkout serves one cached domain whose origin delays its response headers and then its body by known
amounts. Cached and uncached requests then give, from the cell's own access log, the edge time to first byte, the origin first
byte, and the origin response time. At the median the origin response and the edge first byte must be within five milliseconds
of what the origin was told to wait, and the edge first byte within five milliseconds of what a client outside the cell saw. A
cache HIT must have no origin timings, and the first byte must never be missing or above the total request time.

Origin connect is not injected here: a delay in opening a connection needs network shaping the disposable network does not offer,
so its definition is checked on the ClickHouse side (tests/e2e/response_time_breakdown.py).

Run from the repository root with the development network up:  python3 tests/e2e/edge_latency_breakdown.py
"""

import http.client
import json
import os
import pathlib
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from managed_waf import NETWORK, host, run  # noqa: E402
from rate_limit_isolation import address  # noqa: E402

IMAGE = "cdnfoundry/edge-runtime:e2e-latency"
CELL = "cdnf-e2e-edge-latency"
ORIGIN = "cdnf-e2e-edge-latency-origin"
HOSTNAME = "latency.e2e.test"
HEADER_DELAY_MS = 120
BODY_DELAY_MS = 80
TOLERANCE_MS = 5
SAMPLES = 25

ORIGIN_CONFIG = f"""
daemon off;
error_log stderr warn;
pid /tmp/o/nginx.pid;
events {{ worker_connections 64; }}
http {{
    access_log off;
    client_body_temp_path /tmp/o/body;
    proxy_temp_path /tmp/o/proxy;
    fastcgi_temp_path /tmp/o/fastcgi;
    uwsgi_temp_path /tmp/o/uwsgi;
    scgi_temp_path /tmp/o/scgi;
    server {{
        listen 80;
        location / {{
            content_by_lua_block {{
                ngx.sleep({HEADER_DELAY_MS / 1000})
                ngx.header["Content-Type"] = "text/plain"
                ngx.header["Content-Length"] = "2048"
                ngx.send_headers()
                ngx.flush(true)
                ngx.sleep({BODY_DELAY_MS / 1000})
                ngx.print(string.rep("x", 2048))
            }}
        }}
    }}
}}
"""


CLIENT_FIRST_BYTE_MS: dict[str, float] = {}


def get(ip: str, path: str) -> int:
    """One request; the milliseconds until its response headers arrived are kept, as an outside check on the cell's own reading."""
    connection = http.client.HTTPConnection(ip, 8080, timeout=15)
    started = time.monotonic()
    connection.request("GET", path, headers={"Host": HOSTNAME})
    response = connection.getresponse()
    CLIENT_FIRST_BYTE_MS[path] = CLIENT_FIRST_BYTE_MS.get(path, 0.0) + (time.monotonic() - started) * 1000
    response.read()
    connection.close()
    return response.status


def median(values: list[float]) -> float:
    return statistics.median(values)


def main() -> None:
    run("docker", "rm", "-f", CELL, ORIGIN, check=False)
    run("docker", "build", "-q", "-f", "docker/openresty/Dockerfile", "-t", IMAGE, ".")
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-latency-") as directory:
        temporary = pathlib.Path(directory)
        temporary.chmod(0o755)
        (temporary / "origin.conf").write_text(ORIGIN_CONFIG)
        (temporary / "origin.conf").chmod(0o644)
        try:
            run("docker", "run", "-d", "--name", ORIGIN, "--network", NETWORK, "--entrypoint", "sh",
                "-v", f"{temporary / 'origin.conf'}:/conf/origin.conf:ro", "--tmpfs", "/tmp/o:rw,mode=0777", IMAGE,
                "-c", "mkdir -p /tmp/o/body /tmp/o/proxy /tmp/o/fastcgi /tmp/o/uwsgi /tmp/o/scgi && exec openresty -p /tmp/o -c /conf/origin.conf")
            origin_ip = address(ORIGIN)
            config = host("off", False, 0, origin_ip)
            config["domain"], config["domain_id"] = HOSTNAME, 777
            config["security"]["limits"].update({"requests_per_second": 100000, "request_burst": 100000})
            config["cache"] = {"enabled": True, "edge_ttl_seconds": 3600, "browser_ttl_seconds": 300, "maximum_object_bytes": 1048576,
                               "respect_origin_headers": False, "include_query_string": True, "ignore_cookie_names": [],
                               "stale_if_error_seconds": 60, "epoch": 1, "development_mode_until": None}
            config["origin"].update({"response_timeout_ms": 5000, "host_header": HOSTNAME})
            runtime = temporary / "runtime.json"
            runtime.write_text(json.dumps({"schema_version": 1, "sequence": 1, "generation_id": "e2e-latency-1", "certificates": {}, "hosts": {HOSTNAME: config}}))
            runtime.chmod(0o644)
            run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", f"/CN={HOSTNAME}",
                "-keyout", str(temporary / "tls.key"), "-out", str(temporary / "tls.crt"))
            for item in (temporary / "tls.key", temporary / "tls.crt"):
                item.chmod(0o644)
            run("docker", "run", "-d", "--name", CELL, "--network", NETWORK,
                "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", "EDGE_STATUS_TOKEN=e2e",
                "-e", "EDGE_ACCESS_LOG_STDOUT=true",
                "-v", f"{runtime}:/var/lib/cdnfoundry/runtime/active.json:ro",
                "-v", f"{temporary / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{temporary / 'tls.key'}:/run/edge/tls.key:ro",
                "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", IMAGE)
            ip = address(CELL)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                try:
                    if get(ip, "/ready") in (200, 404, 502, 504):
                        break
                except OSError:
                    pass
                time.sleep(1)
            else:
                raise AssertionError(run("docker", "logs", CELL, check=False).stderr)

            for index in range(SAMPLES):
                assert get(ip, f"/miss/{index}") == 200
            assert get(ip, "/hit") == 200
            for _ in range(SAMPLES):
                assert get(ip, "/hit") == 200
            time.sleep(1)

            logs = run("docker", "logs", CELL, check=False)
            entries = [json.loads(line) for line in (logs.stdout + logs.stderr).splitlines() if line.startswith("{")]
            entries = [entry for entry in entries if entry.get("hostname") == HOSTNAME and entry.get("path", "").startswith(("/miss/", "/hit"))]
            misses = [entry for entry in entries if entry["path"].startswith("/miss/")]
            hits = [entry for entry in entries if entry["path"] == "/hit" and entry["cache_status"] == "HIT"]
            assert len(misses) == SAMPLES and all(entry["cache_status"] == "MISS" for entry in misses), [entry["cache_status"] for entry in misses]
            assert len(hits) == SAMPLES, f"expected {SAMPLES} cache HIT lines, saw {len(hits)}"

            for entry in entries:
                ttfb, total = entry["edge_ttfb_ms"], round(float(entry["request_time"]) * 1000)
                assert isinstance(ttfb, int) and ttfb >= 0, entry
                assert ttfb <= total + 1, ("the first byte cannot come after the last", entry)

            def seconds(entry: dict, field: str) -> float:
                return float(str(entry[field]).split(",")[-1].strip()) * 1000

            miss_ttfb = median([entry["edge_ttfb_ms"] for entry in misses])
            miss_header = median([seconds(entry, "upstream_header_time") for entry in misses])
            miss_origin = median([seconds(entry, "origin_response_time") for entry in misses])
            miss_total = median([float(entry["request_time"]) * 1000 for entry in misses])
            hit_ttfb = median([entry["edge_ttfb_ms"] for entry in hits])
            # The origin answers its headers after HEADER_DELAY_MS and finishes its body BODY_DELAY_MS later. The cell does not send a
            # cacheable response's headers before it has read the whole response, so the visitor's first byte, the cell's edge time to
            # first byte, the origin first byte, and the origin response time all land at the end of the origin's response. What the
            # test pins is that the cell's own reading agrees with what a client outside it saw, and with the injected delay.
            finished = HEADER_DELAY_MS + BODY_DELAY_MS
            client_first_byte = median([CLIENT_FIRST_BYTE_MS[f"/miss/{index}"] for index in range(SAMPLES)])
            assert abs(miss_ttfb - client_first_byte) <= TOLERANCE_MS, f"edge first byte {miss_ttfb} ms, a client outside saw {client_first_byte:.1f} ms"
            assert abs(miss_origin - finished) <= TOLERANCE_MS, f"origin response {miss_origin} ms, injected {finished} ms"
            assert abs(miss_header - miss_origin) <= TOLERANCE_MS, f"origin first byte {miss_header} ms, origin response {miss_origin} ms"
            assert abs(miss_ttfb - finished) <= TOLERANCE_MS, f"edge first byte {miss_ttfb} ms, injected {finished} ms plus the cell's own time"
            # The cell's own share of the wait: edge first byte minus origin first byte.
            processing = median([entry["edge_ttfb_ms"] - seconds(entry, "upstream_header_time") for entry in misses])
            assert -1 <= processing <= TOLERANCE_MS, f"edge processing {processing} ms"
            # A cache HIT never reaches the origin: no origin timings, and a first byte that is only the cell's own time.
            assert all(entry["upstream_header_time"] in ("-", "") and entry["origin_response_time"] in ("-", "") for entry in hits), hits[0]
            assert hit_ttfb <= TOLERANCE_MS, f"cache HIT first byte {hit_ttfb} ms"
            assert "attempt to" not in logs.stdout + logs.stderr, logs.stderr[-800:]
            print(json.dumps({
                "injected_ms": {"origin_header": HEADER_DELAY_MS, "origin_body": BODY_DELAY_MS},
                "miss_median_ms": {"edge_ttfb": miss_ttfb, "origin_ttfb": round(miss_header, 1), "origin_response": round(miss_origin, 1), "total": round(miss_total, 1), "edge_processing": round(processing, 1)},
                "hit_median_ms": {"edge_ttfb": hit_ttfb}, "samples": SAMPLES,
            }))
        finally:
            run("docker", "rm", "-f", CELL, ORIGIN, check=False)
    print("e2e edge latency breakdown qualification passed")


if __name__ == "__main__":
    main()
