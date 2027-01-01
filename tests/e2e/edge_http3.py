#!/usr/bin/env python3
"""Real qualification of HTTP/3 on a host network cell: curl with HTTP/3 against the shipped runtime, over IPv4 and IPv6.

A disposable container stands in for the edge host: its network namespace holds the pool service addresses and one cell
joins it. A second container is a visitor on the network, so the host firewall Fleet renders judges real packets. It proves
that HTTP/3 is off by default, certificate selection by name, cached and origin answers, WAF inspection of a POST body, a
blocked attack, a refused wrong Host, the body, header, rate, handshake, ban and UDP connection limits, one log line and one
usage count per request, the Alt-Svc value and its withdrawal, the fallback to HTTP/2 when UDP is blocked, and what a reload
does to a transfer. No browser automation.

Images: CDNF_RUNTIME_IMAGE, CDNF_AGENT_IMAGE (writes the runtime store), CDNF_HTTP3_CLIENT_IMAGE (built from
tests/e2e/http3-client.Dockerfile when it is missing). CDNF_HTTP3_MEASURE=1 also measures the cell CPU one cached request
costs over HTTP/3 and over HTTP/2, with the nginx per-client request limit taken out of a private copy of the configuration
so it does not cap the load; CDNF_HTTP3_REQUESTS sets how many requests each run sends.
"""

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("CDNF_RUNTIME_STORE", "1")
import runtime_store_support as support  # noqa: E402
from runtime_store import block_rule, certificate_record, host_config  # noqa: E402
from cdnfoundry_fleet.firewall import render_firewall_script  # noqa: E402

# CDNF_HTTP3_CLASSIC=1 runs the cells with every key exchange setting on `classic`.
CLASSIC = [item for name in ("VISITORS", "ORIGINS", "INTERNAL") for item in ("-e", f"EDGE_TLS_{name}=classic")] if os.environ.get("CDNF_HTTP3_CLASSIC") == "1" else []
CLIENT_IMAGE = os.environ.get("CDNF_HTTP3_CLIENT_IMAGE", "cdnfoundry/e2e-http3-client:test")
PREFIX = os.environ.get("CDNF_E2E_PREFIX", "cdnf-e2e-http3")
NETWORK, HOST, ORIGIN, CELL, VISITOR = (f"{PREFIX}-{part}" for part in ("net", "host", "origin", "cell", "visitor"))
V4, V6 = "192.0.2.10", "2001:db8::10"
ADDRESSES = [V4, V6]
TOKEN = "runtime-test-token"
ALT_SVC = 'h3=":443"; ma=300'
ATTACK = "q=%3Cscript%3Ealert(1)%3C%2Fscript%3E%20UNION%20SELECT%201%2C2--"
USAGE_SECONDS = 10

ORIGIN_SERVER = r'''
import http.client, http.server, socket, time
# The origin takes more headers than the edge passes, so a refusal seen by the test is the edge's.
http.client._MAXHEADERS = 2000
served = [0]
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args): pass
    def answer(self, body):
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if self.path.startswith("/slow"):
            self.send_response(200); self.send_header("Content-Length", "12000"); self.end_headers()
            for _ in range(12):
                self.wfile.write(b"x" * 1000); self.wfile.flush(); time.sleep(0.75)
        elif self.path.startswith("/big"):
            self.send_response(200); self.send_header("Content-Length", "12000000"); self.end_headers()
            for _ in range(120):
                self.wfile.write(b"b" * 100000)
        elif self.path.startswith("/kb64"):
            self.answer(b"k" * 65536)
        else:
            served[0] += 1
            self.answer(("answer %d" % served[0]).encode())
    def do_POST(self):
        self.answer(b"echo " + self.rfile.read(int(self.headers.get("Content-Length", "0"))))
class Server(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6
Server(("::", 80), Handler).serve_forever()
'''


def run(*args: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, cwd=ROOT, check=False, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(args[:8])}\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    return result


