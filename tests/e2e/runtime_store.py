#!/usr/bin/env python3
"""Real OpenResty qualification of the runtime store: parity with the JSON path, failure behaviour, scale and memory.

Two cells run the same image. One reads the whole JSON runtime file (the store off); the other reads the memory-mapped store
that the edge agent's own code wrote (--store-build). The script proves identical answers over IPv4 and IPv6, certificate
selection by SNI, a corrupt, missing or older store failing closed, and a cell with far more TLS hostnames than the JSON file
can hold (CDNF_STORE_HOSTS, default 50000), with the worker memory measured. No browser automation.
"""

import hashlib
import json
import os
import pathlib
import random
import re
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
import runtime_store_support as support  # noqa: E402

AGENT_IMAGE, RUNTIME_IMAGE = support.AGENT_IMAGE, support.RUNTIME_IMAGE
NETWORK = os.environ.get("CDNF_EDGE_NETWORK", f"{os.environ.get('COMPOSE_PROJECT_NAME', 'cdnfoundry-dev')}_edge")
HOSTS = int(os.environ.get("CDNF_STORE_HOSTS", "50000"))
JSON_CELL, STORE_CELL, DAMAGED_CELL = "cdnf-e2e-store-json", "cdnf-e2e-store-lmdb", "cdnf-e2e-store-damaged"
TOKEN = "runtime-test-token"
REPORT: dict = {}


def run(*args: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, cwd=ROOT, check=False, text=True, capture_output=True, **kwargs)
    if check and result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(args[:6])}\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    return result


def limits() -> dict:
    return {"requests_per_second": 100, "request_burst": 200, "connections_per_client": 64, "connections_per_domain": 512,
            "tls_handshakes_per_second": 1000, "maximum_request_body_size": 1024, "maximum_header_size": 8192,
            "client_header_timeout": 5, "client_body_timeout": 5, "keepalive_timeout": 5, "maximum_requests_per_connection": 100,
            "maximum_request_duration": 30, "origin_max_connections": 64, "origin_connect_timeout": 2, "origin_read_timeout": 10,
            "origin_send_timeout": 10, "origin_retry_limit": 0, "origin_failure_threshold": 2, "origin_recovery_timeout": 10,
            "maximum_cache_key_length": 1024, "cache_admissions_per_second": 20}


def host_config(domain_id: int, certificate: str | None, rules: list | None = None, state: str = "normal", cache: bool = False) -> dict:
    config = {
        "domain": f"domain-{domain_id}.example", "domain_id": domain_id, "revision": 1, "settings": {"enabled": True},
        "cache": {"enabled": cache, "edge_ttl_seconds": 60, "browser_ttl_seconds": 30, "maximum_object_bytes": 1048576,
                  "respect_origin_headers": False, "include_query_string": True, "ignore_cookie_names": [], "epoch": 1,
                  "stale_if_error_seconds": 0, "development_mode_until": None},
        "security": {"profile": "standard", "effective_profile": "standard", "state": state, "quarantine_policy": "manual",
                     "allowed_methods": ["GET", "HEAD", "POST"], "trusted_proxy_cidrs": ["127.0.0.0/8", "::1/128"], "limits": limits(), "rules": rules or []},
        "origin": {"host": "origin-http", "port": 80, "scheme": "http", "host_header": "e2e-origin.example", "sni": None,
                   "verify_tls": False, "connect_timeout_ms": 1000, "response_timeout_ms": 10000, "retry_count": 0,
                   "websocket": False, "health_check": None, "private_allowlist": ["172.16.0.0/12"], "blocked_networks": [], "blocked_addresses": []},
    }
    if certificate:
        config["tls"] = {"mode": "custom", "certificate_id": certificate}
    return config


def block_rule(identifier: int, field: str, value: str) -> dict:
    return {"id": identifier, "name": None, "conditions": [{"field": field, "operator": "equals", "value": value}], "action": "block", "priority": 1}


