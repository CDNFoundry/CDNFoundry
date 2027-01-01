#!/usr/bin/env python3
"""The optional database failover and pooling on real containers, with the bundles Fleet renders.

Three "hosts" are three Compose projects on one machine; each host's private address is the gateway of its own Docker
network, so members reach each other over published ports as they would over a private network. A single PostgreSQL
with data becomes a cluster with `database enable`, the application reaches it through PgBouncer, the primary is
killed, the witness is replaced, and `database disable` returns to the single database. A writer counts every
acknowledged commit the whole time. Only containers, networks, and volumes made here are removed.

Needs the development core image and its vendor volume (`make dev-up` once) for the Laravel checks. Firewall scripts
are never run: they belong to real hosts.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import database_cluster as model  # noqa: E402
from cdnfoundry_fleet.common import FleetError  # noqa: E402
from cdnfoundry_fleet.database_ops import DatabaseOps  # noqa: E402
from cdnfoundry_fleet.render import Renderer  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402

PREFIX = f"cdnf-dbc-{uuid.uuid4().hex[:6]}"
IMAGE = "cdnf-dbc-control-db:test"
CORE_IMAGE = os.environ.get("CDNF_E2E_CORE_IMAGE", "cdnfoundry-dev-core")
VENDOR_VOLUME = os.environ.get("CDNF_E2E_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
HOSTS = ("control-1", "db-1", "db-2", "db-3")


def run(*args: str, stdin: str | None = None, timeout: int = 900, check: bool = True, **kwargs) -> str:
    result = subprocess.run(args, input=stdin, capture_output=True, text=True, timeout=timeout, **kwargs)
    if check and result.returncode != 0:
        raise FleetError(f"{' '.join(args)[:160]} failed: {(result.stderr or result.stdout).strip()[-600:]}")
    return result.stdout


def step(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


class Lab:
    def __init__(self, work: pathlib.Path) -> None:
        self.work = work
        self.store = FleetState(work / "state")
        self.addresses: dict[str, str] = {}
        self.fail = ""  # part of a command that fails once, to interrupt a change
        with self.store.locked():
            self.store.init({"operator_domain": "ops.example.com", "platform_domain": "example.net", "release": "v1.2.1",
                             "acme_email": "ops@example.com"})

    def project(self, name: str) -> str:
        return f"{PREFIX}-{name}"

    def add(self, name: str, role: str, octet: int, **extra) -> None:
        network = f"{self.project(name)}-private"
        run("docker", "network", "create", network)
        gateway = run("docker", "network", "inspect", "-f", "{{range .IPAM.Config}}{{.Gateway}} {{end}}", network).split()[0]
        self.addresses[name] = gateway.split("/")[0]
        with self.store.locked():
            self.store.add_node(self.store.load(), {"name": name, "role": role, "region": "eu", "public_ipv4": f"192.0.2.{octet}",
                                                    "bind_ipv4": "0.0.0.0", "private_address": self.addresses[name], **extra})

    def directory(self, name: str) -> pathlib.Path:
        return self.work / "hosts" / name

    def push(self, name: str) -> None:
        """Copy the node's rendered bundle into its deploy directory in place, as Fleet does on a host."""
        Renderer(ROOT, self.store, self.work / "bundles").render(self.store.load())
        source, target = self.work / "bundles" / name, self.directory(name)
        for item in source.rglob("*"):
            destination = target / item.relative_to(source)
            if item.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                if item.name == "firewall.sh":
                    continue
                if destination.exists():
                    destination.chmod(0o600)
                    destination.write_bytes(item.read_bytes())
                else:
                    shutil.copy2(item, destination)
        # Packet filter rules belong to real hosts: this one is never changed.
        firewall = target / "firewall.sh"
        if (source / "firewall.sh").exists():
            firewall.write_text("#!/bin/sh\nexit 0\n")
            firewall.chmod(0o700)
        # The images of this run stand in for the published ones.
        env = target / ".env.prod"
        lines = [line for line in env.read_text().splitlines() if not line.startswith("CDNF_CONTROL_DB_IMAGE=")]
        env.write_text("\n".join([*lines, f"CDNF_CONTROL_DB_IMAGE={IMAGE}"]) + "\n")
        # Containers read the mounted files as their own users; start.sh does this on a host.
        for path in (target / "generated").rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)
        for path in (target / "secrets").glob("pgbouncer-users.txt"):
            path.chmod(0o644)

    def on(self, name: str, command: str, stdin: str | None = None) -> str:
        if not (self.directory(name) / "compose.yml").exists():
            return ""
        if self.fail and self.fail in command:
            self.fail = ""
            raise FleetError("interrupted by the test")
        return run("sh", "-ec", command, stdin=stdin, cwd=self.directory(name),
                   env={**os.environ, "COMPOSE_PROJECT_NAME": self.project(name)})

    def compose(self, name: str, *args: str, stdin: str | None = None) -> str:
        return self.on(name, "docker compose --env-file .env.prod " + " ".join(args), stdin)

    def install(self, name: str) -> None:
        self.push(name)
        services = self.on(name, "docker compose --env-file .env.prod --profile '*' config --services").split()
        if "etcd" in services:
            self.compose(name, "--profile database-etcd up -d --no-deps etcd")

    def apply(self) -> None:
        for name, node in self.store.load()["nodes"].items():
            self.push(name)
            if not model.active(self.store.load()):
                continue
            if node["role"] == "control":
                self.compose(name, "--profile database-member --profile database-etcd up -d --no-deps etcd database-member control-db")

    def ops(self) -> DatabaseOps:
        return DatabaseOps(self.store, self.work, run=lambda node, command, stdin: self.on(node["name"], command, stdin),
                           push=self.push, install=self.install, apply_config=self.apply, say=step)

    def sql(self, statement: str) -> str:
        # Over TCP: with failover on, `control-db` is the router and holds no database of its own.
        password = self.store.read_secret("control-db-password")
        return self.compose("control-1", f"exec -T -e PGPASSWORD={password} control-db psql -h 127.0.0.1 -v ON_ERROR_STOP=1 -U cdnf -d cdnf -Atq", stdin=statement + ";\n").strip()

    def network(self) -> str:
        return f"{self.project('control-1')}_control"

    def destroy(self) -> None:
        run("docker", "rm", "-f", f"{PREFIX}-writer", check=False)
        for name in HOSTS:
            if (self.directory(name) / "compose.yml").exists():
                self.on(name, "docker compose --env-file .env.prod --profile '*' down -v --remove-orphans")
        for name in HOSTS:
            run("docker", "network", "rm", f"{self.project(name)}-private", check=False)