def shell(script: str, container: str = HOST, check: bool = True) -> str:
    return run("docker", "exec", container, "sh", "-c", script, check=check).stdout


def digest(addresses: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(addresses)).encode()).hexdigest()


def wait_for(description: str, probe, seconds: float = 40.0):
    deadline, last = time.time() + seconds, None
    while time.time() < deadline:
        try:
            last = probe()
            if last:
                return last
        except (RuntimeError, ValueError) as error:
            last = str(error)
        time.sleep(0.3)
    raise AssertionError(f"timed out waiting for {description}: {last}")


def curl(host: str, path: str = "/", *extra: str, address: str = V4, version: str = "--http3-only", container: str = HOST) -> dict:
    """One request. `status` is 0 when the connection failed."""
    target = f"[{address}]" if ":" in address else address
    done = run("docker", "exec", container, "curl", "-sS", "-i", "--max-time", "20", "--connect-timeout", "5", version,
               "--resolve", f"{host}:443:{target}", "-w", "\n@@%{http_version} %{http_code}", *([] if "--cacert" in extra else ["-k"]), *extra,
               f"https://{host}{path}", check=False)
    text, _, tail = done.stdout.rpartition("\n@@")
    version_used, status = (tail.split() + ["0", "0"])[:2]
    head, _, body = text.replace("\r\n", "\n").partition("\n\n")
    headers = dict(line.split(": ", 1) for line in head.lower().splitlines() if ": " in line)
    return {"status": int(status), "version": version_used, "headers": headers, "body": body, "error": done.stderr.strip()}


def many(host: str, count: int, *extra: str, path: str = "/r", version: str = "--http3-only") -> list[str]:
    """Status codes of `count` requests made as fast as one client can."""
    done = run("docker", "exec", HOST, "curl", "-sk", "--parallel", "--parallel-max", "50", "--max-time", "30", version,
               "--resolve", f"{host}:443:{V4}", "-w", "%{http_code}\n", "-o", "/dev/null", *extra, f"https://{host}{path}{'' if path.endswith('#') else '/'}[1-{count}]", check=False)
    return done.stdout.split()


def make_certificate(directory: pathlib.Path, name: str) -> tuple[str, str]:
    key, crt = directory / f"{name}.key", directory / f"{name}.crt"
    run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
        "-subj", f"/CN={name}", "-addext", f"subjectAltName=DNS:{name}", "-keyout", str(key), "-out", str(crt))
    for path in (key, crt):
        path.chmod(0o644)
    return crt.read_text(), key.read_text()