def parity_hosts(certificate: str) -> dict:
    """Hosts that exercise security decisions, the cache and TLS; both cells carry exactly these."""
    return {
        "plain.parity.test": host_config(1, certificate), "cached.parity.test": host_config(2, certificate, cache=True),
        "blocked4.parity.test": host_config(3, certificate, [block_rule(1, "client_ip", "127.0.0.0/8")]),
        "blocked6.parity.test": host_config(4, certificate, [block_rule(2, "client_ip", "::1/128")]),
        "quarantined.parity.test": host_config(5, certificate, state="quarantined"),
        "small-body.parity.test": host_config(6, certificate),
    }


def make_certificate(directory: pathlib.Path, name: str) -> tuple[str, str]:
    key, crt = directory / f"{name}.key", directory / f"{name}.crt"
    run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
        "-subj", f"/CN={name}", "-keyout", str(key), "-out", str(crt))
    for path in (key, crt):
        path.chmod(0o644)
    return crt.read_text(), key.read_text()


def certificate_record(identifier: str, material: tuple[str, str]) -> dict:
    return {"id": identifier, "certificate_pem": material[0], "chain_pem": "", "private_key_pem": material[1], "expires_at": int(time.time()) + 3600}


def build_runtime(count: int, material_a, material_b, individual_certificates: bool) -> dict:
    hosts = parity_hosts("cert-a")
    certificates = {"cert-a": certificate_record("cert-a", material_a), "cert-b": certificate_record("cert-b", material_b)}
    for index in range(count):
        name = f"host-{index}.scale.test"
        certificate = f"cert-{index}" if individual_certificates else ("cert-b" if index % 1000 == 0 else "cert-a")
        if individual_certificates:
            certificates[certificate] = certificate_record(certificate, material_b if index % 1000 == 0 else material_a)
        hosts[name] = host_config(100 + index, certificate)
    return {"schema_version": 1, "sequence": 1, "generation_id": "e2e-store", "certificates": certificates, "hosts": hosts, "ip_lists": {}}


def start_cell(name: str, directory: pathlib.Path, runtime_name: str, material: tuple[str, str], store: bool, memory: str = "2g") -> None:
    run("docker", "rm", "-f", name, check=False)
    mounts = ["-v", f"{directory}:/var/lib/cdnfoundry/runtime:ro", "-v", f"{directory / 'bootstrap.crt'}:/run/edge/tls.crt:ro",
              "-v", f"{directory / 'bootstrap.key'}:/run/edge/tls.key:ro"]
    if store:
        mounts += ["-v", f"{directory / 'store'}:/var/lib/cdnfoundry/store"]
    run("docker", "run", "-d", "--name", name, "--network", NETWORK, "--tmpfs", "/var/cache/nginx:rw,size=64m",
        "--tmpfs", "/var/lib/nginx/tmp:rw,size=32m", "--memory", memory, "--cpus", "2", "--ulimit", "nofile=65536:65536",
        "-e", f"EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/{runtime_name}.json", "-e", f"EDGE_STATUS_TOKEN={TOKEN}",
        *mounts, RUNTIME_IMAGE)


def client(container: str, script: str, *arguments: str, timeout: int = 900) -> str:
    """Runs a small Python client inside the cell's network namespace, so requests come from loopback."""
    return run("docker", "run", "--rm", "--network", f"container:{container}", "python:3.13-alpine", "python", "-c", script, *arguments, timeout=timeout).stdout