class Writer:
    """Commits one row after another through `control-db`, the name every application service uses."""

    def __init__(self, lab: Lab) -> None:
        self.name = f"{PREFIX}-writer"
        password = lab.store.read_secret("control-db-password")
        dsn = f"host=control-db port=5432 user=cdnf password={password} dbname=cdnf"
        run("docker", "run", "-d", "--name", self.name, "--network", lab.network(), "-v",
            f"{ROOT / 'tests/e2e/fixtures/control_db_failover/writer.py'}:/writer.py:ro", IMAGE, "/opt/patroni/bin/python",
            "/writer.py", dsn)
        self.lab = lab

    def acks(self, tail: str = "all") -> list[tuple[int, float]]:
        output = run("docker", "logs", "--tail", tail, self.name)
        return [(int(p[1]), float(p[3])) for line in output.splitlines() if (p := line.split()) and p[0] == "ack"]

    def state(self) -> str:
        """What the writer last said and which connections it holds, for a failure message."""
        said = run("docker", "logs", "--tail", "8", self.name)
        sockets = run("docker", "exec", self.name, "sh", "-c", "getent hosts control-db; cat /proc/net/tcp /proc/net/tcp6 | awk '{print $3, $4}' | sort | uniq -c", check=False)
        return f"the writer said:\n{said}\nand its connections are:\n{sockets}"

    def check(self, label: str, since: float) -> None:
        # The writer must be committing again before the rows are counted. Only its last lines are read: the whole log of a long run
        # takes longer than the two seconds a commit counts as fresh.
        deadline = time.time() + 120
        while not ((last := self.acks("20")) and last[-1][1] > time.time() - 2):
            assert time.time() < deadline, f"{label}: writes did not come back; {self.state()}"
            time.sleep(1)
        acks = self.acks()
        ends = sorted(end for _, end in acks)
        gap = max((b - a for a, b in zip(ends, ends[1:]) if b > since), default=0)
        present = {int(value) for value in self.lab.sql("SELECT id FROM writes").split()}
        lost = [number for number, _ in acks if number not in present]
        step(f"{label}: longest pause {gap:.1f} s, {len(acks)} acknowledged commits, {len(lost)} lost")
        assert not lost, f"{label}: {len(lost)} acknowledged commits are gone"