class Edge:
    NAMES = ["shared.test", "other.test", "waf.test", "legacy.test", "banned.test", "tight.test", "counted.test", "bench.test", "slow.test"]

    def __init__(self, directory: pathlib.Path):
        self.directory = directory
        support.prepare(directory)
        make_certificate(directory, "bootstrap")
        certificates = {name: make_certificate(directory, name) for name in self.NAMES}
        hosts = {}
        for index, name in enumerate(self.NAMES):
            config = host_config(index + 1, name, cache=name in ("waf.test", "bench.test"))
            config["origin"]["host"] = ORIGIN
            config["origin"]["private_allowlist"] = ["172.16.0.0/12", "192.168.0.0/16", "10.0.0.0/8", "fc00::/7"]
            config["security"]["limits"]["maximum_request_duration"] = 40
            if name == "waf.test":
                config["waf"] = {"name": "balanced", "blocking": True}
            if name == "legacy.test":
                config["settings"]["http_versions"] = ["1.1"]
            if name == "banned.test":
                config["security"]["rules"] = [block_rule(1, "client_ip", "192.0.2.0/24")]
            if name == "tight.test":
                config["security"]["limits"]["tls_handshakes_per_second"] = 3
            if name == "bench.test":
                config["security"]["limits"].update(requests_per_second=1000000, request_burst=1000000, connections_per_client=4096, connections_per_domain=8192)
            if name == "slow.test":
                config["security"]["limits"]["maximum_request_duration"] = 3
            hosts[name] = config
        document = {"schema_version": 1, "sequence": 1, "generation_id": "e2e-http3", "ip_lists": {}, "hosts": hosts,
                    "certificates": {name: certificate_record(name, material) for name, material in certificates.items()}}
        support.publish_runtime(directory, "cell-01", json.dumps(document))
        (directory / "listen.txt").write_text("".join(f"cell-01 {address}\n" for address in sorted(ADDRESSES)))
        (directory / "listen.txt").chmod(0o644)

    def start(self) -> None:
        run("docker", "network", "create", "--ipv6", NETWORK)
        run("docker", "run", "-d", "--name", HOST, "--network", NETWORK, "--cap-add", "NET_ADMIN",
            "--sysctl", "net.ipv6.conf.all.disable_ipv6=0", "-v", f"{self.directory}:/work:ro", CLIENT_IMAGE, "sleep", "1200")
        run("docker", "exec", "--privileged", HOST, "sh", "-c",
            f"ip addr add {V4}/32 dev lo; ip addr add {V6}/128 dev lo nodad")
        run("docker", "run", "-d", "--name", ORIGIN, "--network", NETWORK, "python:3.13-alpine", "python", "-c", ORIGIN_SERVER)
        run("docker", "run", "-d", "--name", VISITOR, "--network", NETWORK, "--cap-add", "NET_ADMIN", CLIENT_IMAGE, "sleep", "1200")
        inspect = json.loads(run("docker", "inspect", HOST).stdout)[0]["NetworkSettings"]["Networks"][NETWORK]
        run("docker", "exec", "--privileged", VISITOR, "sh", "-c",
            f"ip route add {V4}/32 via {inspect['IPAddress']}; ip -6 route add {V6}/128 via {inspect['GlobalIPv6Address']}")

    def cell(self, http3: bool, *extra: str) -> None:
        run("docker", "rm", "-f", CELL, check=False)
        run("docker", "run", "-d", "--name", CELL, "--network", f"container:{HOST}", "--read-only",
            "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "SETGID", "--cap-add", "SETUID",
            "--cap-add", "NET_BIND_SERVICE", "--security-opt", "no-new-privileges:true",
            "--tmpfs", "/var/cache/nginx:rw,size=256m", "--tmpfs", "/var/lib/nginx/tmp:rw,noexec,nosuid,size=64m",
            "--tmpfs", "/usr/local/openresty/nginx/logs:rw,noexec,nosuid,size=16m", "--tmpfs", "/run/cdnfoundry-cells",
            "--memory", "768m", "--cpus", "2", "--ulimit", "nofile=131072:131072",
            "-v", f"{self.directory}:/var/lib/cdnfoundry/runtime:ro", *support.store_mount(self.directory),
            "-v", f"{self.directory / 'bootstrap.crt'}:/run/edge/tls.crt:ro", "-v", f"{self.directory / 'bootstrap.key'}:/run/edge/tls.key:ro",
            "-e", "EDGE_CELL_NAME=cell-01", "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/cell-01.json",
            "-e", f"EDGE_STATUS_TOKEN={TOKEN}", "-e", "EDGE_CELL_SOCKET_DIR=/run/cdnfoundry-cells", "-e", "EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS=127.0.0.1/32",
            "-e", "EDGE_LOOPBACK_HTTP_PORT=18081", "-e", "EDGE_LOOPBACK_HTTPS_PORT=18444", "-e", "EDGE_LOOPBACK_STATUS_PORT=19081",
            "-e", f"EDGE_USAGE_BUCKET_SECONDS={USAGE_SECONDS}", *(["-e", "EDGE_HTTP3=true"] if http3 else []), *CLASSIC, *extra,
            "--entrypoint", "/usr/local/bin/cdnfoundry-edge-host-network", support.RUNTIME_IMAGE,
            "/usr/local/openresty/bin/openresty", "-g", "daemon off;")
        wait_for("the cell to hold its addresses", lambda: shell("curl -fsS http://127.0.0.1:19081/listeners", check=False).strip() == digest(ADDRESSES))
        wait_for("the runtime to be loaded", lambda: curl("shared.test", version="--http2")["status"] == 200)

    def stop(self) -> None:
        run("docker", "rm", "-f", CELL, VISITOR, ORIGIN, HOST, check=False)
        run("docker", "network", "rm", NETWORK, check=False)


