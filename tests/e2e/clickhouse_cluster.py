#!/usr/bin/env python3
"""The ClickHouse cluster and telemetry through the hubs, on real containers driven by the Fleet lifecycle.

Fleet renders the bundles of a small fleet and each host's telemetry services run from its own bundle on one private
Docker network, with the host's private address. The real `clickhouse` lifecycle turns a single server that already holds
rows into a cluster, adds a replica and a second shard, replaces a Keeper member, turns the cluster off and on again; one
edge collector sends through two hubs. A replica, a Keeper member, a hub and then every ClickHouse server are stopped
while events keep arriving, and afterwards every request must be counted exactly once, in the rollups and in the raw
rows. At the end the control plane's own analytics code reads the cluster, and finds it unavailable when it is stopped.

Each ClickHouse server is held to 1 GB. It needs about 4 GB of memory and takes fifteen minutes or more. The development stack is never touched. Run from the
repository root:

    python3 tests/e2e/clickhouse_cluster.py
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import clickhouse_cluster as cluster, hub_telemetry  # noqa: E402
from cdnfoundry_fleet.cli import parse_env  # noqa: E402
from cdnfoundry_fleet.clickhouse_cluster_ops import ClickHouseOps  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402
from cdnfoundry_fleet.render import Renderer  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402

SUFFIX = uuid.uuid4().hex[:6]
NETWORK = f"cdnf-chc-{SUFFIX}"
SUBNET = f"10.231.{random.randint(1, 250)}"
RELAY_IMAGE = "nginx:1.30.3-alpine"
KEPT = ("clickhouse", "clickhouse-migrate", "clickhouse-keeper", "clickhouse-router", "vector", "telemetry-relay", "telemetry-hub")
NODES = {
    "control-1": ("control", "global", 10), "ch-1": ("clickhouse", "eu", 11), "ch-2": ("clickhouse", "ap", 12),
    "ck-1": ("clickhouse-keeper", "eu", 21), "ck-2": ("clickhouse-keeper", "ap", 22), "ck-3": ("clickhouse-keeper", "us", 23),
    "ck-4": ("clickhouse-keeper", "eu", 24), "hub-a": ("hub", "eu", 31), "hub-b": ("hub", "eu", 32), "edge-1": ("edge", "eu", 40),
}
DOMAINS = list(range(701, 709))
NUDGE_DOMAIN = 990


def sh(*command: str, check: bool = True, cwd: Path | None = None, env: dict | None = None, stdin: str | None = None, timeout: int = 900) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(command)[:300]}\n{result.stdout[-2000:]}\n{result.stderr[-4000:]}")
    return result.stdout


class Fleet:
    """Each host is a Compose project on the shared network, deployed from the bundle Fleet renders for it."""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.nudges = 0
        self.store = FleetState(work / "state")
        with self.store.locked():
            self.store.init({"operator_domain": "ops.example.com", "platform_domain": "example.net", "release": "v1.2.1", "acme_email": "ops@example.com"})
            for name, (role, region, last) in NODES.items():
                self.store.add_node(self.store.load(), {"name": name, "role": role, "region": region, "location": name, "bind_ipv4": "0.0.0.0",
                                                        "public_ipv4": f"192.0.2.{last}", "private_address": f"{SUBNET}.{last}"})
        self.store.configure_feature(self.store.load(), "monitoring", {"mode": "colocated"})
        self.renderer = Renderer(ROOT, self.store, work / "bundles")
        self.deployed = work / "deployed"

    def project(self, node: str) -> str:
        return f"chc{SUFFIX}-{node}"

    def render(self) -> None:
        self.renderer.render(self.store.load())

    def push(self, node: str, *, render: bool = True) -> None:
        if render:
            self.render()
        target = self.deployed / node
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(self.work / "bundles" / node, target)
        compose = yaml.safe_load((target / "compose.yml").read_text(encoding="utf-8"))
        services = {name: service for name, service in compose["services"].items() if name in KEPT}
        for name, service in services.items():
            for key in ("ports", "profiles", "depends_on"):
                service.pop(key, None)
            networks = service.get("networks")
            aliases = [a for value in (networks.values() if isinstance(networks, dict) else []) for a in (value or {}).get("aliases", [])]
            attached = {"aliases": aliases} if aliases else {}
            last = NODES[node][2]
            if name in {"clickhouse", "clickhouse-keeper", "telemetry-hub"}:
                attached["ipv4_address"] = f"{SUBNET}.{last}"
            service["networks"] = {NETWORK: attached}
            if name in {"clickhouse-router", "telemetry-relay"}:
                service["image"] = RELAY_IMAGE
            if name in {"clickhouse-keeper", "vector", "telemetry-hub"}:
                service["mem_limit"] = "512m"
            if name == "clickhouse":
                service["mem_limit"] = "1g"  # the product default is larger than a shared test machine can give each server
            if name == "vector":
                service["ports"] = ["127.0.0.1::8686"]
        volumes = {source for service in services.values() for source in
                   (str(v).split(":", 1)[0] for v in service.get("volumes", [])) if not source.startswith((".", "/"))}
        document = {"services": services, "networks": {NETWORK: {"external": True}}, "volumes": {name: {} for name in volumes}}
        (target / "compose.yml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    def shell(self, node: str, command: str) -> str:
        return sh("bash", "-c", command, cwd=self.deployed / node, env={**os.environ, "COMPOSE_PROJECT_NAME": self.project(node)})

    def services(self, node: str) -> list[str]:
        path = self.deployed / node / "compose.yml"
        return list(yaml.safe_load(path.read_text(encoding="utf-8"))["services"]) if path.exists() else []

    def start(self, node: str) -> None:
        """What start.sh does for the telemetry services of a host."""
        running = [name for name in self.services(node) if name != "clickhouse-migrate"]
        if running:
            self.shell(node, f"docker compose --env-file .env.prod up -d --wait --wait-timeout 600 {' '.join(running)}")
        if "clickhouse-migrate" in self.services(node):
            self.shell(node, "docker compose --env-file .env.prod run --rm --no-deps -T clickhouse-migrate </dev/null")

    def run(self, node: str, command: str) -> str:
        if command == "./firewall.sh":
            return ""
        if command == "./validate.sh && ./start.sh":
            self.start(node)
            return ""
        return self.shell(node, command)

    def apply_config(self) -> None:
        self.render()
        order = sorted(NODES, key=lambda n: ({"clickhouse-keeper": 0, "clickhouse": 1, "hub": 2, "edge": 3}.get(NODES[n][0], 4), n))
        for node in order:
            if self.store.load()["nodes"][node].get("enabled", True):
                self.push(node, render=False)
                self.start(node)

    def ops(self) -> ClickHouseOps:
        return ClickHouseOps(self.store, self.work, run=self.run, push=self.push, apply_config=self.apply_config,
                             installed=lambda: set(NODES), say=lambda message: print(message, flush=True))

    def down(self) -> None:
        for node in NODES:
            sh("bash", "-c", f"docker ps -aq --filter label=com.docker.compose.project={self.project(node)} | xargs -r docker rm -f -v", check=False)
            sh("bash", "-c", f"docker volume ls -q --filter label=com.docker.compose.project={self.project(node)} | xargs -r docker volume rm", check=False)
        sh("docker", "network", "rm", NETWORK, check=False)

    # -- ClickHouse and events -------------------------------------------------------------------------

    def query(self, node: str, sql: str, user: str = "cdnf") -> str:
        key = {"cdnf": "CLICKHOUSE_PASSWORD", "cdnf_reader": "CLICKHOUSE_READER_PASSWORD", "cdnf_ingest": "CLICKHOUSE_INGEST_PASSWORD"}[user]
        password = parse_env(self.deployed / node / ".env.prod")[key]
        return sh("docker", "compose", "--env-file", ".env.prod", "exec", "-T", "clickhouse", "clickhouse-client", "--user", user, "--password", password, "-q", sql,
                  cwd=self.deployed / node, env={**os.environ, "COMPOSE_PROJECT_NAME": self.project(node)}).strip()

    def totals(self, node: str) -> dict:
        out = {}
        for label, sql in (("hourly", "SELECT domain_id, sum(requests) FROM cdnf.edge_hourly WHERE domain_id IN ({wanted}) GROUP BY domain_id ORDER BY domain_id"),
                           ("usage", "SELECT domain_id, sum(requests) FROM cdnf.edge_usage_5m WHERE domain_id IN ({wanted}) GROUP BY domain_id ORDER BY domain_id"),
                           ("rows", "SELECT domain_id, count() FROM cdnf.edge_events WHERE domain_id IN ({wanted}) GROUP BY domain_id ORDER BY domain_id")):
            out[label] = {int(a): int(b) for a, b in (line.split("\t") for line in self.query(node, sql.format(wanted=",".join(map(str, DOMAINS)))).splitlines())}
        return out

    def send(self, expected: dict, batches: int = 1) -> None:
        """Post count records and raw rows to the edge collector, and add what they stand for to `expected`."""
        for _ in range(batches):
            now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            events = []
            for domain in DOMAINS:
                base = {"occurred_at": now, "domain_id": domain, "hostname": f"d{domain}.example.test", "method": "GET", "path": "/",
                        "status": 200, "cache_status": "HIT", "client_ip": "203.0.113.9", "country": "SG", "continent": "AS",
                        "security_action": "allow"}
                # Two equal count records: both must be stored. The request rows are samples the records already count.
                events += [{**base, "event_type": "request_count", "requests": 5}] * 2
                events += [{**base, "event_type": "request", "counted": 1}] * 3
                expected["hourly"][domain] = expected["hourly"].get(domain, 0) + 10
                expected["usage"][domain] = expected["usage"].get(domain, 0) + 10
                expected["rows"][domain] = expected["rows"].get(domain, 0) + 3
            self.post(events)

    def post(self, events: list) -> None:
        port = self.shell("edge-1", "docker compose --env-file .env.prod port vector 8686").strip().rsplit(":", 1)[1]
        token = parse_env(self.deployed / "edge-1" / ".env.prod")["EDGE_STATUS_TOKEN"]
        authorization = "Basic " + base64.b64encode(f"cdnf:{token}".encode()).decode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/", data=json.dumps(events).encode(),
                                         headers={"Authorization": authorization, "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            assert response.status == 200, response.status

    def exact(self, expected: dict, label: str, node: str = "control-1", timeout: int = 420) -> None:
        """Counts must be equal. Request rows are stored at least once: a batch sent again can store them twice."""
        def settled(found: dict) -> bool:
            return (found.get("hourly") == expected["hourly"] and found.get("usage") == expected["usage"]
                    and set(found.get("rows", {})) == set(expected["rows"]) and all(found["rows"][k] >= v for k, v in expected["rows"].items()))

        deadline = time.time() + timeout
        nudge = time.time() + 90
        found: dict = {}
        while time.time() < deadline:
            if time.time() > nudge:
                self.nudge()
                nudge = time.time() + 90
            try:
                found = self.totals(node)
            except RuntimeError as exc:
                found = {"error": str(exc)[-300:]}
            if settled(found):
                break
            time.sleep(5)
        assert settled(found), f"{label}: expected {expected}\nfound {found}"
        time.sleep(12)  # a late second delivery would show now
        again = self.totals(node)
        assert settled(again), f"{label}: counts changed after settling: {again}"
        twice = sum(again["rows"].values()) - sum(expected["rows"].values())
        print(f"PASS exact counts: {label}: {sum(expected['hourly'].values())} requests, {sum(expected['rows'].values())} request rows sent, {twice} stored twice", flush=True)

    def nudge(self) -> None:
        """A collector's disk buffer can keep its last write until the next one arrives. Send one event of a domain
        that no count looks at, and say so: an idle test would otherwise wait for traffic that a real host always has."""
        self.nudges += 1
        print("  nudging the collectors with one unrelated event", flush=True)
        event = {"occurred_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "domain_id": NUDGE_DOMAIN,
                 "hostname": "n.example.test", "event_type": "request", "counted": 1, "status": 200, "security_action": "allow"}
        self.post([event, {**event, "event_type": "request_count", "requests": 1}])

    def container(self, node: str, action: str, service: str) -> None:
        self.shell(node, f"docker compose --env-file .env.prod {action} {service}")


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix="cdnf-chc-"))
    sh("docker", "network", "create", "--subnet", f"{SUBNET}.0/24", "--ip-range", f"{SUBNET}.128/25", NETWORK)
    fleet = Fleet(work)
    started = time.time()
    try:
        scenario(fleet)
        print(f"PASS clickhouse_cluster in {int(time.time() - started)}s with {fleet.nudges} nudges", flush=True)
    except BaseException:
        for node in NODES:
            print(sh("bash", "-c", f"docker ps -a --filter label=com.docker.compose.project={fleet.project(node)} --format '{{{{.Names}}}} {{{{.Status}}}}'", check=False))
        for name in sh("bash", "-c", f"docker ps -a --format '{{{{.Names}}}}' | grep chc{SUFFIX}", check=False).split():
            print(f"--- {name}", sh("bash", "-c", f"docker logs --tail 15 {name} 2>&1", check=False))
        raise
    finally:
        if os.environ.get("CDNF_E2E_KEEP") != "1":
            fleet.down()
            shutil.rmtree(work, ignore_errors=True)


def scenario(fleet: Fleet) -> None:
    # A single server with existing rows, as every fleet has today.
    fleet.render()
    fleet.push("control-1", render=False)
    fleet.start("control-1")
    expected: dict = {"hourly": {}, "usage": {}, "rows": {}}
    for domain in DOMAINS:
        fleet.query("control-1", f"INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, event_type, security_action, status) "
                                 f"SELECT now(), {domain}, 'd{domain}.example.test', 'request', 'allow', 200 FROM numbers(50)")
        expected["hourly"][domain] = expected["usage"][domain] = expected["rows"][domain] = 50
    fleet.exact(expected, "single server before the change")
    single_engines = fleet.query("control-1", "SELECT countIf(engine LIKE 'Replicated%' OR engine = 'Distributed') FROM system.tables WHERE database = 'cdnf'")
    assert single_engines == "0", single_engines

    ops = fleet.ops()
    ops.enable(["ck-1", "ck-2", "ck-3"])
    assert fleet.query("control-1", "SELECT engine FROM system.tables WHERE database = 'cdnf' AND name = 'edge_events_local'") == "ReplicatedMergeTree"
    fleet.exact(expected, "every row is still there after the conversion")
    ops.add("ch-1")
    fleet.exact(expected, "the new replica holds the existing rows", node="ch-1")

    # Telemetry through the hubs.
    fleet.store.configure_feature(fleet.store.load(), hub_telemetry.FEATURE, {"mode": "enabled"})
    fleet.apply_config()
    fleet.send(expected, 5)
    fleet.exact(expected, "through a hub into the cluster")

    # The same batch of count records inserted again is recognised. A second batch that differs only by its ids is counted.
    def records() -> str:
        return "\n".join(json.dumps({"occurred_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000"), "domain_id": 701,
                                     "event_id": str(uuid.uuid4()), "requests": 1, "hostname": "d701.example.test"}) for _ in range(100))

    password = parse_env(fleet.deployed / "control-1" / ".env.prod")["CLICKHOUSE_INGEST_PASSWORD"]

    def insert(batch: str) -> None:
        sh("docker", "compose", "--env-file", ".env.prod", "exec", "-T", "clickhouse", "clickhouse-client", "--user", "cdnf_ingest", "--password", password,
           "-q", "INSERT INTO cdnf.edge_count_events FORMAT JSONEachRow", stdin=batch, cwd=fleet.deployed / "control-1",
           env={**os.environ, "COMPOSE_PROJECT_NAME": fleet.project("control-1")})
        time.sleep(2)

    first = records()
    for _ in range(3):
        insert(first)
    insert(records())
    for key in ("hourly", "usage"):
        expected[key][701] += 200
    fleet.exact(expected, "one batch inserted three times counts once, another like it counts too")

    # A hub dies: the other receives. Then it returns.
    fleet.container("hub-a", "kill", "telemetry-hub")
    fleet.send(expected, 5)
    fleet.exact(expected, "first hub dead, the second receives")
    fleet.send(expected, 3)
    fleet.container("hub-b", "kill", "telemetry-hub")
    fleet.send(expected, 3)
    time.sleep(10)
    fleet.container("hub-a", "start", "telemetry-hub")
    fleet.container("hub-b", "start", "telemetry-hub")
    fleet.exact(expected, "both hubs dead for a while, then back")

    # A replica dies.
    fleet.container("ch-1", "kill", "clickhouse")
    fleet.send(expected, 5)
    fleet.exact(expected, "one replica dead")
    fleet.container("ch-1", "start", "clickhouse")
    fleet.exact(expected, "the replica is back and caught up", node="ch-1")

    # A Keeper member dies.
    fleet.container("ck-2", "kill", "clickhouse-keeper")
    fleet.send(expected, 5)
    fleet.exact(expected, "one Keeper member dead")
    fleet.container("ck-2", "start", "clickhouse-keeper")

    # Every ClickHouse server dies while events keep arriving.
    fleet.container("control-1", "kill", "clickhouse")
    fleet.container("ch-1", "kill", "clickhouse")
    for _ in range(4):
        fleet.send(expected, 2)
        time.sleep(10)
    fleet.container("control-1", "start", "clickhouse")
    fleet.container("ch-1", "start", "clickhouse")
    fleet.exact(expected, "ClickHouse fully down, then back")
    fleet.exact(expected, "and on the other replica", node="ch-1")

    # Back to one server, and on again. Hub telemetry is drained and turned off first.
    fleet.store.configure_feature(fleet.store.load(), hub_telemetry.FEATURE, {"mode": "draining"})
    fleet.apply_config()
    time.sleep(10)
    fleet.store.configure_feature(fleet.store.load(), hub_telemetry.FEATURE, {"mode": "disabled"})
    fleet.ops().disable()
    assert fleet.query("control-1", "SELECT countIf(engine LIKE 'Replicated%' OR engine = 'Distributed') FROM system.tables WHERE database = 'cdnf'") == "0"
    fleet.exact(expected, "back on one server")
    fleet.ops().enable(["ck-1", "ck-2", "ck-3"])
    fleet.exact(expected, "converted again")
    fleet.ops().add("ch-1")
    fleet.exact(expected, "a server that had left rejoins without doubling its old rows", node="ch-1")
    fleet.store.configure_feature(fleet.store.load(), hub_telemetry.FEATURE, {"mode": "enabled"})
    fleet.apply_config()

    # A second shard, then a Keeper member and a replica are changed.
    fleet.ops().add("ch-2", shard=2)
    fleet.send(expected, 10)
    fleet.exact(expected, "two shards")
    on_second = int(fleet.query("ch-2", "SELECT count() FROM cdnf.edge_events_local"))
    assert on_second > 0, "the second shard received rows"
    try:
        fleet.ops().disable()
        raise AssertionError("turning a two shard cluster off must be refused")
    except ValidationError as exc:
        assert "point of no return" in str(exc), exc
    fleet.ops().replace("ck-1", "ck-4")
    assert "clickhouse-keeper" not in fleet.services("ck-1")
    fleet.send(expected, 3)
    fleet.exact(expected, "after a Keeper member was replaced")
    fleet.ops().remove("ch-1")
    fleet.send(expected, 3)
    fleet.exact(expected, "after a replica was removed")
    status = fleet.ops().status()
    print(json.dumps(status, indent=1), flush=True)
    for name, server in status["servers"].items():
        state = json.loads(server["replication"])
        assert int(state["readonly"]) == 0 and int(state["incomplete"]) == 0, f"{name} after a removal: {state}"

    queries(fleet, expected)


def queries(fleet: Fleet, expected: dict) -> None:
    """The control plane's own analytics code against the cluster, and against it stopped."""
    env = parse_env(fleet.deployed / "control-1" / ".env.prod")
    app = f"chc{SUFFIX}-core"
    compose = ["docker", "compose", "-f", "compose.dev.yml", "-f", "compose.test.yml"]
    sh(*compose, "run", "-d", "--no-deps", "--name", app, "--entrypoint", "sleep", "core", "1800", cwd=ROOT)
    try:
        sh("docker", "network", "connect", NETWORK, app)

        def php(mode: str) -> str:
            return sh("docker", "exec", "-i", "-e", "CLICKHOUSE_URL=http://clickhouse-router:8123", "-e", "CLICKHOUSE_CLUSTER=cdnf", "-e", "CLICKHOUSE_USER=cdnf_reader",
                      "-e", f"CLICKHOUSE_PASSWORD={env['CLICKHOUSE_READER_PASSWORD']}",  # what the control plane itself connects with
                      "-e", f"CLICKHOUSE_ZONES_PASSWORD={env['CLICKHOUSE_ZONES_PASSWORD']}", "-e", f"CHC_MODE={mode}", app,
                      "php", "/tests/e2e/clickhouse_cluster_queries.php", timeout=600)

        fleet.query("control-1", "INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, event_type, security_action) "
                                 "SELECT now() - INTERVAL 40 DAY, 999, 'old.example.test', 'request', 'allow' FROM numbers(10)")
        output = php("up")
        print(output, flush=True)
        assert "QUERIES_OK" in output and f"REQUESTS={expected['hourly'][701]}" in output, output
        for node in ("control-1", "ch-2"):
            fleet.container(node, "kill", "clickhouse")
        output = php("down")
        print(output, flush=True)
        assert "UNAVAILABLE_OK" in output, output
    finally:
        sh("docker", "rm", "-f", app, check=False)


if __name__ == "__main__":
    main()
