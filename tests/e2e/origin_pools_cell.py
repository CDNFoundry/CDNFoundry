#!/usr/bin/env python3
"""Real edge cell and origin pools, with real origins over IPv4 and IPv6.

No control plane runs: the cell works from the runtime file alone, as it does while the control plane is down. Origins are
failed, slowed, stopped and recovered, and each step checks where the requests went and that visitors saw no error. Country
steering reads a generated GeoIP database, and HTTPS origins are verified against a certificate authority made for the run.

CDNF_COMPARE=1 also measures the cell processor time per request for a single origin and for a checked pool. That is a
short local comparison, not the performance gate, which needs the benchmark host.
"""

import collections
import json
import os
import pathlib
import re
import statistics
import subprocess
import tempfile
import time

from ip_lists_cell import write_runtime
from managed_waf import IMAGE, host, run
from mmdb_fixture import write_mmdb

PYTHON = os.environ.get("CDNF_CLIENT_IMAGE", "python:3.13-alpine3.22")
RUN_ID = f"cdnf-e2e-pools-{os.getpid()}"
CELL, NETWORK = f"{RUN_ID}-cell", f"{RUN_ID}-net"
# (IPv4, IPv6) of each origin on a private network made for this test.
ADDRESSES = {name: (f"10.231.77.{10 + index}", f"fd77:cd17::{10 + index}") for index, name in enumerate("abc")}
ALLOWLIST = ["10.231.77.0/24", "fd77:cd17::/64"]
# Visitor addresses the generated database places. An address it does not hold has an unknown location.
SINGAPORE, FRANKFURT, ELSEWHERE = "203.0.113.7", "198.51.100.9", "192.0.2.44"
ORIGIN_NAME = "secure.origin.test"

# An origin that names itself. /tmp/fail makes only its health path fail; /tmp/slow only slows its health path.
SERVER = r"""
import http.server, os, socket, ssl, sys, threading, time
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        status = 200
        if self.path == "/healthz":
            if os.path.exists("/tmp/slow"): time.sleep(0.4)
            if os.path.exists("/tmp/fail"): status = 500
        body = sys.argv[1].encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args): pass
class Server(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6
    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()
secure = Server(("::", 443), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/origin.crt", "/origin.key")
secure.socket = context.wrap_socket(secure.socket, server_side=True)
threading.Thread(target=secure.serve_forever, daemon=True).start()
Server(("::", 80), Handler).serve_forever()
"""


def origin(name: str, family: int = 4, weight: int = 1, address: str | None = None) -> dict:
    return {"host": address or ADDRESSES[name][0 if family == 4 else 1], "port": 80, "scheme": "http", "host_header": "origin.test",
            "sni": None, "verify_tls": False, "connect_timeout_ms": 500, "response_timeout_ms": 2000, "retry_count": 0,
            "websocket": False, "weight": weight, "private_allowlist": ALLOWLIST, "blocked_networks": [], "blocked_addresses": []}


def secure(name: str, verify: bool = True, server_name: str = ORIGIN_NAME) -> dict:
    return {**origin(name), "scheme": "https", "port": 443, "sni": server_name, "verify_tls": verify}


def check(hold: int = 4) -> dict:
    return {"path": "/healthz", "interval_seconds": 1, "failure_threshold": 2, "recovery_threshold": 2, "hold_down_seconds": hold}


def hostname(identifier: int, balancing: dict | None) -> dict:
    config = host("off", False, 0, ADDRESSES["a"][0])
    config["domain"], config["domain_id"] = f"d{identifier}.pool.test", identifier
    config["security"]["limits"].update({"requests_per_second": 100000, "request_burst": 100000})
    config["origin"]["private_allowlist"] = ALLOWLIST
    if balancing:
        config["load_balancing"] = balancing
    return config


def behind_proxy(config: dict) -> dict:
    """The visitor is the address a trusted proxy in front of the cell forwards."""
    config["security"]["trusted_proxy_cidrs"] = ["127.0.0.0/8"]
    return config