def udp_listeners() -> set[str]:
    return {line.split()[3] for line in shell("ss -Hlun 'sport = :443'").splitlines()}


def access_log(host: str) -> list[dict]:
    lines = run("docker", "logs", CELL).stdout.splitlines()
    entries = []
    for line in (line for line in lines if line.startswith("{") and f'"hostname":"{host}"' in line):
        try:
            entries.append(json.loads(line))
        except ValueError as error:
            raise AssertionError(f"a log line of {host} is not JSON ({error}): {line[:600]}") from error
    return entries


def usage_requests(domain: int) -> int:
    report = json.loads(shell(f"curl -fsS -H 'X-Edge-Status-Token: {TOKEN}' http://127.0.0.1:19081/usage"))["data"]
    return sum(bucket["domains"].get(str(domain), {}).get("r", 0) for bucket in report["buckets"] if bucket["domains"])


def control(action: str) -> None:
    command = json.dumps({"task_id": f"e2e-{action}", "action": action})
    shell(f"curl -fsS -H 'X-Edge-Status-Token: {TOKEN}' -d '{command}' http://127.0.0.1:19081/control")


def off_by_default(edge: Edge) -> None:
    edge.cell(http3=False)
    assert udp_listeners() == set(), "a UDP listener without the switch"
    for address in ADDRESSES:
        answer = curl("shared.test", address=address, version="--http2")
        assert answer["status"] == 200 and "alt-svc" not in answer["headers"], answer
        assert curl("shared.test", address=address)["status"] == 0, "HTTP/3 answered without the switch"


def routing_and_content() -> None:
    assert udp_listeners() == {f"{V4}:443", f"[{V6}]:443"}, udp_listeners()
    for address in ADDRESSES:
        for name in ("shared.test", "other.test"):
            answer = curl(name, "/", "--cacert", f"/work/{name}.crt", address=address)
            assert answer["status"] == 200 and answer["version"] == "3" and answer["headers"].get("alt-svc") == ALT_SVC, answer
        assert curl("other.test", "/", "--cacert", "/work/shared.test.crt", address=address)["status"] == 0, "the wrong certificate was accepted"
        assert curl("unknown.test", address=address)["status"] == 0, "an unknown name was served"
        assert curl("shared.test", "/", "-H", "Host: other.test", address=address)["status"] == 421
        assert curl("shared.test", address=address, version="--http2")["headers"].get("alt-svc") == ALT_SVC

        first = curl("waf.test", f"/cached-{len(address)}", address=address)
        again = curl("waf.test", f"/cached-{len(address)}", address=address)
        assert first["status"] == again["status"] == 200 and first["body"] == again["body"], (first, again)
        assert curl("shared.test", "/o", address=address)["body"] != curl("shared.test", "/o", address=address)["body"]

        benign = curl("waf.test", "/form", "-d", "comment=hello+world", address=address)
        assert benign["status"] == 200 and benign["body"] == "echo comment=hello+world", benign
        assert curl("waf.test", "/form", "-d", ATTACK, address=address)["status"] == 403, "an attack in a POST body passed"
        assert curl("waf.test", f"/?{ATTACK}", address=address)["status"] == 403, "an attack in the query passed"
    entries = access_log("waf.test")
    assert entries and all(entry["server_protocol"] == "HTTP/3.0" for entry in entries), entries[-1:]
    assert any(entry["cache_status"] == "HIT" for entry in entries)
    assert {entry["client_ip"] for entry in entries} == set(ADDRESSES), "the client address over QUIC"

    legacy = curl("legacy.test")
    assert legacy["status"] == 505 and "alt-svc" not in legacy["headers"], legacy
    assert "alt-svc" not in curl("legacy.test", version="--http1.1")["headers"]


