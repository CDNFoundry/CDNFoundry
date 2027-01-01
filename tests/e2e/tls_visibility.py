#!/usr/bin/env python3
"""What TLS negotiated is counted correctly, for visitors and for origins.

A real cell, the production Vector pipeline and a throwaway ClickHouse (production schema and accounts) run on their own network
with five origins: one that takes the hybrid key exchange, one that takes only X25519, one with TLS 1.2 only, one that does not
speak TLS on its port, and one where nothing listens. Visitors connect with the hybrid group, X25519, P-256, TLS 1.2 with and
without a key exchange group, and plain HTTP.

Checked: every visitor request is stored under its own version and group, for a domain that keeps every raw row and for one whose
requests are counted in the cell; an origin handshake is counted once however many requests reuse the connection; failed ones are
counted as failed; the Grafana account can read the table; and a stopped Vector does not stop serving.

With --classic the cell runs with that direction set to `classic`. The same visitors and origins then have to be counted with
X25519 where they were counted with the hybrid group, so the setting and what telemetry shows agree.

    python3 tests/e2e/tls_visibility.py [--edge-image IMAGE] [--classic visitors] [--classic origins]
"""
from __future__ import annotations

import argparse
import collections
import json
import pathlib
import re
import tempfile
import time
import uuid

import managed_waf
from sni_host_binding import certificate
from telemetry_count_parity import CLICKHOUSE, CURL, PASSWORDS, ROOT, VECTOR, run

