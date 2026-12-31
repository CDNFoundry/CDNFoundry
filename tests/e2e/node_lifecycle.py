#!/usr/bin/env python3
"""Node lifecycle qualification on a disposable fleet under steady HTTP and DNS load (never run against production).

The scenario drives the real Fleet CLI (`node` and `object-store` commands) against a fleet you built for this run,
while load threads send HTTP, HTTPS and DNS queries over IPv4 and IPv6 the way a visitor does: they resolve the test
hostname at the public DNS addresses and connect to the addresses DNS returns. Any failed request fails the run.

  1. add a PoP (edge), re-role it to dns-edge and back, then remove it
  2. add a DNS node, then remove it
  3. add a hub (added to the plan with --draining), then remove it
  4. add an object-store node, then remove it (skipped when NODE_LIFECYCLE_OBJECT_STORE is unset)
  5. refusals: removing the last PoP and a nameserver holder exit with code 3 and change nothing
  6. a shared nameserver address served by three DNS nodes: record it, remove one node, then refuse to remove the next
     because only one other node would still serve it (skipped unless NODE_LIFECYCLE_SHARED_ADDRESS is set)

The nodes must already be in the plan (`add-node`), with the Fleet SSH key on each host and nothing installed on them.

Environment:
  FLEET_VAULT, CDNF_FLEET_PASSPHRASE_FILE         the disposable fleet's vault and its passphrase file
  NODE_LIFECYCLE_HOST                             a proxied test hostname that the fleet serves
  NODE_LIFECYCLE_DNS                              comma-separated public DNS addresses (IPv4 and IPv6) of the fleet
  NODE_LIFECYCLE_EDGE, NODE_LIFECYCLE_DNS_NODE, NODE_LIFECYCLE_HUB, NODE_LIFECYCLE_OBJECT_STORE   the nodes to change
  NODE_LIFECYCLE_COUNTRY, NODE_LIFECYCLE_CONTINENT   Geo-DNS codes for the new PoP and hub (default SG, AS)
  NODE_LIFECYCLE_LAST_POP, NODE_LIFECYCLE_NS1     optional: a sole-PoP fleet's PoP and the ns1 holder, for step 5
  NODE_LIFECYCLE_SHARED_ADDRESS, NODE_LIFECYCLE_SHARED_NODES   optional, step 6: an address whose routing is Anycast in the System DNS identity,
                                                  and three installed DNS nodes that serve it (neither holds ns1 or ns2), comma separated
  NODE_LIFECYCLE_CA                               optional CA bundle for HTTPS; without it HTTPS checks only the handshake
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLEET = [sys.executable, str(ROOT / "scripts/cdnfoundry-fleet")]
TIMEOUT = 5.0
INTERVAL = 0.2


@dataclass
class Counter:
    sent: int = 0
    failed: int = 0
    samples: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, ok: bool, detail: str) -> None:
        with self.lock:
            self.sent += 1
            if not ok:
                self.failed += 1
                if len(self.samples) < 20:
                    self.samples.append(f"{time.strftime('%H:%M:%S')} {detail}")


def resolve(name: str, server: str, rtype: str) -> list[str]:
    tcp = "+tcp" if rtype == "AAAA" else "+notcp"
    out = subprocess.run(["dig", "+short", "+time=2", "+tries=1", tcp, f"@{server}", name, rtype],
                         capture_output=True, text=True, timeout=TIMEOUT)
    if out.returncode != 0:
        raise OSError(f"dig @{server} {name} {rtype}: exit {out.returncode}")
    answers = []
    for line in out.stdout.split():
        try:
            answers.append(str(ipaddress.ip_address(line)))
        except ValueError:
            continue  # a CNAME on the way
    if not answers:
        raise OSError(f"dig @{server} {name} {rtype}: no address")
    return answers


def http_once(host: str, address: str, tls: bool, ca: str | None) -> None:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as raw:
        raw.settimeout(TIMEOUT)
        raw.connect((address, 443 if tls else 80))
        sock: socket.socket = raw
        if tls:
            context = ssl.create_default_context(cafile=ca) if ca else ssl._create_unverified_context()  # noqa: S323
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            sock = context.wrap_socket(raw, server_hostname=host)
        sock.sendall(f"GET / HTTP/1.1\r\nHost: {host}\r\nUser-Agent: cdnf-node-lifecycle\r\nConnection: close\r\n\r\n".encode())
        head = sock.recv(64).decode(errors="replace")
    if not head.startswith("HTTP/1.1 "):
        raise OSError(f"no HTTP status line: {head[:40]!r}")
    status = int(head.split()[1])
    if status >= 500:
        raise OSError(f"status {status}")


def dns_load(host: str, servers: list[str], counter: Counter, stop: threading.Event) -> None:
    while not stop.is_set():
        for server in servers:
            for rtype in ("A", "AAAA"):
                try:
                    resolve(host, server, rtype)
                    counter.record(True, "")
                except (OSError, subprocess.SubprocessError) as exc:
                    counter.record(False, f"DNS {rtype} @{server}: {exc}")
        stop.wait(INTERVAL)


def http_load(host: str, servers: list[str], rtype: str, tls: bool, ca: str | None, counter: Counter, stop: threading.Event) -> None:
    turn = 0
    while not stop.is_set():
        server = servers[turn % len(servers)]
        turn += 1
        try:
            addresses = resolve(host, server, rtype)
        except (OSError, subprocess.SubprocessError):
            stop.wait(INTERVAL)
            continue  # counted by the DNS thread; a visitor would retry another nameserver
        address = addresses[turn % len(addresses)]
        try:
            http_once(host, address, tls, ca)
            counter.record(True, "")
        except (OSError, ssl.SSLError) as exc:
            counter.record(False, f"{'HTTPS' if tls else 'HTTP'} {address}: {exc}")
        stop.wait(INTERVAL)


def fleet(*args: str, expect: int = 0) -> str:
    command = FLEET + list(args) + ["--vault", os.environ["FLEET_VAULT"]] + ([] if args[1] == "plan" else ["--yes"])
    print("$", " ".join(command[1:]), flush=True)
    started = time.monotonic()
    result = subprocess.run(command, capture_output=True, text=True, timeout=7200)
    print(result.stdout.rstrip(), f"\n  ({time.monotonic() - started:.0f} s, exit {result.returncode})", flush=True)
    if result.returncode != expect:
        raise SystemExit(f"FAIL: expected exit {expect}\n{result.stderr[-2000:]}")
    return result.stdout


def main() -> int:
    host = os.environ["NODE_LIFECYCLE_HOST"]
    servers = [s.strip() for s in os.environ["NODE_LIFECYCLE_DNS"].split(",") if s.strip()]
    if not any(":" in s for s in servers) or all(":" in s for s in servers):
        raise SystemExit("NODE_LIFECYCLE_DNS needs IPv4 and IPv6 addresses")
    country = os.environ.get("NODE_LIFECYCLE_COUNTRY", "SG")
    continent = os.environ.get("NODE_LIFECYCLE_CONTINENT", "AS")
    ca = os.environ.get("NODE_LIFECYCLE_CA")
    counters = {name: Counter() for name in ("dns", "http4", "http6", "https4", "https6")}
    stop = threading.Event()
    threads = [threading.Thread(target=dns_load, args=(host, servers, counters["dns"], stop), daemon=True)]
    for name, rtype, tls in (("http4", "A", False), ("http6", "AAAA", False), ("https4", "A", True), ("https6", "AAAA", True)):
        threads.append(threading.Thread(target=http_load, args=(host, servers, rtype, tls, ca, counters[name], stop), daemon=True))
    for thread in threads:
        thread.start()
    time.sleep(10)  # a baseline before any change: a failure here is the fleet, not the lifecycle

    steps: list[tuple[str, float]] = []

    def step(label: str, *args: str, expect: int = 0) -> None:
        started = time.monotonic()
        fleet(*args, expect=expect)
        steps.append((label, time.monotonic() - started))

    edge = os.environ.get("NODE_LIFECYCLE_EDGE")
    if edge:
        step("plan add PoP", "node", "plan", "--change", "add", "--node", edge)
        step("add PoP", "node", "add", "--node", edge, "--country", country, "--continent", continent)
        step("PoP to dns-edge", "node", "change-role", "--node", edge, "--role", "dns-edge")
        step("dns-edge to PoP", "node", "change-role", "--node", edge, "--role", "edge")
        step("remove PoP", "node", "remove", "--node", edge)
    dns = os.environ.get("NODE_LIFECYCLE_DNS_NODE")
    if dns:
        step("add DNS node", "node", "add", "--node", dns)
        step("remove DNS node", "node", "remove", "--node", dns)
    hub = os.environ.get("NODE_LIFECYCLE_HUB")
    if hub:
        step("add hub", "node", "add", "--node", hub, "--country", country, "--continent", continent)
        step("remove hub", "node", "remove", "--node", hub)
    store = os.environ.get("NODE_LIFECYCLE_OBJECT_STORE")
    if store:
        step("add object-store node", "object-store", "add", "--node", store)
        step("remove object-store node", "object-store", "remove", "--node", store)
    if os.environ.get("NODE_LIFECYCLE_LAST_POP"):
        step("refuse last PoP", "node", "remove", "--node", os.environ["NODE_LIFECYCLE_LAST_POP"], expect=3)
    if os.environ.get("NODE_LIFECYCLE_NS1"):
        step("refuse ns1 holder", "node", "remove", "--node", os.environ["NODE_LIFECYCLE_NS1"], expect=3)

    shared = os.environ.get("NODE_LIFECYCLE_SHARED_ADDRESS")
    if shared:
        nodes = [n.strip() for n in os.environ.get("NODE_LIFECYCLE_SHARED_NODES", "").split(",") if n.strip()]
        if len(nodes) != 3:
            raise SystemExit("NODE_LIFECYCLE_SHARED_NODES needs three DNS nodes")
        step("record shared address", "node", "nameservers", "--address", shared, "--nodes", ",".join(nodes))
        step("remove a node behind the shared address", "node", "remove", "--node", nodes[0])
        step("refuse the removal that leaves one node", "node", "remove", "--node", nodes[1], expect=3)

    time.sleep(10)
    stop.set()
    for thread in threads:
        thread.join(timeout=TIMEOUT * 4)
    report = {"steps": [{"step": label, "seconds": round(seconds)} for label, seconds in steps],
              "load": {name: {"sent": c.sent, "failed": c.failed, "samples": c.samples} for name, c in counters.items()}}
    print(json.dumps(report, indent=2))
    failed = sum(c.failed for c in counters.values())
    if failed or any(c.sent == 0 for c in counters.values()):
        print(f"FAIL: {failed} failed requests, or a load thread sent nothing")
        return 1
    print("PASS: every change finished with zero failed requests over IPv4 and IPv6")
    return 0


if __name__ == "__main__":
    sys.exit(main())