def bounds() -> None:
    for address, expected in ((V4, 403), (V6, 200)):
        assert curl("banned.test", address=address)["status"] == expected, address
    assert curl("shared.test", "/", "-d", "x" * 2000)["status"] == 413, "the body limit"
    for version in ("--http3-only", "--http2"):
        streamed = curl("shared.test", "/", "-X", "POST", "-H", "Content-Length:", "--data-binary", "x" * 2000, version=version)
        assert streamed["status"] == 413, ("the body limit without a length", version, streamed)
        small = curl("shared.test", "/", "-X", "POST", "-H", "Content-Length:", "--data-binary", "x" * 100, version=version)
        assert small["status"] == 200 and small["body"] == "echo " + "x" * 100, (version, small)
        dripped = shell(f"(for i in 1 2 3 4 5 6 7 8; do printf x; sleep 1; done) | curl -sk -o /dev/null -m 30 {version} -X POST -T - "
                        f"--resolve slow.test:443:{V4} -w '%{{http_code}}' https://slow.test/form", check=False)
        assert dripped == "408", ("the request duration without a length", version, dripped)
    # Every header is read by the WAF and the rules, so Nginx bounds their number (max_headers) and their size, on both protocols.
    for version in ("--http3-only", "--http2"):
        for count, expected in ((150, {200}), (1100, {0, 400})):
            crowded = curl("shared.test", "/", *[part for number in range(count) for part in ("-H", f"a{number}: 1")], version=version)
            assert crowded["status"] in expected, (version, count, crowded["status"], crowded["error"])
        assert curl("shared.test", "/", "-H", "X-Big: " + "b" * 40000, version=version)["status"] in (0, 400, 414, 431, 494), "an oversized header"
        late = curl("waf.test", "/", *[part for number in range(200) for part in ("-H", f"a{number}: 1")], "-H", "X-Late: <script>alert(1)</script>",
                    "-A", "() { :; }; /bin/cat /etc/passwd", version=version)
        assert late["status"] == 403, ("an attack behind many headers", version, late["status"])
    for version in ("--http3-only", "--http2"):
        codes = many("shared.test", 600, version=version)
        assert codes.count("200") >= 150 and len([code for code in codes if code != "200"]) >= 50, (version, {code: codes.count(code) for code in set(codes)})
        time.sleep(3)
    # One client over its handshake budget is refused while another address is still served.
    handshakes = shell(f"for i in $(seq 1 12); do curl -sk -o /dev/null -m 8 --http3-only --resolve tight.test:443:{V4} "
                       "-w '%{http_code}\\n' https://tight.test/ & done; wait").split()
    assert handshakes.count("200") >= 1 and handshakes.count("000") >= 3, handshakes
    assert curl("tight.test", address=V6)["status"] == 200


def counted_once() -> None:
    before = len(access_log("counted.test"))
    for number in range(7):
        assert curl("counted.test", f"/n{number}")["status"] == 200
    wait_for("one usage count per request", lambda: usage_requests(Edge.NAMES.index("counted.test") + 1) == 7, USAGE_SECONDS * 2 + 5)
    time.sleep(2)
    assert len(access_log("counted.test")) - before == 7