TOKEN = "tls-visibility-token"
NGINX = "nginx:1.30.3-alpine"
VISITORS = {
    # A browser that knows the hybrid group offers X25519 beside it.
    ("TLSv1.3", "X25519MLKEM768"): ["--curves", "X25519MLKEM768:X25519"],
    ("TLSv1.3", "X25519"): ["--curves", "X25519"],
    ("TLSv1.3", "P-256"): ["--curves", "P-256"],
    ("TLSv1.2", "X25519"): ["--tls-max", "1.2", "--curves", "X25519"],
    ("TLSv1.2", "none"): ["--tls-max", "1.2", "--ciphers", "AES128-GCM-SHA256"],
}
ORIGINS = {
    "hybrid": ("443", "TLSv1.3", "X25519MLKEM768", "ok", "listen 443 ssl;"),
    "classic": ("8443", "TLSv1.3", "X25519", "ok", "listen 8443 ssl; ssl_ecdh_curve X25519;"),
    "old": ("9443", "TLSv1.2", "P-256", "ok", "listen 9443 ssl; ssl_protocols TLSv1.2; ssl_ecdh_curve prime256v1;"),
    "plain": ("80", "none", "none", "failed", "listen 80;"),
    "down": ("8000", "none", "none", "failed", None),
}
REPEATS = 4


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--edge-image", default="cdnfoundry/edge-runtime:tls-visibility")
    parser.add_argument("--classic", action="append", default=[], choices=["visitors", "origins"])
    options = parser.parse_args()
    expected_visitor = "X25519" if "visitors" in options.classic else "X25519MLKEM768"
    if "origins" in options.classic:
        ORIGINS["hybrid"] = ("443", "TLSv1.3", "X25519", "ok", "listen 443 ssl;")
    suffix = uuid.uuid4().hex[:8]
    network = f"cdnf-e2e-tls-{suffix}"
    names = {key: f"cdnf-e2e-tls-{key}-{suffix}" for key in ("ch", "vector", "origin", "cell")}

    def clickhouse(sql: str, user: str = "cdnf") -> str:
        return run("docker", "exec", names["ch"], "clickhouse-client", "-u", user, "--password", PASSWORDS[user], "-q", sql).stdout.strip()

    def address(container: str) -> str:
        return json.loads(run("docker", "inspect", container).stdout)[0]["NetworkSettings"]["Networks"][network]["IPAddress"]

    def visit(host: str, *arguments: str, repeat: int = 1, check: bool = True) -> list[str]:
        """Sends requests on one connection and returns their statuses."""
        target = "http://{0}:8080/" if "--plain" in arguments else "https://{0}:8443/"
        arguments = tuple(item for item in arguments if item != "--plain")
        urls = [item for _ in range(repeat) for item in ("-o", "/dev/null", target.format(host))]
        out = run("docker", "run", "--rm", "--network", network, CURL, "-sk", "-w", "%{http_code}\n", "--max-time", "15", *arguments,
                  "--resolve", f"{host}:8443:{cell}", "--resolve", f"{host}:8080:{cell}", *urls, check=check)
        return out.stdout.split()

    run("docker", "network", "create", network)
    try:
        with tempfile.TemporaryDirectory(prefix="cdnf-e2e-tls-") as directory:
            tmp = pathlib.Path(directory)
            tmp.chmod(0o755)
            hosts = [f"{name}.tls.test" for name in ORIGINS] + ["counted.tls.test"]
            pem, key = certificate(tmp, "tls", hosts)
            blocks = "".join(f"server {{ {block} ssl_certificate /tls.crt; ssl_certificate_key /tls.key; location / {{ return 200 'ok'; }} }}\n"
                             for *_, block in ORIGINS.values() if block)
            (tmp / "origin.conf").write_text(blocks)
            for item in tmp.iterdir():
                item.chmod(0o644)
            run("docker", "run", "-d", "--name", names["ch"], "--network", network, "--network-alias", "clickhouse",
                "-e", "CLICKHOUSE_DB=cdnf", "-e", "CLICKHOUSE_USER=cdnf", "-e", f"CLICKHOUSE_PASSWORD={PASSWORDS['cdnf']}",
                "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", "-e", f"GRAFANA_CLICKHOUSE_PASSWORD={PASSWORDS['cdnf_grafana']}",
                "-e", f"CLICKHOUSE_INGEST_PASSWORD={PASSWORDS['cdnf_ingest']}", "-e", f"CLICKHOUSE_READER_PASSWORD={PASSWORDS['cdnf_reader']}",
                "-e", f"CLICKHOUSE_ZONES_PASSWORD={PASSWORDS['cdnf_zones']}",
                "-v", f"{ROOT}/docker/clickhouse/init.sql:/docker-entrypoint-initdb.d/10-init.sql:ro",
                "-v", f"{ROOT}/docker/clickhouse/users.d/grafana.xml:/etc/clickhouse-server/users.d/grafana.xml:ro",
                "-v", f"{ROOT}/docker/clickhouse/users.d/telemetry.xml:/etc/clickhouse-server/users.d/telemetry.xml:ro", CLICKHOUSE)
            run("docker", "run", "-d", "--name", names["vector"], "--network", network, "--network-alias", "vector",
                "-e", "CDNF_TELEMETRY_EDGE_ID=e2e-tls-edge", "-e", "CDNF_TELEMETRY_POP=e2e-pop", "-e", "CDNF_TELEMETRY_REGION=e2e-region",
                "-e", "CLICKHOUSE_ENDPOINT=http://clickhouse:8123", "-e", "CLICKHOUSE_USER=cdnf_ingest", "-e", f"CLICKHOUSE_PASSWORD={PASSWORDS['cdnf_ingest']}",
                "-e", f"EDGE_STATUS_TOKEN={TOKEN}", "-e", "VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true",
                "-v", "/vector-data-dir", "-v", f"{ROOT}/docker/vector/vector.yaml:/etc/vector/vector.yaml:ro", VECTOR)
            run("docker", "run", "-d", "--name", names["origin"], "--network", network, "-v", f"{tmp / 'origin.conf'}:/etc/nginx/conf.d/default.conf:ro",
                "-v", f"{tmp / 'tls.crt'}:/tls.crt:ro", "-v", f"{tmp / 'tls.key'}:/tls.key:ro", NGINX)
            origin = address(names["origin"])

            served = {}
            for host in hosts:
                name = host.split(".")[0]
                config = managed_waf.host("off", False, 0, origin)
                config["domain"] = host
                config["domain_id"] = 90 + hosts.index(host)
                config["tls"] = {"mode": "custom", "certificate_id": "cert"}
                if name in ORIGINS:
                    config["origin"].update({"port": int(ORIGINS[name][0]), "scheme": "https", "sni": host})
                else:
                    config["raw_log"] = {"sample_percent": 10}
                served[host] = config
            (tmp / "runtime.json").write_text(json.dumps({
                "schema_version": 1, "sequence": 1, "generation_id": "e2e-tls", "hosts": served,
                "certificates": {"cert": {"id": "cert", "certificate_pem": pem, "chain_pem": "", "private_key_pem": key, "expires_at": int(time.time()) + 3600, "names": hosts}},
            }))
            (tmp / "runtime.json").chmod(0o644)
            for _ in range(90):
                if run("docker", "exec", names["ch"], "clickhouse-client", "-u", "cdnf", "--password", PASSWORDS["cdnf"], "-q", "EXISTS TABLE cdnf.edge_tls_hourly", check=False).stdout.strip() == "1":
                    break
                time.sleep(1)
            else:
                raise RuntimeError("ClickHouse did not finish creating the schema")
            time.sleep(6)
            run("docker", "run", "-d", "--name", names["cell"], "--network", network,
                "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", f"EDGE_STATUS_TOKEN={TOKEN}", "-e", "EDGE_CELL_NAME=cell-tls",
                *(item for direction in options.classic for item in ("-e", f"EDGE_TLS_{direction.upper()}=classic")),
                "-v", f"{tmp / 'runtime.json'}:/var/lib/cdnfoundry/runtime/active.json:ro",
                "-v", f"{tmp / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{tmp / 'tls.key'}:/run/edge/tls.key:ro",
                "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", options.edge_image)
            cell = address(names["cell"])
            for _ in range(40):
                if run("docker", "exec", names["cell"], "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz", check=False).returncode == 0:
                    break
                time.sleep(0.5)

            # Visitors: each way of connecting, to a domain that keeps every row and to one that is counted in the cell.
            expected: collections.Counter = collections.Counter()
            for host in ("hybrid.tls.test", "counted.tls.test"):
                for (version, group), arguments in VISITORS.items():
                    statuses = visit(host, *arguments, repeat=2)
                    assert statuses == ["200", "200"], (host, version, group, statuses)
                    expected[(str(served[host]["domain_id"]), version, expected_visitor if group == "X25519MLKEM768" else group)] += 2
                assert visit(host, "--plain") == ["200"]
            # Origins: the first request opens a connection and the others use it again.
            for name, (_, version, group, result, _) in ORIGINS.items():
                statuses = visit(f"{name}.tls.test", "--curves", "X25519", repeat=REPEATS)
                assert statuses == (["200"] if result == "ok" else ["502"]) * REPEATS, (name, statuses)
                expected[(str(served[f"{name}.tls.test"]["domain_id"]), "TLSv1.3", "X25519")] += REPEATS

            stored: collections.Counter = collections.Counter()
            for _ in range(60):
                rows = clickhouse("SELECT domain_id, ssl_protocol, tls_group, sum(requests) FROM cdnf.edge_tls_hourly GROUP BY ALL", "cdnf_grafana")
                stored = collections.Counter({tuple(line.split("\t")[:3]): int(line.split("\t")[3]) for line in rows.splitlines()})
                if stored == expected:
                    break
                time.sleep(1)
            assert stored == expected, f"stored {dict(stored)}\nexpected {dict(expected)}"
            raw = int(clickhouse("SELECT count() FROM cdnf.edge_events WHERE domain_id = 95 AND counted = 0"))
            assert raw == 0, f"the counted domain has {raw} rows that count by themselves"
            assert int(clickhouse("SELECT count() FROM cdnf.edge_events WHERE domain_id = 0")) == 0, "an origin handshake was stored as a request"
            print(f"visitors: {len(stored)} combinations of domain, version and group match, {sum(stored.values())} requests")

            metrics = run("docker", "exec", names["cell"], "wget", "-q", "-O", "-", "http://vector:9598/metrics").stdout
            handshakes: collections.Counter = collections.Counter()
            for line in metrics.splitlines():
                if line.startswith("cdnf_edge_origin_tls_handshakes_total{"):
                    labels = dict(re.findall(r'(\w+)="([^"]*)"', line))
                    handshakes[(labels["version"], labels["group"], labels["result"])] += int(float(line.split("}")[1].split()[0]))
            print(f"origin handshakes: {dict(handshakes)}")
            failed = handshakes.pop(("none", "none", "failed"), 0)
            assert failed == 2 * REPEATS, f"{failed} failed origin handshakes, {2 * REPEATS} requests had no usable connection"
            # A worker keeps its own connections, so a request that lands on another worker opens one more.
            workers = int(run("docker", "exec", names["cell"], "sh", "-c", "ps | grep -c '[w]orker process'").stdout)
            same = [name for name, (_, version, group, result, _) in ORIGINS.items() if (version, group, result) == ORIGINS["hybrid"][1:4]]
            if len(same) > 1:
                # Two origins now count under one label: take the one connection of the other away first.
                handshakes[ORIGINS["hybrid"][1:4]] -= 1
                ORIGINS.pop("classic")
            for name, (_, version, group, result, _) in ORIGINS.items():
                if result == "ok":
                    requests = REPEATS + (2 * len(VISITORS) + 1 if name == "hybrid" else 0)
                    count = handshakes.pop((version, group, "ok"), 0)
                    assert 1 <= count <= min(workers, requests), (name, count, workers, requests)
                    if name != "hybrid":
                        assert count == 1, f"{name}: {count} handshakes for {REPEATS} requests on one visitor connection"
            assert not handshakes, f"unexpected origin handshakes: {dict(handshakes)}"

            run("docker", "stop", "-t", "2", names["vector"])
            assert visit("hybrid.tls.test", repeat=3) == ["200"] * 3, "the cell stopped serving without Vector"
            print("serving continues without Vector")
            logs = run("docker", "logs", names["cell"]).stderr
            assert "lua" not in logs.lower() or "origin_tls" not in logs, logs[-2000:]
    except Exception:
        for key in ("cell", "origin", "vector"):
            logs = run("docker", "logs", "--tail", "15", names[key], check=False)
            print(f"--- {key} ---\n{logs.stdout[-1500:]}{logs.stderr[-3000:]}")
        raise
    finally:
        run("docker", "rm", "-fv", *names.values(), check=False)
        run("docker", "network", "rm", network, check=False)
    print("e2e tls visibility passed")


if __name__ == "__main__":
    main()