def laravel(lab: Lab, host: str, code: str, *, pooled: bool) -> str:
    """Run PHP inside the application with the settings a control node's bundle would give it."""
    password = lab.store.read_secret("control-db-password")
    environment = {"APP_ENV": "local", "APP_KEY": "base64:" + "A" * 43 + "=", "DB_CONNECTION": "pgsql", "DB_HOST": host,
                   "DB_PORT": "5432", "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": password,
                   "DB_POOLED": "true" if pooled else "false", "CACHE_STORE": "array", "QUEUE_CONNECTION": "sync",
                   "SESSION_DRIVER": "array", "LOG_CHANNEL": "stderr"}
    flags = [flag for key, value in environment.items() for flag in ("-e", f"{key}={value}")]
    return run("docker", "run", "--rm", "-i", "--network", lab.network(), *flags, "-v", f"{ROOT / 'core'}:/app:ro",
               "-v", f"{VENDOR_VOLUME}:/app/vendor:ro", "--tmpfs", "/app/storage/framework/views", "--tmpfs", "/app/bootstrap/cache",
               "--entrypoint", "php", CORE_IMAGE, *(["artisan", *code.split()] if code.startswith("migrate") else []),
               stdin=None if code.startswith("migrate") else code)


POOLED_CHECK = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use Illuminate\Support\Facades\DB;
DB::statement('CREATE TABLE IF NOT EXISTS pooled_check (id serial PRIMARY KEY, name text, flag boolean)');
for ($i = 0; $i < 300; $i++) {
    // The same statement again and again: named prepared statements would not survive a changing server connection.
    DB::insert('INSERT INTO pooled_check (name, flag) VALUES (?, ?)', ["row {$i}", $i % 2 === 0]);
    DB::transaction(function () use ($i) {
        DB::select('SELECT pg_advisory_xact_lock(?)', [7240001]);
        DB::select('SELECT pg_try_advisory_xact_lock(1128549959, hashtext(?)) AS acquired', ["key {$i}"]);
        DB::table('pooled_check')->where('name', "row {$i}")->lockForUpdate()->update(['flag' => true]);
    });
    if ($i % 25 === 0) {
        DB::disconnect();
    }
}
$held = DB::selectOne("SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory'")->n;
echo json_encode(['rows' => DB::table('pooled_check')->where('flag', true)->count(), 'advisory_locks_left' => (int) $held]);
"""


def main() -> int:
    run("docker", "build", "-q", "-t", IMAGE, str(ROOT / "docker" / "control-db"))
    with tempfile.TemporaryDirectory() as directory:
        work = pathlib.Path(directory)
        work.chmod(0o755)
        lab = Lab(work)
        try:
            lab.add("control-1", "control", 10)
            lab.add("db-1", "database", 61, database_member="standby")
            lab.add("db-2", "database", 62, database_member="witness")

            step("single database: start, migrate, and write")
            lab.push("control-1")
            lab.compose("control-1", "up -d --no-deps --wait control-db")
            time.sleep(3)
            laravel(lab, "control-db", "migrate --force", pooled=False)
            indexes = lab.sql("SELECT count(*) FROM pg_indexes WHERE indexname LIKE '%_trgm'")
            assert int(indexes) == 7, f"expected the trigram indexes, found {indexes}"
            plan = lab.sql("SET enable_seqscan = off; EXPLAIN SELECT id FROM domains WHERE lower(name::text) LIKE '%xampl%'")
            assert "domains_name_search_trgm" in plan, plan
            assert "autovacuum_vacuum_scale_factor=0.02" in lab.sql("SELECT reloptions FROM pg_class WHERE relname = 'operations'")
            lab.sql("CREATE TABLE writes (id bigint PRIMARY KEY); CREATE TABLE kept AS SELECT generate_series(1, 50000) AS n")
            writer = Writer(lab)
            time.sleep(5)

            step("database enable")
            started = time.time()
            lab.ops().enable()
            writer.check("enable", started)
            config = lab.compose("control-1", "--profile database-member exec -T database-member /opt/patroni/bin/patronictl -c /etc/patroni.yml show-config")
            assert "synchronous_mode: true" in config and "ttl: 20" in config, config
            status = lab.ops().status()
            step(json.dumps(status["members"]))
            assert status["protected"] is True, status

            step("connection pooling")
            lab.ops().set_pooler(True)
            lab.compose("control-1", "up -d --no-deps --wait db-pooler")
            answer = json.loads(laravel(lab, "db-pooler", POOLED_CHECK, pooled=True))
            step(f"through PgBouncer: {answer}")
            assert answer == {"rows": 300, "advisory_locks_left": 0}

            step("kill the primary member")
            started = time.time()
            container = lab.compose("control-1", "--profile database-member ps -q database-member").strip()
            run("docker", "kill", container)
            time.sleep(45)
            writer.check("primary killed", started)
            lab.compose("control-1", "--profile database-member up -d --no-deps database-member")
            deadline = time.time() + 240
            while not lab.ops().status().get("protected"):
                assert time.time() < deadline, lab.ops().status()
                time.sleep(3)
            assert lab.ops().leader() == "db-1"
            step("the old primary rejoined as the synchronous standby")

            step("planned switchover back")
            started = time.time()
            lab.ops().switchover()
            writer.check("switchover", started)
            assert lab.ops().leader() == "control-1"

            step("replace a dead witness")
            container = lab.compose("db-2", "--profile database-etcd ps -q etcd").strip()
            run("docker", "kill", container)
            lab.add("db-3", "database", 63, database_member="witness", enabled=False)
            started = time.time()
            lab.ops().replace("db-2", "db-3")
            writer.check("witness replaced", started)
            assert lab.ops().status()["etcd"] == "healthy"

            step("database disable, interrupted while the control database is down, then repeated")
            started = time.time()
            lab.fail = "--entrypoint sh control-db"
            try:
                lab.ops().disable()
                raise AssertionError("the change was not interrupted")
            except FleetError as error:
                assert "interrupted" in str(error), error
            assert lab.ops().status()["last_change"]["stage"] == "restoring"
            lab.ops().disable()
            writer.check("disable", started)
            assert lab.sql("SELECT count(*) FROM kept") == "50000"
            assert lab.sql("SHOW synchronous_standby_names") == "" and lab.sql("SELECT pg_is_in_recovery()") == "f"
            assert lab.sql("SELECT count(*) FROM pg_replication_slots") == "0"
            services = lab.compose("control-1", "ps --services").split()
            assert "database-member" not in services and "etcd" not in services, services
            volumes = run("docker", "volume", "ls", "-q").split()
            assert f"{lab.project('control-1')}_etcd-data" not in volumes, "the etcd volume was left behind"
            step("PASS")
            return 0
        except BaseException:
            for name in HOSTS:
                if (lab.directory(name) / "compose.yml").exists():
                    logs = subprocess.run(["sh", "-c", "docker compose --env-file .env.prod --profile '*' logs --tail 25"],
                                          cwd=lab.directory(name), capture_output=True, text=True,
                                          env={**os.environ, "COMPOSE_PROJECT_NAME": lab.project(name)})
                    print(f"--- {name}\n{logs.stdout[-4000:]}{logs.stderr[-1000:]}", flush=True)
            raise
        finally:
            lab.destroy()


if __name__ == "__main__":
    raise SystemExit(main())