def configuration() -> dict:
    hosts = {
        "single.pool.test": hostname(900, None),
        "weighted.pool.test": hostname(901, {"pools": [{"id": 1, "origins": [origin("a", 4, 3), origin("b", 6, 1)]}]}),
        "checked.pool.test": hostname(902, {"pools": [
            {"id": 2, "health_check": check(), "origins": [origin("a", 4), origin("b", 6)]},
            {"id": 3, "health_check": check(), "origins": [origin("c", 4)]},
        ]}),
        # An address nothing listens on, and one the destination check refuses: neither ever answers.
        "passive.pool.test": hostname(903, {"pools": [{"id": 4, "origins": [origin("a", 6), origin("a", address="10.231.77.99")]}]}),
        "blocked.pool.test": hostname(904, {"pools": [{"id": 5, "health_check": check(), "origins": [
            origin("b", 4), origin("a", address="127.0.0.1"), origin("a", address="::1"), origin("a", address="169.254.169.254")]}]}),
        "latency.pool.test": hostname(905, {"pools": [{"id": 6, "steering": "latency", "health_check": check(), "origins": [
            origin("a", 4), origin("b", 6)]}]}),
        "country.pool.test": behind_proxy(hostname(907, {"countries": {"SG": 8}, "continents": {"EU": 9}, "pools": [
            {"id": 10, "origins": [origin("c")]}, {"id": 8, "origins": [origin("a")]}, {"id": 9, "origins": [origin("b")]}]})),
        # Origin a holds a certificate of the test authority, origin b one that nothing trusts.
        "verified.pool.test": hostname(908, {"pools": [{"id": 11, "health_check": check(), "origins": [secure("a"), secure("b")]},
                                                      {"id": 12, "origins": [origin("c")]}]}),
        "unverified.pool.test": hostname(909, {"pools": [{"id": 13, "health_check": check(), "origins": [secure("b", verify=False)]}]}),
        "misnamed.pool.test": hostname(910, {"pools": [
            {"id": 14, "health_check": check(), "origins": [secure("a", server_name="other.origin.test")]},
            {"id": 15, "origins": [origin("c")]}]}),
        "untrusted.pool.test": hostname(911, {"pools": [{"id": 16, "origins": [secure("b"), secure("a")]}]}),
        "sticky.pool.test": hostname(906, {"affinity": True, "pools": [{"id": 7, "origins": [origin("a"), origin("b"), origin("c")]}]}),
    }
    return hosts


def answers(name: str, count: int = 40, visitor: str | None = None) -> collections.Counter:
    """Who answered `count` requests; "error" for a request the visitor saw fail."""
    forwarded = f'--header="X-Forwarded-For: {visitor}" ' if visitor else ""
    script = f'for i in $(seq {count}); do wget -T 5 -qO- --header="Host: {name}" {forwarded}http://127.0.0.1:8080/ 2>/dev/null || printf error; echo; done'
    return collections.Counter(line for line in run("docker", "exec", CELL, "sh", "-c", script).stdout.split("\n") if line)


def until(name: str, expected: set, timeout: float = 30, count: int = 20) -> collections.Counter:
    deadline = time.monotonic() + timeout
    while True:
        seen = answers(name, count)
        if set(seen) == expected:
            return seen
        assert time.monotonic() < deadline, f"{name}: expected {expected}, still {seen}"
        time.sleep(1)


def transition(name: str) -> str:
    output = run("docker", "exec", CELL, "sh", "-c", f'wget -T 5 -S -qO /dev/null --header="Host: {name}" http://127.0.0.1:8080/', check=False)
    found = re.search(r"X-CDNF-Origin-Transition: (\S+)", output.stderr)
    return found.group(1) if found else ""


def certificates(directory: pathlib.Path) -> None:
    """An authority and the origin certificate it signs, and a second certificate that nothing trusts."""
    san = directory / "san.cnf"
    san.write_text(f"subjectAltName=DNS:{ORIGIN_NAME}\n")
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=Pool test authority",
        "-keyout", str(directory / "ca.key"), "-out", str(directory / "ca.crt"))
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={ORIGIN_NAME}",
        "-keyout", str(directory / "good.key"), "-out", str(directory / "good.csr"))
    run("openssl", "x509", "-req", "-in", str(directory / "good.csr"), "-CA", str(directory / "ca.crt"), "-CAkey",
        str(directory / "ca.key"), "-CAcreateserial", "-days", "1", "-extfile", str(san), "-out", str(directory / "good.crt"))
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", f"/CN={ORIGIN_NAME}",
        "-addext", f"subjectAltName=DNS:{ORIGIN_NAME}", "-keyout", str(directory / "rogue.key"), "-out", str(directory / "rogue.crt"))
    for item in ("ca.crt", "good.crt", "good.key", "rogue.crt", "rogue.key"):
        (directory / item).chmod(0o644)