REQUESTS = r'''
import http.client, json, re, sys
VOLATILE = {"date", "server", "age", "x-request-id", "expires", "last-modified", "etag", "connection", "keep-alive"}
def one(address, host, method, path, body=None):
    connection = http.client.HTTPConnection(address, 8080, timeout=10)
    try:
        connection.request(method, path, body=body, headers={"Host": host})
        response = connection.getresponse()
        data = re.sub(r'"reference":"[0-9a-f]+"', '"reference":"-"', response.read().decode("utf-8", "replace"))
        try:
            data = json.dumps(json.loads(data), sort_keys=True)
        except ValueError:
            pass
        headers = sorted((k.lower(), v) for k, v in response.getheaders() if k.lower() not in VOLATILE)
        return [response.status, headers, data]
    except Exception as error:
        return ["error", str(error)]
    finally:
        connection.close()
plan = [("plain.parity.test", "GET", "/", None), ("plain.parity.test", "HEAD", "/", None), ("plain.parity.test", "POST", "/", "x"),
        ("plain.parity.test", "PUT", "/", "x"), ("plain.parity.test", "TRACE", "/", None), ("unknown.parity.test", "GET", "/", None),
        ("blocked4.parity.test", "GET", "/", None), ("blocked6.parity.test", "GET", "/", None), ("quarantined.parity.test", "GET", "/", None),
        ("small-body.parity.test", "POST", "/", "0123456789" * 200), ("cached.parity.test", "GET", "/same?a=1", None),
        ("cached.parity.test", "GET", "/same?a=1", None), ("cached.parity.test", "GET", "/same?a=2", None), ("cached.parity.test", "GET", "/same?a=2", None)]
print(json.dumps({address: [one(address, *item) for item in plan] for address in ("127.0.0.1", "::1")}))
'''


def parity(left: str, right: str) -> int:
    first, second = json.loads(client(left, REQUESTS)), json.loads(client(right, REQUESTS))
    for address in first:
        for index, (left_item, right_item) in enumerate(zip(first[address], second[address])):
            assert left_item == right_item, f"request {index} over {address} differs:\n{left_item}\n{right_item}"
    for address, results in first.items():
        statuses = [item[0] for item in results]
        assert statuses[0] == 200 and 405 in statuses and 421 in statuses and 403 in statuses and 429 in statuses and 413 in statuses, (address, statuses)
    return sum(len(results) for results in first.values())


HANDSHAKES = r'''
import hashlib, json, socket, ssl, sys
names = sys.argv[1:]
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); context.check_hostname = False; context.verify_mode = ssl.CERT_NONE
out = {}
for name in names:
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family) as raw:
                raw.settimeout(5); raw.connect((address, 8443))
                with context.wrap_socket(raw, server_hostname=name) as tls:
                    out[f"{name}@{address}"] = hashlib.sha256(tls.getpeercert(True)).hexdigest()
        except (ssl.SSLError, OSError):
            out[f"{name}@{address}"] = "refused"
print(json.dumps(out))
'''


