#!/usr/bin/env python3
"""Failover of the control database in disposable containers, for Patroni with etcd and for pg_auto_failover.

A writer commits one row after another while the primary is killed, frozen, or cut off from the cluster. A row whose
commit was acknowledged and that the primary no longer has afterwards is lost. The time without an acknowledged commit
is the time until writes are back. Nothing here touches another container, network, or volume.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import tempfile
import textwrap
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "control_db_failover"
ETCD = "quay.io/coreos/etcd@sha256:6ae247c7666ceec554c51ba1f9bc8dd2212f975370dbd65710c9ca0e36ae1fff"
PGDATA = "/var/lib/postgresql/18/docker"
ADDRESSES = {"etcd1": 11, "etcd2": 12, "etcd3": 13, "monitor": 14, "db1": 21, "db2": 22}
# Both timing profiles keep the old primary fenced before the standby may be promoted.
PATRONI_TIMING = {"default": (30, 10, 10), "fast": (20, 2, 5)}
PGAF_TIMING = {
    "default": {},
    "fast": {"node": 8, "unhealthy": "10s", "demote": "15s", "check": "2s", "retry": "1s"},
}


def run(*args: str, timeout: int = 120, check: bool = True) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:6])} failed: {result.stderr.strip()[-800:]}")
    return result.stdout.strip()


def wait_for(what: str, probe, timeout: float = 180) -> float:
    started = time.time()
    while time.time() - started < timeout:
        try:
            if probe():
                return time.time() - started
        except (RuntimeError, subprocess.TimeoutExpired):
            pass
        time.sleep(1)
    raise RuntimeError(f"timed out after {timeout:.0f} s waiting for {what}")


class Cluster:
    nodes = ("db1", "db2")
    arbiter = ""

    def __init__(self, prefix: str, directory: pathlib.Path, profile: str) -> None:
        self.prefix, self.directory, self.profile = prefix, directory, profile
        self.cluster_net, self.client_net = f"{prefix}-cluster", f"{prefix}-client"
        self.containers: list[str] = []

    def name(self, node: str) -> str:
        return f"{self.prefix}-{node}"

    def address(self, node: str) -> str:
        """Fixed addresses, as hosts have: a dead host then times out instead of failing to resolve."""
        return f"{self.subnet}.{ADDRESSES[node]}"

    def networks(self) -> None:
        run("docker", "network", "create", "--internal", self.client_net)
        for third in range(1, 250):
            subnet = f"10.213.{third}"
            if subprocess.run(["docker", "network", "create", "--internal", "--subnet", f"{subnet}.0/24",
                               self.cluster_net], capture_output=True, timeout=60).returncode == 0:
                self.subnet = subnet
                return
        raise RuntimeError("no free test subnet")

    def start(self, node: str, image: str, *command: str, client: bool = False, options: tuple[str, ...] = ()) -> None:
        self.containers.append(self.name(node))
        run("docker", "create", "--name", self.name(node), "--memory", "512m", "--init",
            "--network", self.cluster_net, "--ip", self.address(node), *options, image, *command)
        if client:
            run("docker", "network", "connect", "--alias", f"{node}-a", self.client_net, self.name(node))
        run("docker", "start", self.name(node))

    def sql(self, node: str, statement: str, database: str = "postgres") -> str:
        return run("docker", "exec", self.name(node), "psql", "-U", "postgres", "-d", database, "-v", "ON_ERROR_STOP=1",
                   "-Atqc", statement, timeout=20)

    def primaries(self) -> list[str]:
        found = []
        for node in self.nodes:
            try:
                if self.sql(node, "SELECT pg_is_in_recovery()") == "f":
                    found.append(node)
            except (RuntimeError, subprocess.TimeoutExpired):
                continue
        return found

    def healthy(self) -> bool:
        primaries = self.primaries()
        return len(primaries) == 1 and self.sql(
            primaries[0], "SELECT count(*) FROM pg_stat_replication WHERE state='streaming' AND sync_state IN ('sync','quorum')"
        ) == "1"

    def destroy(self) -> None:
        for container in self.containers:
            run("docker", "rm", "-fv", "-v", container, check=False)
        for network in (self.cluster_net, self.client_net):
            run("docker", "network", "rm", network, check=False)


class Patroni(Cluster):
    arbiter = "etcd3"
    image = "cdnf-dbfo-patroni:test"

    def build(self) -> None:
        # The image a release publishes, so the measured Patroni is the one a fleet runs.
        context = ROOT / "docker" / "control-db"
        run("docker", "build", "-q", "-t", self.image, str(context), timeout=900)

    def up(self) -> None:
        members = ("etcd1", "etcd2", "etcd3")
        initial = ",".join(f"{m}=http://{self.address(m)}:2380" for m in members)
        clients = ", ".join(f"{self.address(m)}:2379" for m in members)
        for member in members:
            self.start(member, ETCD, "etcd", f"--name={member}", f"--initial-cluster={initial}",
                       "--initial-cluster-state=new", "--listen-peer-urls=http://0.0.0.0:2380",
                       f"--initial-advertise-peer-urls=http://{self.address(member)}:2380",
                       "--listen-client-urls=http://0.0.0.0:2379", f"--advertise-client-urls=http://{self.address(member)}:2379",
                       "--data-dir=/var/lib/etcd-data")
        ttl, loop, retry = PATRONI_TIMING[self.profile]
        for node in self.nodes:
            config = self.directory / f"{node}.yml"
            config.write_text(textwrap.dedent(f"""\
                scope: cdnf
                name: {node}
                restapi:
                  listen: 0.0.0.0:8008
                  connect_address: {self.address(node)}:8008
                etcd3:
                  hosts: [{clients}]
                bootstrap:
                  dcs:
                    ttl: {ttl}
                    loop_wait: {loop}
                    retry_timeout: {retry}
                    synchronous_mode: true
                    postgresql:
                      use_pg_rewind: true
                      parameters:
                        synchronous_commit: "on"
                  initdb: [data-checksums, encoding: UTF8]
                postgresql:
                  listen: "*:5432"
                  connect_address: {self.address(node)}:5432
                  data_dir: {PGDATA}
                  authentication:
                    superuser: {{username: postgres, password: test-only}}
                    replication: {{username: replicator, password: test-only}}
                    rewind: {{username: rewinder, password: test-only}}
                  pg_hba:
                    - local all all trust
                    - host all all 0.0.0.0/0 trust
                    - host all all ::0/0 trust
                    - host replication all 0.0.0.0/0 trust
                    - host replication all ::0/0 trust
                watchdog:
                  mode: "off"
                """))
            config.chmod(0o644)
        for node in self.nodes:
            self.start(node, self.image, "/opt/patroni/bin/patroni", "/etc/patroni.yml", client=True,
                       options=("--user", "postgres", "--tmpfs", "/tmp", "-v", f"{self.directory / (node + '.yml')}:/etc/patroni.yml:ro"))
            if node == "db1":
                wait_for("the first primary", lambda: self.primaries() == ["db1"])


class AutoFailover(Cluster):
    arbiter = "monitor"
    image = "cdnf-dbfo-pgaf:test"

    def build(self) -> None:
        run("docker", "build", "-q", "-t", self.image, "-f", str(FIXTURES / "pg_auto_failover.Dockerfile"), str(FIXTURES), timeout=900)

    def up(self) -> None:
        timing = PGAF_TIMING[self.profile]
        options = ("--user", "postgres", "--tmpfs", "/tmp:mode=1777")
        self.start("monitor", self.image, "pg_autoctl", "create", "monitor", "--pgdata", PGDATA, "--hostname",
                   self.address("monitor"), "--auth", "trust", "--no-ssl", "--run", options=options)
        wait_for("the monitor", lambda: self.sql("monitor", "SELECT count(*) FROM pgautofailover.formation", "pg_auto_failover") >= "1")
        if timing:
            for setting, value in (("node_considered_unhealthy_timeout", timing["unhealthy"]),
                                   ("primary_demote_timeout", timing["demote"]),
                                   ("health_check_period", timing["check"]),
                                   ("health_check_retry_delay", timing["retry"])):
                self.sql("monitor", f"ALTER SYSTEM SET pgautofailover.{setting} = '{value}'", "pg_auto_failover")
            self.sql("monitor", "SELECT pg_reload_conf()", "pg_auto_failover")
        for node in self.nodes:
            self.start(node, self.image, "pg_autoctl", "create", "postgres", "--pgdata", PGDATA, "--hostname", self.address(node),
                       "--name", node, "--monitor", f"postgres://autoctl_node@{self.address('monitor')}:5432/pg_auto_failover",
                       "--auth", "trust", "--no-ssl", "--pg-hba-lan", "--run", client=True, options=options)
            if node == "db1":
                wait_for("the first primary", lambda: self.primaries() == ["db1"])
        wait_for("the standby", self.healthy)
        for node in self.nodes:
            run("docker", "exec", self.name(node), "sh", "-c",
                f"printf 'host all all 0.0.0.0/0 trust\\nhost all all ::0/0 trust\\n' >> {PGDATA}/pg_hba.conf")
            self.sql(node, "SELECT pg_reload_conf()")
            if timing:
                run("docker", "exec", self.name(node), "pg_autoctl", "config", "set", "--pgdata", PGDATA,
                    "timeout.network_partition_timeout", str(timing["node"]))
                run("docker", "exec", self.name(node), "pg_autoctl", "reload", "--pgdata", PGDATA, check=False)


class Qualification:
    def __init__(self, cluster: Cluster, hold: int, verbose: bool) -> None:
        self.cluster, self.hold = cluster, hold
        self.writer = cluster.name("writer")
        self.results: list[dict] = []
        self.verbose = verbose

    def acks(self) -> list[tuple[int, float, float]]:
        lines = run("docker", "logs", self.writer, timeout=120).splitlines()
        parsed = (line.split() for line in lines)
        return [(int(p[1]), float(p[2]), float(p[3])) for p in parsed if len(p) == 4 and p[0] == "ack"]

    def start_writer(self) -> None:
        primary = self.cluster.primaries()[0]
        self.cluster.sql(primary, "CREATE TABLE writes (id bigint PRIMARY KEY)")
        dsn = "host=db1-a,db2-a port=5432,5432 user=postgres password=test-only dbname=postgres target_session_attrs=read-write"
        self.cluster.containers.append(self.writer)
        run("docker", "run", "-d", "--name", self.writer, "--network", self.cluster.client_net, "--memory", "256m",
            "-v", f"{FIXTURES / 'writer.py'}:/writer.py:ro", "cdnf-dbfo-patroni:test", "/opt/patroni/bin/python", "/writer.py", dsn)
        wait_for("the first commits", lambda: len(self.acks()) > 50)

    def measure(self, fault: str, started: float) -> dict:
        acks = self.acks()
        ends = sorted(end for _, _, end in acks)
        gap, back, previous = 0.0, 0.0, started
        for end in ends:
            if end <= started:
                continue
            if end - previous > gap:
                gap, back = end - previous, end - started
            previous = end
        primary = self.cluster.primaries()[0]
        present = {int(value) for value in self.cluster.sql(primary, "SELECT id FROM writes").split()}
        lost = sorted(number for number, _, _ in acks if number not in present)
        result = {"fault": fault, "longest_write_gap_s": round(gap, 1), "writes_back_after_s": round(back, 1),
                  "acknowledged": len(acks), "lost": len(lost)}
        self.results.append(result)
        print(json.dumps(result), flush=True)
        return result

    def settle(self) -> None:
        wait_for("a primary with a synchronous standby", self.cluster.healthy, 240)
        time.sleep(5)

    def docker(self, *args: str) -> None:
        run("docker", *args)

    def break_and_repair(self, fault: str, node: str):
        container = self.cluster.name(node)
        if fault == "kill":
            self.docker("kill", container)
            return lambda: self.docker("start", container)
        if fault == "pause":
            self.docker("pause", container)
            return lambda: self.docker("unpause", container)
        self.docker("network", "disconnect", self.cluster.cluster_net, container)
        return lambda: self.docker("network", "connect", "--ip", self.cluster.address(node), self.cluster.cluster_net, container)

    def timeline(self, node: str, started: float) -> None:
        logs = subprocess.run(["docker", "logs", "--timestamps", "--since", str(int(started)), self.cluster.name(node)],
                              capture_output=True, text=True, timeout=60)
        for line in sorted((logs.stdout + logs.stderr).splitlines())[:60]:
            print(f"{node} +{started % 1:.0f} {line[11:23]} {line[31:200]}", flush=True)

    def primary_fault(self, fault: str) -> None:
        self.settle()
        primary = self.cluster.primaries()[0]
        started = time.time()
        repair = self.break_and_repair(fault, primary)
        time.sleep(self.hold)
        if self.verbose:
            for node in self.cluster.nodes:
                self.timeline(node, started)
        repair()
        self.settle()
        self.measure(f"{fault} primary", started)

    def standby_then_primary(self) -> None:
        """The standby dies, the primary carries on alone, then dies before the standby is back in step."""
        self.settle()
        primary = self.cluster.primaries()[0]
        standby = next(node for node in self.cluster.nodes if node != primary)
        started = time.time()
        self.docker("kill", self.cluster.name(standby))
        time.sleep(self.hold)
        self.docker("kill", self.cluster.name(primary))
        self.docker("start", self.cluster.name(standby))
        time.sleep(self.hold)
        self.docker("start", self.cluster.name(primary))
        self.settle()
        self.measure("standby lost, then primary", started)

    def arbiter_then_primary(self) -> None:
        """One etcd member, or the only monitor, dies before the primary does."""
        self.settle()
        primary = self.cluster.primaries()[0]
        self.docker("kill", self.cluster.name(self.cluster.arbiter))
        time.sleep(5)
        started = time.time()
        self.docker("kill", self.cluster.name(primary))
        time.sleep(self.hold)
        self.docker("start", self.cluster.name(self.cluster.arbiter))
        self.docker("start", self.cluster.name(primary))
        self.settle()
        self.measure(f"{self.cluster.arbiter} lost, then primary", started)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", choices=("patroni", "pg_auto_failover"), default="patroni")
    parser.add_argument("--timing", choices=("default", "fast"), default="fast")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--hold", type=int, default=45, help="seconds each fault lasts")
    parser.add_argument("--faults", default="kill,pause,partition,double,arbiter")
    parser.add_argument("--verbose", action="store_true", help="print each node's log while a primary fault lasts")
    args = parser.parse_args()

    prefix = f"cdnf-dbfo-{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory() as directory:
        pathlib.Path(directory).chmod(0o755)
        Patroni(prefix, pathlib.Path(directory), "fast").build()  # also the writer's image
        cluster = (Patroni if args.candidate == "patroni" else AutoFailover)(prefix, pathlib.Path(directory), args.timing)
        cluster.build()
        qualification = Qualification(cluster, args.hold, args.verbose)
        try:
            cluster.networks()
            cluster.up()
            wait_for("a primary with a synchronous standby", cluster.healthy, 240)
            qualification.start_writer()
            for fault in args.faults.split(","):
                if fault == "double":
                    qualification.standby_then_primary()
                elif fault == "arbiter":
                    qualification.arbiter_then_primary()
                else:
                    for _ in range(args.repeats):
                        qualification.primary_fault(fault)
        except BaseException:
            for container in cluster.containers:
                logs = subprocess.run(["docker", "logs", "--tail", "40", container], capture_output=True, text=True)
                print(f"--- {container}\n{'' if container.endswith('writer') else logs.stdout[-3000:] + logs.stderr[-3000:]}", flush=True)
            raise
        finally:
            cluster.destroy()

    # Each check counts every commit acknowledged so far, so the highest count is the total.
    lost = max((result["lost"] for result in qualification.results), default=0)
    print(json.dumps({"candidate": args.candidate, "timing": args.timing, "results": qualification.results}))
    return 1 if lost else 0


if __name__ == "__main__":
    raise SystemExit(main())