def mark(name: str, flag: str, on: bool) -> None:
    run("docker", "exec", f"{RUN_ID}-{name}", "sh", "-c", f"{'touch' if on else 'rm -f'} /tmp/{flag}")


def cpu_microseconds() -> int:
    stat = run("docker", "exec", CELL, "cat", "/sys/fs/cgroup/cpu.stat").stdout
    return int(re.search(r"^usage_usec (\d+)", stat, re.M).group(1))


def compare() -> None:
    requests, rounds = 150, 7
    variants = {"single origin": "single.pool.test", "checked pool": "checked.pool.test"}
    samples: dict[str, list[float]] = {label: [] for label in variants}
    for round_number in range(rounds + 1):
        for label, name in variants.items():
            time.sleep(3)  # empties the per-address request bucket
            before = cpu_microseconds()
            assert "error" not in answers(name, requests)
            if round_number:
                samples[label].append((cpu_microseconds() - before) / requests)
    for label, values in samples.items():
        print(f"local comparison, {label}: median {statistics.median(values):.0f} us of cell CPU per request "
              f"(range {min(values):.0f} to {max(values):.0f}, {rounds} rounds of {requests}, includes the client in the container)")


def scenario() -> None:
    # The cell admits one address 100 requests a second with a burst of 200, so the sample stays within one burst.
    seen = answers("weighted.pool.test", 180)
    assert set(seen) == {"a", "b"} and 112 <= seen["a"] <= 158, f"weights 3 to 1: {seen}"
    print(f"weighted: {dict(seen)}")

    # The visitor's country, then continent, picks the pool; anyone else gets the default.
    for visitor, expected in ((SINGAPORE, "a"), (FRANKFURT, "b"), (ELSEWHERE, "c"), (None, "c")):
        seen = answers("country.pool.test", 20, visitor)
        assert seen == {expected: 20}, f"visitor {visitor}: {seen}"
    print("country: Singapore, Frankfurt and unknown visitors each reached their pool")

    # An origin whose certificate is not trusted fails the check and gets no visitor; the trusted one keeps serving, which
    # also shows that the check itself verifies a good certificate.
    until("verified.pool.test", {"a"})
    time.sleep(5)
    assert answers("verified.pool.test", 40) == {"a": 40}
    # Without verification the same certificate is accepted.
    until("unverified.pool.test", {"b"})
    time.sleep(5)
    assert answers("unverified.pool.test", 20) == {"b": 20}
    # A certificate for another name is refused by the check, so the next pool serves and the response says so.
    until("misnamed.pool.test", {"c"})
    assert transition("misnamed.pool.test") == "pool_fallback"
    # Without a check the proxy itself refuses the untrusted origin, and failed requests leave it out.
    refused = answers("untrusted.pool.test", 30)
    assert set(refused) <= {"a", "error"}, f"an untrusted origin never answers: {refused}"
    assert answers("untrusted.pool.test", 30) == {"a": 30}
    print("verified origins: untrusted and misnamed certificates refused by the check and by the proxy")

    seen = answers("sticky.pool.test", 30)
    assert len(seen) == 1 and "error" not in seen, f"one visitor keeps one origin: {seen}"

    # Failed requests leave a dead origin out without any health check.
    answers("passive.pool.test", 30)
    seen = answers("passive.pool.test", 30)
    assert set(seen) == {"a"}, f"the dead origin is left out: {seen}"

    # Refused destinations are never contacted, in either family, and are left out by the check.
    until("blocked.pool.test", {"b"}, count=30)

    until("checked.pool.test", {"a", "b"})
    time.sleep(3)
    # A failing health path takes the origin out although it still answers visitors: no visitor sees an error.
    mark("a", "fail", True)
    until("checked.pool.test", {"b"})
    assert answers("checked.pool.test", 40) == {"b": 40}
    mark("a", "fail", False)
    recovered = time.monotonic()
    until("checked.pool.test", {"a", "b"})
    print(f"checked: an origin returned {time.monotonic() - recovered:.0f} s after it recovered")

    # A whole pool down: the next pool serves.
    mark("a", "fail", True)
    mark("b", "fail", True)
    until("checked.pool.test", {"c"})
    assert transition("checked.pool.test") == "pool_fallback"
    # Everything down: the configured order is still tried, so origins that answer visitors keep serving them.
    mark("c", "fail", True)
    until("checked.pool.test", {"a", "b"})
    assert transition("checked.pool.test") == "pool_down"
    for name in "abc":
        mark(name, "fail", False)

    # A stopped origin, checked over IPv6: it is left out before the next visitors arrive.
    until("checked.pool.test", {"a", "b"})
    run("docker", "stop", "-t", "1", f"{RUN_ID}-b")
    # Two failed checks. A stopped origin answers nothing, and each round of checks waits its 3 seconds for every such one.
    time.sleep(15)
    assert answers("checked.pool.test", 40) == {"a": 40}
    run("docker", "start", f"{RUN_ID}-b")
    until("checked.pool.test", {"a", "b"})

    # Latency: all requests go to the faster origin, and move only when the other one is clearly faster.
    mark("a", "slow", True)
    until("latency.pool.test", {"b"})
    mark("a", "slow", False)
    mark("b", "slow", True)
    until("latency.pool.test", {"a"}, timeout=45)
    mark("b", "slow", False)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-pools-") as directory:
        temporary = pathlib.Path(directory)
        temporary.chmod(0o755)
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=pool.test",
            "-keyout", str(temporary / "tls.key"), "-out", str(temporary / "tls.crt"))
        for item in (temporary / "tls.key", temporary / "tls.crt"):
            item.chmod(0o644)
        (temporary / "origin.py").write_text(SERVER)
        (temporary / "origin.py").chmod(0o644)
        certificates(temporary)
        write_mmdb(temporary / "geo.mmdb", {address: {"country": {"iso_code": country}, "continent": {"code": continent}}
                   for address, country, continent in ((SINGAPORE, "SG", "AS"), (FRANKFURT, "DE", "EU"))}, "CDNFoundry-Test-City")
        (temporary / "geo.mmdb").chmod(0o644)
        try:
            run("docker", "network", "create", "--internal", "--ipv6", "--subnet", "10.231.77.0/24", "--subnet", "fd77:cd17::/64", NETWORK)
            for name, (ipv4, ipv6) in ADDRESSES.items():
                run("docker", "run", "-d", "--name", f"{RUN_ID}-{name}", "--network", NETWORK, "--ip", ipv4, "--ip6", ipv6,
                    "--memory", "128m", "--cpus", "0.5", "-v", f"{temporary / 'origin.py'}:/origin.py:ro",
                    "-v", f"{temporary / ('rogue' if name == 'b' else 'good')}.crt:/origin.crt:ro",
                    "-v", f"{temporary / ('rogue' if name == 'b' else 'good')}.key:/origin.key:ro", PYTHON, "python3", "/origin.py", name)
            write_runtime(temporary / "active.json", configuration(), {}, "e2e-pools-1", 1)
            run("docker", "run", "-d", "--name", CELL, "--network", NETWORK, "--memory", "1g", "--cpus", "2",
                "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", "EDGE_STATUS_TOKEN=e2e",
                "-e", "GEOIP_DATABASE=/var/lib/cdnfoundry/runtime/geo.mmdb",
                "-v", f"{temporary / 'ca.crt'}:/etc/ssl/certs/ca-certificates.crt:ro",
                "-v", f"{temporary}:/var/lib/cdnfoundry/runtime:ro",
                "-v", f"{temporary / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{temporary / 'tls.key'}:/run/edge/tls.key:ro",
                "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", IMAGE)
            deadline = time.monotonic() + 90
            while answers("single.pool.test", 1) != {"a": 1}:
                assert time.monotonic() < deadline, "the cell did not start\n" + run("docker", "logs", CELL, check=False).stderr[-4000:]
                time.sleep(1)
            scenario()
            if os.environ.get("CDNF_COMPARE") == "1":
                compare()
            output = run("docker", "logs", CELL).stderr
            assert "attempt to" not in output and "stack traceback" not in output and "health checks failed" not in output, output[-4000:]
        except BaseException:
            print(run("docker", "logs", "--tail", "80", CELL, check=False).stderr[-6000:])
            raise
        finally:
            run("docker", "rm", "-f", "-v", CELL, *[f"{RUN_ID}-{name}" for name in ADDRESSES], check=False)
            run("docker", "network", "rm", NETWORK, check=False)
    print("e2e origin pools runtime qualification passed")


if __name__ == "__main__":
    main()