def der_digest(pem: str) -> str:
    body = re.search(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", pem, re.S).group(1)
    import base64
    return hashlib.sha256(base64.b64decode("".join(body.split()))).hexdigest()


SWEEP = r'''
import http.client, json, random, sys, threading, time
count, sample, workers = int(sys.argv[1]), int(sys.argv[2]), 8
names = [f"host-{i}.scale.test" for i in random.Random(7).sample(range(count), min(sample, count))]
latencies, failures, lock = [], [], threading.Lock()
def work(chunk, address):
    connection = http.client.HTTPConnection(address, 8080, timeout=10)
    for name in chunk:
        started = time.perf_counter()
        try:
            connection.request("GET", "/", headers={"Host": name}); response = connection.getresponse(); response.read()
            status = response.status
            if status != 200:
                status = f"{status} {response.getheader('x-cdnf-security-reason')} {response.getheader('x-cdnf-origin-error')}"
        except Exception as error:
            status = str(error); connection = http.client.HTTPConnection(address, 8080, timeout=10)
        elapsed = (time.perf_counter() - started) * 1000
        # The cell limits each client to 100 requests a second (burst 200), so the sweep stays under that per address.
        time.sleep(max(0.0, 0.05 - elapsed / 1000))
        with lock:
            latencies.append(elapsed)
            if status != 200 and not str(status).startswith("200"): failures.append([name, status])
threads = [threading.Thread(target=work, args=(names[i::workers], "127.0.0.1" if i % 2 == 0 else "::1")) for i in range(workers)]
started = time.perf_counter()
[t.start() for t in threads]; [t.join() for t in threads]
latencies.sort()
print(json.dumps({"requests": len(latencies), "failures": failures[:5], "failure_count": len(failures), "seconds": round(time.perf_counter() - started, 2),
                  "p50_ms": round(latencies[len(latencies) // 2], 2), "p99_ms": round(latencies[int(len(latencies) * .99)], 2)}))
'''


def memory(container: str) -> dict:
    script = ("for p in $(pgrep -f 'nginx: worker' ); do awk '/^(RssAnon|RssFile|RssShmem):/ {a[$1]=$2} END {print a[\"RssAnon:\"], a[\"RssFile:\"], a[\"RssShmem:\"]}' /proc/$p/status; done")
    rows = [list(map(int, line.split())) for line in run("docker", "exec", container, "sh", "-c", script).stdout.split("\n") if line.strip()]
    master = run("docker", "exec", container, "sh", "-c", "awk '/^RssAnon:/ {print $2}' /proc/1/status").stdout.strip()
    return {"workers": len(rows), "worker_private_mib": round(sum(r[0] for r in rows) / 1024, 1), "worker_file_mapped_mib": round(sum(r[1] for r in rows) / 1024, 1),
            "per_worker_private_mib": [round(r[0] / 1024, 1) for r in rows], "container_mib": round(int(run("docker", "exec", container, "cat", "/sys/fs/cgroup/memory.current").stdout) / 1048576, 1)}


def status_revision(container: str) -> int:
    body = run("docker", "exec", container, "wget", "-q", "-O-", f"--header=X-Edge-Status-Token: {TOKEN}", "http://127.0.0.1:9080/passive-failures").stdout
    return json.loads(body)["cell"]["capacity"]["active_revision"]


def status_capacity(container: str) -> dict:
    body = run("docker", "exec", container, "wget", "-q", "-O-", f"--header=X-Edge-Status-Token: {TOKEN}", "http://127.0.0.1:9080/passive-failures").stdout
    return json.loads(body)["cell"]["capacity"]


def wait_status(container: str, expected: int, seconds: int = 30) -> None:
    for _ in range(seconds * 2):
        try:
            if status_revision(container) == expected:
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise AssertionError(f"{container} did not reach revision {expected}")


def get(container: str, host: str) -> int:
    return json.loads(client(container, "import http.client,json,sys\nc=http.client.HTTPConnection('127.0.0.1',8080,timeout=10)\nc.request('GET','/',headers={'Host':sys.argv[1]})\nr=c.getresponse();r.read()\nprint(json.dumps(r.status))", host))


def flip_byte_of(data_file: pathlib.Path, marker: bytes) -> None:
    content = bytearray(data_file.read_bytes())
    # Pages freed by earlier transactions still hold older copies, so every copy is damaged.
    offset, damaged = content.find(marker), 0
    while offset > 0:
        content[offset] ^= 0x01
        damaged += 1
        offset = content.find(marker, offset + 1)
    assert damaged, "record marker not found in the store"
    data_file.write_bytes(bytes(content))


def main() -> None:
    run("docker", "compose", "-f", "compose.dev.yml", "up", "-d", "--no-recreate", "origin-http")
    if not os.environ.get("CDNF_SKIP_IMAGE_BUILD"):
        run("docker", "build", "-t", AGENT_IMAGE, "edge-agent")
        run("docker", "build", "-f", "docker/openresty/Dockerfile", "-t", RUNTIME_IMAGE, ".")
    with tempfile.TemporaryDirectory(prefix="cdnf-store-") as scratch:
        directory = pathlib.Path(scratch)
        support.STORE_MODE = True
        support.prepare(directory)
        material_a, material_b = make_certificate(directory, "cert-a"), make_certificate(directory, "cert-b")
        (directory / "bootstrap.crt").write_text(material_a[0])
        (directory / "bootstrap.key").write_text(material_a[1])
        for name in ("bootstrap.crt", "bootstrap.key"):
            (directory / name).chmod(0o644)
        try:
            if not os.environ.get("CDNF_STORE_ONLY_SCALE"):
                # 1. Parity: the same small runtime, once as JSON and once through the store.
                small = build_runtime(300, material_a, material_b, False)
                (directory / "json-cell.json").write_text(json.dumps(small, separators=(",", ":")))
                support.publish_runtime(directory, "store-cell", json.dumps(small, separators=(",", ":")))
                start_cell(JSON_CELL, directory, "json-cell", material_a, False)
                start_cell(STORE_CELL, directory, "store-cell", material_a, True)
                wait_status(JSON_CELL, 1), wait_status(STORE_CELL, 1)
                compared = parity(JSON_CELL, STORE_CELL)
                print(f"parity: {compared} identical responses over IPv4 and IPv6")
                names = ["plain.parity.test", "host-0.scale.test", "host-1.scale.test", "host-1000.scale.test", "host-299.scale.test", "missing.scale.test"]
                handshakes = {cell: json.loads(client(cell, HANDSHAKES, *names)) for cell in (JSON_CELL, STORE_CELL)}
                assert handshakes[JSON_CELL] == handshakes[STORE_CELL], handshakes
                expected = {"host-0.scale.test": der_digest(material_b[0]), "host-1.scale.test": der_digest(material_a[0])}
                for key, value in expected.items():
                    assert handshakes[STORE_CELL][f"{key}@127.0.0.1"] == value and handshakes[STORE_CELL][f"{key}@::1"] == value, handshakes
                assert handshakes[STORE_CELL]["missing.scale.test@127.0.0.1"] == "refused" and handshakes[STORE_CELL]["missing.scale.test@::1"] == "refused"
                print("certificate selection: identical by SNI over IPv4 and IPv6; an unknown name is refused")

                # 2. A change: a new sequence adds, changes and removes hosts; both cells follow.
                changed = build_runtime(300, material_a, material_b, False)
                changed["sequence"] = 2
                changed["hosts"]["added.scale.test"] = host_config(9001, "cert-a")
                del changed["hosts"]["host-5.scale.test"]
                (directory / "json-cell.json").write_text(json.dumps(changed, separators=(",", ":")))
                support.publish_runtime(directory, "store-cell", json.dumps(changed, separators=(",", ":")))
                wait_status(JSON_CELL, 2), wait_status(STORE_CELL, 2)
                for cell in (JSON_CELL, STORE_CELL):
                    assert get(cell, "added.scale.test") == 200 and get(cell, "host-5.scale.test") == 421 and get(cell, "host-6.scale.test") == 200, cell
                print("change: an added, a removed and an unchanged host are served identically after a new sequence")

                # 2b. A cell file that says keep_unchanged: a worker keeps a record that is still the same and reads one that changed.
                assert all(get(STORE_CELL, "host-30.scale.test") == 200 and get(STORE_CELL, "host-31.scale.test") == 200 for _ in range(20))
                changed["hosts"]["host-31.scale.test"] = host_config(131, "cert-a", [block_rule(3, "client_ip", "127.0.0.0/8"), block_rule(4, "client_ip", "::1/128")])
                changed["sequence"] = 3
                support.publish_runtime(directory, "store-cell", json.dumps(changed, separators=(",", ":")))
                pointer = json.loads((directory / "store-cell.json").read_text())
                pointer["store"]["keep_unchanged"] = True
                (directory / "store-cell.json").write_text(json.dumps(pointer))
                (directory / "store-cell.stamp").write_text("e" * 64 + "\n")
                wait_status(STORE_CELL, 3)
                assert {get(STORE_CELL, "host-30.scale.test") for _ in range(20)} == {200}
                assert {get(STORE_CELL, "host-31.scale.test") for _ in range(20)} == {403}
                assert {get(STORE_CELL, "added.scale.test") for _ in range(12)} == {200}
                print("keep_unchanged: the changed host has its new rules, the unchanged one is served as before")

                # 3. Failure behaviour of the store cell.
                store_file = directory / "store" / "store-cell" / "data.mdb"
                assert get(STORE_CELL, "host-7.scale.test") == 200
                pointer = json.loads((directory / "store-cell.json").read_text())
                # (a) A store older than the cell file: the file names sequence 9, the store holds sequence 3. The cell keeps serving.
                older = dict(pointer, sequence=9, generation_id="f" * 64)
                (directory / "store-cell.json").write_text(json.dumps(older)); (directory / "store-cell.stamp").write_text("f" * 64 + "\n")
                time.sleep(2.5)
                assert status_revision(STORE_CELL) == 3 and get(STORE_CELL, "host-7.scale.test") == 200 and get(STORE_CELL, "host-8.scale.test") == 200
                print("older store: a cell file ahead of the store is refused and the cell keeps serving its last valid state")
                (directory / "store-cell.json").write_text(json.dumps(pointer)); (directory / "store-cell.stamp").write_text(pointer["generation_id"] + "\n")
                # (b) A corrupt record: refused, never another host's configuration, other hosts unaffected. A host the worker already
                # verified stays served when the next sequence arrives and its record no longer verifies.
                assert all(get(STORE_CELL, "host-20.scale.test") == 200 for _ in range(40)), "every worker verifies host-20 before the damage"
                flip_byte_of(store_file, b"domain-120.example")
                flip_byte_of(store_file, b"domain-121.example")
                third = json.loads(json.dumps(changed)); third["sequence"] = 4
                third["hosts"]["added2.scale.test"] = host_config(9002, "cert-a")
                support.publish_runtime(directory, "store-cell", json.dumps(third, separators=(",", ":")))
                wait_status(STORE_CELL, 4)
                statuses = {name: {get(STORE_CELL, name) for _ in range(12)} for name in ("host-20.scale.test", "host-21.scale.test", "host-22.scale.test", "added2.scale.test")}
                assert statuses["host-22.scale.test"] == {200} and statuses["added2.scale.test"] == {200}, statuses
                assert statuses["host-21.scale.test"] == {421}, statuses  # never verified by a worker: refused, not served as another host
                assert statuses["host-20.scale.test"] == {200}, statuses  # verified before: the worker keeps its last verified record
                logs = run("docker", "logs", STORE_CELL, check=False)
                assert "digest mismatch" in logs.stdout + logs.stderr, "the corrupt record must be reported"
                print(f"corrupt record: refused with an error log, never served as another host ({statuses})")
                # What the cell tells the agent for the heartbeat: a count for a cell that reads the store, nothing for one that does not.
                assert status_capacity(STORE_CELL)["store_errors"] > 0 and "store_errors" not in status_capacity(JSON_CELL)
                print("cell report: refused records are counted; a cell without the store reports no count")

                # 4. A damaged or missing store: a cell that never had a valid state serves nothing and does not crash.
                (directory / "store" / "damaged").mkdir(exist_ok=True); os.chmod(directory / "store" / "damaged", 0o777)
                (directory / "store" / "damaged" / "data.mdb").write_bytes(random.Random(1).randbytes(65536))
                (directory / "store" / "damaged" / "lock.mdb").write_bytes(b"")
                damaged = dict(pointer, store=dict(pointer["store"], path="damaged"))
                (directory / "damaged-cell.json").write_text(json.dumps(damaged)); (directory / "damaged-cell.stamp").write_text(pointer["generation_id"] + "\n")
                (directory / "missing-cell.json").write_text(json.dumps(dict(pointer, store=dict(pointer["store"], path="absent"))))
                for broken in ("damaged-cell", "missing-cell"):
                    start_cell(DAMAGED_CELL, directory, broken, material_a, True)
                    time.sleep(4)
                    assert run("docker", "inspect", "-f", "{{.State.Running}}", DAMAGED_CELL).stdout.strip() == "true", broken
                    assert get(DAMAGED_CELL, "plain.parity.test") == 421, broken
                    assert "runtime store unavailable" in run("docker", "logs", DAMAGED_CELL, check=False).stderr, broken
                run("docker", "rm", "-f", DAMAGED_CELL, check=False)
                print("damaged and missing store: the cell stays up, serves no host, and says why")

            # 5. Scale: far more TLS hostnames than the JSON file can hold.
            run("docker", "rm", "-f", JSON_CELL, STORE_CELL, check=False)
            started = time.time()
            big = build_runtime(HOSTS, material_a, material_b, True)
            big_json = json.dumps(big, separators=(",", ":"))
            generated = time.time() - started
            (directory / "big-json.json").write_text(big_json)
            REPORT["runtime_json_mib"] = round(len(big_json) / 1048576, 1)
            started = time.time()
            support.publish_runtime(directory, "big-store", big_json)
            REPORT["store_build_seconds"] = round(time.time() - started, 1)
            store_size = sum(f.stat().st_size for f in (directory / "store" / "big-store").iterdir())
            REPORT["store_mib"] = round(store_size / 1048576, 1)
            start_cell(JSON_CELL, directory, "big-json", material_a, False)
            start_cell(STORE_CELL, directory, "big-store", material_a, True)
            time.sleep(8)
            json_logs = run("docker", "logs", JSON_CELL, check=False)
            if len(big_json) > 64 * 1024 * 1024:
                assert "exceeds limit" in json_logs.stdout + json_logs.stderr, "the JSON path is expected to refuse this runtime"
                assert get(JSON_CELL, "host-1.scale.test") == 421, "a JSON cell that could not load serves nothing"
                REPORT["json_path"] = "refused: the runtime file exceeds the 64 MiB limit"
            wait_status(STORE_CELL, 1)
            REPORT["idle_memory"] = memory(STORE_CELL)
            sweep = json.loads(client(STORE_CELL, SWEEP, str(HOSTS), str(HOSTS)))
            assert sweep["failure_count"] == 0 and sweep["requests"] == HOSTS, sweep
            REPORT["sweep_all_hosts"] = sweep
            REPORT["memory_after_sweep"] = memory(STORE_CELL)
            second = json.loads(client(STORE_CELL, SWEEP, str(HOSTS), "4000"))
            REPORT["sweep_4000_random"] = second
            REPORT["memory_after_second_sweep"] = memory(STORE_CELL)
            probes = [f"host-{i}.scale.test" for i in (0, 1, 1000, HOSTS - 1, HOSTS // 2)]
            handshake = json.loads(client(STORE_CELL, HANDSHAKES, *probes))
            assert handshake[f"host-0.scale.test@::1"] == der_digest(material_b[0]) and handshake[f"host-1.scale.test@127.0.0.1"] == der_digest(material_a[0]), handshake
            assert all(value != "refused" for value in handshake.values()), handshake
            print(f"scale: {HOSTS} TLS hostnames loaded and served; the JSON path refused the same runtime")
            print(json.dumps(REPORT, indent=1))
            print("runtime store qualification passed")
        finally:
            if os.environ.get("CDNF_KEEP_FAILED_RUNTIME") != "1":
                run("docker", "rm", "-f", JSON_CELL, STORE_CELL, DAMAGED_CELL, check=False)


if __name__ == "__main__":
    main()