def firewall(edge: Edge) -> None:
    """The rules Fleet renders, with a source limit of three, judge a visitor that arrives over the network."""
    node = {"name": "pop-1", "role": "edge", "enabled": True, "public_ipv4": V4, "public_ipv6": V6,
            "extra_env": {"EDGE_GATEWAY_MAX_CONNECTIONS_PER_ADDRESS": "3"}}
    state = {"nodes": {"pop-1": node}, "features": {"monitoring": {"mode": "disabled", "host": None}, "host_network": {"hosts": {"pop-1": {"stage": "active", "http3": True}}}}, "global": {}}
    script = edge.directory / "firewall.sh"
    script.write_text(render_firewall_script(state, node))
    script.chmod(0o755)
    run("docker", "exec", "--privileged", HOST, "sh", "/work/firewall.sh", "--no-boot-unit")
    # A flow stays counted until the kernel forgets it, so the flows of the earlier phases are forgotten first.
    run("docker", "exec", "--privileged", HOST, "conntrack", "-F")
    for address in ADDRESSES:
        target = f"[{address}]" if ":" in address else address
        codes = shell(f"for i in $(seq 1 8); do curl -sk -o /dev/null --connect-timeout 4 -m 25 --http3-only --resolve 'shared.test:443:{target}' "
                      "-w '%{http_code}\\n' https://shared.test/slow & done; wait", VISITOR, check=False).split()
        assert codes.count("200") == 3 and codes.count("000") == 5, (address, codes)


def fallback() -> None:
    run("docker", "exec", "--privileged", HOST, "sh", "-c", "iptables -I INPUT -p udp --dport 443 -j DROP && ip6tables -I INPUT -p udp --dport 443 -j DROP")
    try:
        for address in ADDRESSES:
            assert curl("shared.test", address=address)["status"] == 0
            answer = curl("shared.test", address=address, version="--http3")
            assert answer["status"] == 200 and answer["version"] == "2", answer
    finally:
        run("docker", "exec", "--privileged", HOST, "sh", "-c", "iptables -D INPUT -p udp --dport 443 -j DROP; ip6tables -D INPUT -p udp --dport 443 -j DROP")


def drained() -> None:
    control("drain")
    try:
        wait_for("a drained cell to withdraw HTTP/3", lambda: curl("shared.test")["headers"].get("alt-svc") == "clear", 10)
    finally:
        control("undrain")
    wait_for("the cell to serve again", lambda: curl("shared.test")["headers"].get("alt-svc") == ALT_SVC, 10)


def reload_during_transfer() -> dict:
    """NGINX keeps HTTP/3 over a reload only with quic_bpf, which the cell does not use: record what that costs, do not hide it.

    Old and new workers read the same UDP socket until the old ones exit, so transfers in progress can be cut and new QUIC
    handshakes can fail. Whether they do varies from run to run, so only HTTP/2 is asserted during the reload.
    """
    report = {}
    for version in ("--http2", "--http3-only"):
        name = version.strip("-")
        transfer = (f"for i in $(seq 1 4); do curl -sk -o /dev/null -m 40 --limit-rate 3M {version} --resolve shared.test:443:{V4} "
                    "-w '%{http_code}:%{size_download}:%{exitcode}\\n' https://shared.test/big & done; wait")
        running = subprocess.Popen(["docker", "exec", HOST, "sh", "-c", transfer], stdout=subprocess.PIPE, text=True)
        time.sleep(2)
        run("docker", "kill", "--signal", "HUP", CELL)
        time.sleep(1)
        report[f"{name}_new_connections_of_10_during"] = sum(curl("shared.test", "/", "--connect-timeout", "3", version=version)["status"] == 200 for _ in range(10))
        results = running.communicate(timeout=90)[0].split()
        report[f"{name}_transfers_of_4_finished"] = sum(result == "200:12000000:0" for result in results)
        wait_for("the old workers to exit", lambda: "shutting down" not in run("docker", "top", CELL).stdout, 90)
        after = [curl("shared.test", version=version)["status"] for _ in range(10)]
        assert after == [200] * 10, (name, after)
    assert report["http2_transfers_of_4_finished"] == 4 and report["http2_new_connections_of_10_during"] == 10, report
    return report


def cell_cpu_microseconds() -> int:
    stat = run("docker", "exec", CELL, "cat", "/sys/fs/cgroup/cpu.stat").stdout.split()
    return int(stat[stat.index("usage_usec") + 1])


