#!/usr/bin/env python3
"""Real qualification of the optional host network mode: cells on the pool addresses, no relay, and the handover.

A disposable container stands in for the edge host: its network namespace holds the pool service addresses, and the
gateway and two cells (shared and quarantine) join that namespace, as they join the real host's. It proves the handover
from the gateway to the cells and back over IPv4 and IPv6, that a transfer already relayed finishes, that quarantine
traffic never reaches the shared cell, that no cell opens a port another cell could answer, that a failed takeover keeps
the previous listeners, and that the internal origin and scoring hops work. No browser automation.

Images: CDNF_RUNTIME_IMAGE, CDNF_AGENT_IMAGE (cgo build, writes the runtime store), CDNF_GATEWAY_IMAGE.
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
os.environ.setdefault("CDNF_RUNTIME_STORE", "1")
import runtime_store_support as support  # noqa: E402
from runtime_store import certificate_record, host_config, make_certificate  # noqa: E402

GATEWAY_IMAGE = os.environ.get("CDNF_GATEWAY_IMAGE", "cdnfoundry/edge-gateway:test")
PREFIX = os.environ.get("CDNF_E2E_PREFIX", "cdnf-e2e-hostnet")
NETWORK, HOST, ORIGIN, GATEWAY = f"{PREFIX}-net", f"{PREFIX}-host", f"{PREFIX}-origin", f"{PREFIX}-gateway"
CELLS = {"cell-01": f"{PREFIX}-shared", "cell-02": f"{PREFIX}-quarantine"}
SOCKETS = f"{PREFIX}-sockets"
SHARED, QUARANTINE = ["192.0.2.10", "2001:db8::10"], ["192.0.2.20", "2001:db8::20"]
TOKEN = "runtime-test-token"

ORIGIN_SERVER = r'''
import http.server, time
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args): pass
    def do_GET(self):
        slow = self.path.startswith("/slow")
        self.send_response(200)
        self.send_header("Content-Length", "12000" if slow else "6")
        self.end_headers()
        if not slow:
            self.wfile.write(b"origin"); return
        for _ in range(12):
            self.wfile.write(b"x" * 1000); self.wfile.flush(); time.sleep(0.75)
http.server.ThreadingHTTPServer(("0.0.0.0", 80), Handler).serve_forever()
'''

CLIENT = r'''
import http.client, json, socket, ssl, sys
def one(address, host, path="/", tls=False):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); context.check_hostname = False; context.verify_mode = ssl.CERT_NONE
    try:
        sock = socket.create_connection((address, 443 if tls else 80), timeout=10)
        if tls: sock = context.wrap_socket(sock, server_hostname=host)
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        response = http.client.HTTPResponse(sock); response.begin(); body = response.read()
        return [response.status, len(body)]
    except Exception as error:
        return ["error", type(error).__name__]
print(json.dumps([one(*item) for item in json.loads(sys.argv[1])]))
'''

# Asks without pause and reports what failed and the longest time without a good answer.
STEADY = r'''
import http.client, json, sys, time
address, host, seconds = sys.argv[1], sys.argv[2], float(sys.argv[3])
end, last, gap, good, bad = time.time() + seconds, time.time(), 0.0, 0, 0
while time.time() < end:
    try:
        connection = http.client.HTTPConnection(address, 80, timeout=2)
        connection.request("GET", "/", headers={"Host": host}); response = connection.getresponse(); response.read(); connection.close()
        if response.status != 200: raise OSError(response.status)
        now = time.time(); gap = max(gap, now - last); last = now; good += 1
    except Exception:
        bad += 1
    time.sleep(0.02)
print(json.dumps({"good": good, "failed": bad, "longest_gap_seconds": round(max(gap, time.time() - last), 2)}))
'''


def run(*args: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, cwd=ROOT, check=False, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(args[:8])}\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    return result


def inside(*args: str) -> str:
    return run("docker", "exec", HOST, *args).stdout


def requests(*items) -> list:
    return json.loads(inside("python", "-c", CLIENT, json.dumps(items)))


def wait_for(description: str, probe, seconds: float = 30.0):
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


def gateway_metric(name: str) -> int:
    for line in inside("wget", "-q", "-O", "-", "http://127.0.0.1:9105/metrics").splitlines():
        if line.startswith(f"cdnfoundry_gateway_{name} "):
            return int(line.split()[1])
    raise ValueError(f"no gateway metric {name}")


def digest(addresses: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(addresses)).encode()).hexdigest()


def cell_digest(cell: str) -> str:
    port = 19080 + int(cell[-2:])
    return inside("wget", "-q", "-O", "-", f"http://127.0.0.1:{port}/listeners").strip()


def listening() -> set[str]:
    """Every listening TCP socket of the host namespace, as address:port."""
    found = set()
    script = "cat /proc/net/tcp; echo v6; cat /proc/net/tcp6"
    family = 4
    for line in inside("sh", "-c", script).splitlines():
        if line == "v6":
            family = 6
            continue
        fields = line.split()
        if len(fields) < 4 or fields[3] != "0A":
            continue
        raw, port = fields[1].split(":")
        words = [bytes.fromhex(raw[i:i + 8])[::-1] for i in range(0, len(raw), 8)]
        import socket
        address = socket.inet_ntop(socket.AF_INET if family == 4 else socket.AF_INET6, b"".join(words))
        if address != "127.0.0.11":
            found.add(f"{address}:{int(port, 16)}")
    return found


class Host:
    def __init__(self, directory: pathlib.Path):
        self.directory, self.revision = directory, 0
        support.prepare(directory)
        self.material = make_certificate(directory, "shared.test")
        boot = make_certificate(directory, "bootstrap")
        assert boot
        self.domains = {"cell-01": ["shared.test", "waf.test", "tight.test"], "cell-02": ["bad.test"]}

    def config(self, cell: str, name: str, identifier: int) -> dict:
        config = host_config(identifier, "cert-a", cache=name == "waf.test")
        config["origin"]["host"] = ORIGIN
        if name == "tight.test":
            config["security"]["limits"]["tls_handshakes_per_second"] = 3
        if name == "waf.test":
            config["waf"] = {"name": "balanced"}
        return config

    def publish_cells(self) -> None:
        for cell, names in self.domains.items():
            document = {"schema_version": 1, "sequence": self.revision + 1, "generation_id": f"e2e-{cell}-{self.revision}", "ip_lists": {},
                        "certificates": {"cert-a": certificate_record("cert-a", self.material)},
                        "hosts": {name: self.config(cell, name, 10 * int(cell[-1]) + index) for index, name in enumerate(names)}}
            support.publish_runtime(self.directory, cell, json.dumps(document))

    def replace(self, name: str, content: str) -> None:
        temporary = self.directory / f".{name}.tmp"
        temporary.write_text(content)
        temporary.chmod(0o644)
        temporary.replace(self.directory / name)

    def gateway_map(self, relaying: bool) -> None:
        self.revision += 1
        listeners, routes = [], []
        if relaying:
            for cell, addresses in (("cell-01", SHARED), ("cell-02", QUARANTINE)):
                slot = int(cell[-2:])
                for address in addresses:
                    host = f"[{address}]" if ":" in address else address
                    listeners += [f"{host}:80", f"{host}:443"]
                    routes += [{"address": address, "hostname": name, "http": f"127.0.0.1:{18080 + slot}", "https": f"127.0.0.1:{18443 + slot}"}
                               for name in self.domains[cell]]
        self.replace("gateway.json", json.dumps({"schema_version": 1, "revision": self.revision, "generation_id": f"{self.revision:020d}-00112233",
                                                 "listeners": listeners, "routes": routes}))

    def listen(self, shared: list[str], quarantine: list[str]) -> None:
        lines = [f"cell-01 {address}" for address in sorted(shared)] + [f"cell-02 {address}" for address in sorted(quarantine)]
        self.replace("listen.txt", "".join(line + "\n" for line in lines))

    def start(self) -> None:
        run("docker", "network", "create", NETWORK)
        run("docker", "volume", "create", SOCKETS)
        run("docker", "run", "-d", "--name", HOST, "--network", NETWORK, "--cap-add", "NET_ADMIN",
            "--sysctl", "net.ipv6.conf.all.disable_ipv6=0", "--sysctl", "net.ipv4.ip_unprivileged_port_start=1024",
            "python:3.13-alpine", "sleep", "900")
        run("docker", "exec", "--privileged", HOST, "sh", "-c",
            "; ".join(f"ip addr add {a}/{128 if ':' in a else 32} dev lo" for a in SHARED + QUARANTINE))
        run("docker", "run", "-d", "--name", ORIGIN, "--network", NETWORK, "python:3.13-alpine", "python", "-c", ORIGIN_SERVER)
        self.publish_cells()
        for cell, name in CELLS.items():
            slot = int(cell[-2:])
            run("docker", "run", "-d", "--name", name, "--network", f"container:{HOST}", "--read-only",
                "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "SETGID", "--cap-add", "SETUID",
                "--cap-add", "NET_BIND_SERVICE", "--security-opt", "no-new-privileges:true",
                "--tmpfs", "/var/cache/nginx:rw,size=64m", "--tmpfs", "/var/lib/nginx/tmp:rw,noexec,nosuid,size=64m",
                "--tmpfs", "/usr/local/openresty/nginx/logs:rw,noexec,nosuid,size=16m", "--memory", "768m", "--cpus", "2", "--ulimit", "nofile=131072:131072",
                "-v", f"{SOCKETS}:/run/cdnfoundry-cells", "-v", f"{self.directory}:/var/lib/cdnfoundry/runtime:ro",
                *support.store_mount(self.directory),
                "-v", f"{self.directory / 'bootstrap.crt'}:/run/edge/tls.crt:ro", "-v", f"{self.directory / 'bootstrap.key'}:/run/edge/tls.key:ro",
                "-e", f"EDGE_CELL_NAME={cell}", "-e", f"EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/{cell}.json",
                "-e", f"EDGE_STATUS_TOKEN={TOKEN}", "-e", "EDGE_CELL_SOCKET_DIR=/run/cdnfoundry-cells",
                "-e", "EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS=127.0.0.1/32",
                "-e", f"EDGE_LOOPBACK_HTTP_PORT={18080 + slot}", "-e", f"EDGE_LOOPBACK_HTTPS_PORT={18443 + slot}",
                "-e", f"EDGE_LOOPBACK_STATUS_PORT={19080 + slot}",
                "--entrypoint", "/usr/local/bin/cdnfoundry-edge-host-network", support.RUNTIME_IMAGE,
                "/usr/local/openresty/bin/openresty", "-g", "daemon off;")
        for cell in CELLS:
            wait_for(f"{cell} to start", lambda cell=cell: cell_digest(cell) == digest([]))

    def start_gateway(self) -> None:
        run("docker", "run", "-d", "--name", GATEWAY, "--network", f"container:{HOST}", "--cap-drop", "ALL", "--cap-add", "NET_BIND_SERVICE",
            "-e", "GATEWAY_CONFIG_FILE=/runtime/gateway.json", "-e", "GATEWAY_STATE_DIR=/tmp/state", "-v", f"{self.directory}:/runtime:ro", GATEWAY_IMAGE)

    def stop(self) -> None:
        run("docker", "rm", "-f", GATEWAY, *CELLS.values(), ORIGIN, HOST, check=False)
        run("docker", "volume", "rm", SOCKETS, check=False)
        run("docker", "network", "rm", NETWORK, check=False)


def served_by(cell: str) -> list[dict]:
    """The access log lines of one cell (it logs to stdout because no Vector runs here)."""
    lines = run("docker", "logs", CELLS[cell]).stdout.splitlines()
    return [json.loads(line.split("cdnfoundry_edge: ")[-1]) for line in lines if line.startswith("{") and '"hostname"' in line]


def all_served() -> None:
    plan = [(a, h, "/", tls) for a in SHARED for h in ["shared.test"] for tls in (False, True)]
    plan += [(a, "bad.test", "/", tls) for a in QUARANTINE for tls in (False, True)]
    answers = requests(*plan)
    assert [a[0] for a in answers] == [200] * len(plan), list(zip(plan, answers))


def main() -> None:
    report: dict = {}
    with tempfile.TemporaryDirectory(prefix="cdnf-hostnet-") as temporary:
        host = Host(pathlib.Path(temporary))
        os.chmod(temporary, 0o777)
        try:
            host.stop()
            host.start()
            host.gateway_map(relaying=True)
            host.start_gateway()
            wait_for("the gateway to relay to the host network cells", lambda: gateway_metric("listeners") == 8)
            wait_for("relayed answers", lambda: (all_served(), True)[1])
            assert {entry["client_ip"] for entry in served_by("cell-01")} <= set(SHARED), "PROXY protocol from the loopback gateway"

            # The handover: a transfer the gateway is relaying must finish, and new requests move to the cells.
            slow = subprocess.Popen(["docker", "exec", HOST, "python", "-c", CLIENT, json.dumps([[SHARED[0], "shared.test", "/slow"]])], stdout=subprocess.PIPE, text=True)
            steady = subprocess.Popen(["docker", "exec", HOST, "python", "-c", STEADY, SHARED[0], "shared.test", "14"], stdout=subprocess.PIPE, text=True)
            time.sleep(2)
            host.gateway_map(relaying=False)
            host.listen(SHARED, QUARANTINE)
            wait_for("cell-01 to hold its addresses", lambda: cell_digest("cell-01") == digest(SHARED))
            wait_for("cell-02 to hold its addresses", lambda: cell_digest("cell-02") == digest(QUARANTINE))
            report["handover"] = json.loads(steady.communicate(timeout=60)[0])
            report["relayed_transfer_during_handover"] = json.loads(slow.communicate(timeout=60)[0])[0]
            assert report["relayed_transfer_during_handover"] == [200, 12000], report
            assert report["handover"]["longest_gap_seconds"] < 8, report
            assert gateway_metric("listeners") == 0
            all_served()

            sockets = listening()
            assert {f"{a}:{p}" for a in SHARED + QUARANTINE for p in (80, 443)} <= sockets, sockets
            internal = {s for s in sockets if int(s.rsplit(":", 1)[1]) in (8080, 8081, 8443, 8444, 9080, 9081, 9082)}
            assert not internal, f"a fixed cell port is open on the host: {internal}"
            exposed = {s for s in sockets if int(s.rsplit(":", 1)[1]) in (18081, 18082, 18444, 18445, 19081, 19082)}
            assert exposed and all(s.startswith("127.0.0.1:") for s in exposed), exposed
            report["direct_listeners"] = sorted(sockets)

            # Isolation: nothing sent to a quarantine address reaches the shared cell, whatever it asks for.
            time.sleep(2.5)  # the access log is flushed once a second
            before = len(served_by("cell-01"))
            plan = [(a, h, "/", tls) for a in QUARANTINE for h in ("shared.test", "bad.test", "unknown.test") for tls in (False, True) for _ in range(5)]
            answers = requests(*plan)
            time.sleep(2.5)
            assert served_by("cell-01")[before:] == [], f"quarantine traffic reached the shared cell: {served_by('cell-01')[before:][:2]}"
            for item, answer in zip(plan, answers):
                expected = 200 if item[1] == "bad.test" else (421 if not item[3] else "error")
                assert answer[0] == expected, (item, answer)
            crossed = requests(*[(SHARED[0], "bad.test"), (SHARED[0], "bad.test", "/", True)])
            assert crossed[0][0] == 421 and crossed[1][0] == "error", crossed
            report["quarantine_requests_checked"] = len(plan)

            # The origin, cache and WAF scoring hops run over unix sockets here.
            waf = requests((SHARED[0], "waf.test", "/page"), (SHARED[0], "waf.test", "/page"), (SHARED[0], "waf.test", "/?q=%3Cscript%3Ealert(1)%3C%2Fscript%3E%20UNION%20SELECT%201%2C2--"))
            assert [w[0] for w in waf] == [200, 200, 403], waf
            time.sleep(2.5)
            scored = [entry for entry in served_by("cell-01") if entry["hostname"] == "waf.test" and entry["status"] == 403]
            assert scored and scored[-1]["attack_score"] > 0, "the scoring listener was not reached"

            # The cells count client handshakes themselves once there is no gateway to do it: one client over its budget is
            # refused while another client of the same host is still served.
            flood = requests(*[(SHARED[0], "tight.test", "/", True)] * 12, (SHARED[1], "tight.test", "/", True))
            assert [f[0] for f in flood[:12]].count("error") >= 3 and flood[0][0] == 200 and flood[-1][0] == 200, flood

            # A changed domain is served without a reload; a reload only follows an address change.
            workers = lambda: sorted(line for line in run("docker", "top", CELLS["cell-01"], "-o", "pid,args").stdout.splitlines() if "nginx: worker" in line)
            before_workers = workers()
            host.domains["cell-01"].append("added.test")
            host.publish_cells()
            wait_for("the added domain", lambda: requests((SHARED[0], "added.test"))[0][0] == 200)
            assert workers() == before_workers, "a domain change reloaded the cell"

            # A takeover that cannot happen keeps what the cell holds.
            host.listen(SHARED + ["203.0.113.99"], QUARANTINE)
            wait_for("the refused address to be reported", lambda: "could not take its addresses" in run("docker", "logs", CELLS["cell-01"]).stderr)
            assert cell_digest("cell-01") == digest(SHARED)
            all_served()
            host.listen(SHARED, QUARANTINE)

            # Back to the gateway, the last valid path: the cells release, the gateway takes the addresses again.
            steady = subprocess.Popen(["docker", "exec", HOST, "python", "-c", STEADY, SHARED[0], "shared.test", "12"], stdout=subprocess.PIPE, text=True)
            time.sleep(2)
            host.gateway_map(relaying=True)
            host.listen([], [])
            wait_for("the gateway to listen again", lambda: gateway_metric("listeners") == 8 and cell_digest("cell-01") == digest([]) and cell_digest("cell-02") == digest([]))
            report["handback"] = json.loads(steady.communicate(timeout=60)[0])
            assert report["handback"]["longest_gap_seconds"] < 8, report
            wait_for("relayed answers again", lambda: (all_served(), True)[1])
            print(json.dumps(report))
            print("edge host network qualification passed")
        except BaseException:
            for name in (*CELLS.values(), GATEWAY):
                logs = run("docker", "logs", "--tail", "40", name, check=False)
                print(f"--- {name}\n{logs.stdout[-3000:]}\n{logs.stderr[-3000:]}", file=sys.stderr)
            raise
        finally:
            host.stop()
            # The cells and the store builder wrote as their own users.
            run("docker", "run", "--rm", "-v", f"{temporary}:/w", "python:3.13-alpine", "sh", "-c", "chmod -R a+rwX /w", check=False)


if __name__ == "__main__":
    main()