def measure(edge: Edge) -> dict:
    """Cell CPU per cached request, HTTP/2 against HTTP/3, alternating so drift on a shared machine hits both."""
    requests = int(os.environ.get("CDNF_HTTP3_REQUESTS", "20000"))
    server = (ROOT / "docker/nginx/edge-runtime.conf").read_text().replace("    limit_req zone=client_requests burst=200 nodelay;\n", "")
    (edge.directory / "bench.conf").write_text(server)
    (edge.directory / "bench.conf").chmod(0o644)
    edge.cell(True, "-v", f"{edge.directory / 'bench.conf'}:/etc/nginx/conf.d/default.conf:ro")
    report = {}
    for path, count in (("/o", requests), ("/kb64", requests // 4)):
        warm = curl("bench.test", path)
        assert warm["status"] == 200, warm
        samples: dict = {"http2": [], "http3-only": []}
        unanswered: dict = {}
        for _ in range(3):
            for version in samples:
                before, started = cell_cpu_microseconds(), time.time()
                codes = many("bench.test", count, path=f"{path}#", version=f"--{version}")
                used = cell_cpu_microseconds() - before
                answered = codes.count("200")
                # The measuring client loses a few requests when NGINX closes a QUIC connection at its request limit, so
                # CPU is divided by the answered ones and the rest is reported.
                others = {code: codes.count(code) for code in set(codes) - {"200"}}
                assert answered >= count * (1 if version == "http2" else 0.95), (version, path, answered, count, others)
                unanswered[version] = unanswered.get(version, 0) + count - answered
                samples[version].append((used / answered, answered / (time.time() - started)))
        best = {version: sorted(values)[1] for version, values in samples.items()}
        report[path] = {"requests_per_run": count, "cpu_us_http2": round(best["http2"][0], 1), "cpu_us_http3": round(best["http3-only"][0], 1),
                        "ratio": round(best["http3-only"][0] / best["http2"][0], 2),
                        "requests_per_second_http2": round(best["http2"][1]), "requests_per_second_http3": round(best["http3-only"][1]),
                        "unanswered_of_three_runs_http3": unanswered["http3-only"]}
    served = access_log("bench.test")
    report["cache_hits"] = f"{sum(entry['cache_status'] == 'HIT' for entry in served)}/{len(served)}"
    return report


def main() -> None:
    if run("docker", "image", "inspect", CLIENT_IMAGE, check=False).returncode != 0:
        run("docker", "build", "-t", CLIENT_IMAGE, "-f", "tests/e2e/http3-client.Dockerfile", "tests/e2e", timeout=900)
    with tempfile.TemporaryDirectory(prefix="cdnf-http3-") as temporary:
        os.chmod(temporary, 0o777)
        edge = Edge(pathlib.Path(temporary))
        try:
            edge.stop()
            edge.start()
            off_by_default(edge)
            edge.cell(http3=True)
            routing_and_content()
            bounds()
            counted_once()
            drained()
            fallback()
            report = {"reload": reload_during_transfer()}
            firewall(edge)
            if os.environ.get("CDNF_HTTP3_MEASURE") == "1":
                run("docker", "exec", "--privileged", HOST, "sh", "-c", "iptables -F; ip6tables -F")
                report["cpu"] = measure(edge)
            # Turned off again: the port closes, nothing advertises it, and a client that remembers it uses HTTP/2.
            edge.cell(http3=False)
            assert udp_listeners() == set()
            answer = curl("shared.test", version="--http3")
            assert answer["status"] == 200 and answer["version"] == "2" and "alt-svc" not in answer["headers"], answer
            print(json.dumps(report))
            print("edge HTTP/3 qualification passed")
        except BaseException:
            logs = run("docker", "logs", "--tail", "40", CELL, check=False)
            print(f"{logs.stdout[-3000:]}\n{logs.stderr[-3000:]}", file=sys.stderr)
            raise
        finally:
            edge.stop()
            run("docker", "run", "--rm", "-v", f"{temporary}:/w", "python:3.13-alpine", "sh", "-c", "chmod -R a+rwX /w", check=False)


if __name__ == "__main__":
    main()
