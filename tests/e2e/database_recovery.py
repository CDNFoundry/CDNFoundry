#!/usr/bin/env python3
"""Return the control database to any minute, in disposable containers.

Each phase starts its own PostgreSQL with a small database, the recovery tool beside it as Fleet runs it, and a backup
repository, and removes all of it afterwards. Run one phase at a time:

    database_recovery.py --image <control-db image> --core-image <core image> [--core-vendor <volume>] <phase>

Nothing here touches another container, network, or volume.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
PGDATA = "/var/lib/postgresql/18/docker"
PASSWORD = "recovery-test-password"
TOOL = "/usr/local/lib/cdnf/database_recovery.py"


def run(*args: str, timeout: int = 600, check: bool = True, input_text: str | None = None) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=input_text)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:8])} failed: {(result.stderr or result.stdout).strip()[-1500:]}")
    return result.stdout.strip()


def wait_for(what: str, probe, timeout: float = 90) -> float:
    started = time.time()
    last = ""
    while time.time() - started < timeout:
        try:
            if probe():
                return time.time() - started
        except (RuntimeError, ValueError) as exc:
            last = str(exc)[-600:]
        time.sleep(1)
    raise RuntimeError(f"timed out after {timeout:.0f} s waiting for {what} {last}")


class Stack:
    def __init__(self, image: str, core_image: str, vendor: str | None, **settings: str) -> None:
        self.image, self.core_image, self.vendor = image, core_image, vendor
        self.prefix = f"cdnf-recovery-{uuid.uuid4().hex[:8]}"
        self.containers: list[str] = []
        self.volumes: list[str] = []
        self.environment = {
            "PGBACKREST_STANZA": "control", "PGBACKREST_PG1_PATH": PGDATA, "PGBACKREST_PG1_SOCKET_PATH": "/var/run/postgresql",
            "PGBACKREST_REPO1_TYPE": "posix", "PGBACKREST_REPO1_PATH": "/repository", "PGBACKREST_REPO1_BUNDLE": "y",
            "PGBACKREST_REPO1_BLOCK": "y", "PGBACKREST_REPO1_CIPHER_TYPE": "aes-256-cbc",
            "PGBACKREST_REPO1_CIPHER_PASS": "disposable-repository-passphrase", "PGBACKREST_REPO1_RETENTION_FULL": "3",
            "PGBACKREST_COMPRESS_TYPE": "zst", "PGBACKREST_LOG_LEVEL_FILE": "off", "PGBACKREST_ARCHIVE_PUSH_QUEUE_MAX": "1GiB",
            "PGUSER": "cdnf", "PGDATABASE": "cdnf", "PGHOST": "/var/run/postgresql", **settings,
        }

    def __enter__(self) -> "Stack":
        run("docker", "network", "create", self.prefix)
        self.repository = self.volume("repository")
        run("docker", "run", "--rm", "--user", "0", "--memory", "256m", "-v", f"{self.repository}:/repository", "--entrypoint", "chown",
            self.image, "70:70", "/repository")
        return self

    def __exit__(self, *_: object) -> None:
        for container in self.containers:
            run("docker", "rm", "-f", "-v", container, check=False)
        for volume in self.volumes:
            run("docker", "volume", "rm", "-f", volume, check=False)
        run("docker", "network", "rm", self.prefix, check=False)

    def volume(self, name: str) -> str:
        full = f"{self.prefix}-{name}"
        run("docker", "volume", "create", full)
        self.volumes.append(full)
        return full

    def env(self, extra: dict[str, str] | None = None) -> list[str]:
        return [part for key, value in {**self.environment, **(extra or {})}.items() for part in ("-e", f"{key}={value}")]

    def start(self, node: str, *, initialize: bool = True, settings: tuple[str, ...] = ()) -> "Node":
        data, socket, work = self.volume(f"{node}-data"), self.volume(f"{node}-socket"), self.volume(f"{node}-work")
        server = Node(self, node, data, socket, work, settings)
        if initialize:
            server.boot()
        return server

    def migrate(self, node: "Node", *, network: str | None = None, password: str = PASSWORD) -> None:
        """The real schema, from the application's own migrations."""
        mounts = ["-v", f"{ROOT / 'core'}:/app:ro"]
        if self.vendor:
            mounts += ["-v", f"{self.vendor}:/app/vendor:ro"]
        run("docker", "run", "--rm", "--network", network or self.prefix, "--memory", "768m", "--cpus", "2", *mounts, "-w", "/app",
            "--tmpfs", "/app/storage:mode=1777", "--tmpfs", "/app/bootstrap/cache:mode=1777",
            "-e", "APP_ENV=testing", "-e", "APP_KEY=base64:MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTI=", "-e", "LOG_CHANNEL=stderr",
            "-e", "CACHE_STORE=array", "-e", "DB_CONNECTION=pgsql", "-e", f"DB_HOST={node.name}", "-e", "DB_PORT=5432",
            "-e", "DB_DATABASE=cdnf", "-e", "DB_USERNAME=cdnf", "-e", f"DB_PASSWORD={password}", "-e", "APP_CONFIG_CACHE=/tmp/config.php",
            "--entrypoint", "sh", self.core_image, "-c", "mkdir -p storage/framework/views storage/framework/cache storage/logs && php artisan migrate --force")


# The script of this checkout, over the one in the image, so a change does not need a new image to be tried.
SCRIPT = Path(__file__).resolve().parents[2] / "docker/control-db/database_recovery.py"


class Node:
    def __init__(self, stack: Stack, node: str, data: str, socket: str, work: str, settings: tuple[str, ...]) -> None:
        self.stack, self.name = stack, f"{stack.prefix}-{node}"
        self.data, self.socket, self.work = data, socket, work
        self.tool_name = f"{self.name}-tool"
        self.settings = settings

    def mounts(self) -> list[str]:
        return ["-v", f"{self.data}:/var/lib/postgresql", "-v", f"{self.socket}:/var/run/postgresql",
                "-v", f"{self.stack.repository}:/repository"]

    def boot(self) -> None:
        options = ["-c", "archive_mode=on", "-c", "archive_command=pgbackrest --stanza=control archive-push %p", "-c", "archive_timeout=60",
                   "-c", "wal_level=replica", "-c", "shared_buffers=64MB", *[part for s in self.settings for part in ("-c", s)]]
        self.stack.containers.append(self.name)
        run("docker", "run", "-d", "--name", self.name, "--network", self.stack.prefix, "--memory", "512m", "--cpus", "2", "--user", "70:70",
            *self.mounts(), *self.stack.env(), "-e", "POSTGRES_USER=cdnf", "-e", "POSTGRES_DB=cdnf", "-e", f"POSTGRES_PASSWORD={PASSWORD}",
            "--entrypoint", "docker-entrypoint.sh", self.stack.image, "postgres", *options)
        # The first start restarts the server once after initialization; only the final one listens on the network.
        wait_for(f"{self.name} to accept connections", lambda: run(
            "docker", "exec", self.name, "pg_isready", "-h", "127.0.0.1", "-d", "cdnf", "-U", "cdnf") != "")
        self.tool_container()

    def tool_container(self, extra: dict[str, str] | None = None) -> None:
        run("docker", "rm", "-f", self.tool_name, check=False)
        self.stack.containers.append(self.tool_name)
        run("docker", "run", "-d", "--name", self.tool_name, "--network", self.stack.prefix, "--memory", "768m", "--cpus", "2",
            *self.mounts(), "-v", f"{self.work}:/var/lib/cdnf-recovery",
            "-v", f"{SCRIPT}:{TOOL}:ro", *self.stack.env(extra), "--entrypoint", "sleep", self.stack.image, "3600")

    def sql(self, statement: str, database: str = "cdnf") -> str:
        return run("docker", "exec", "-i", self.tool_name, "psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-d", database, "-f", "-",
                   input_text=statement)

    def tool(self, *args: str, fails: bool = False) -> dict:
        result = subprocess.run(["docker", "exec", self.tool_name, "python3", TOOL, *args], capture_output=True, text=True, timeout=600)
        lines = result.stdout.strip().splitlines()
        value = json.loads(lines[-1]) if lines else {"error": result.stderr[-800:]}
        if (result.returncode != 0) != fails:
            raise RuntimeError(f"{' '.join(args)} returned {result.returncode}: {value} {result.stderr[-800:]}")
        return value

    def kill(self) -> None:
        run("docker", "kill", self.name)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"  ok: {message}", flush=True)


def moment(node: Node) -> str:
    """A time between two commits, with room on both sides."""
    time.sleep(1.5)
    value = node.sql("select to_char(clock_timestamp() at time zone 'utc', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00\"')")
    time.sleep(1.5)
    return value


SEED = """
insert into users (name, email, password, type, created_at, updated_at) values ('Admin', 'admin@example.com', 'old-password-hash', 'admin', now(), now());
insert into domains (name, display_name, lifecycle_state, revision, cache_epoch, created_at, updated_at) values
  ('example.com', 'example.com', 'active', 3, 1, now(), now()), ('shop.example.com', 'shop.example.com', 'active', 5, 2, now(), now());
insert into dns_records (domain_id, type, name, content, content_hash, ttl, mode, created_at, updated_at)
  select id, 'A', '@', '192.0.2.10', repeat('a', 64), 300, 'dns_only', now(), now() from domains;
insert into dns_clusters (name, location, api_url, api_key, server_id, nameservers, created_at, updated_at)
  values ('primary', 'eu', 'http://pdns.test', 'key', 'localhost', '[]', now(), now());
insert into dns_deployments (domain_id, dns_cluster_id, desired_revision, deployed_revision, status, active_rrsets, created_at, updated_at)
  select d.id, c.id, d.revision, d.revision, 'succeeded', '[]', now(), now() from domains d, dns_clusters c;
insert into edges (id, name, country_code, continent_code, enabled, active_sequence, identity_certificate_serial, created_at, updated_at)
  values ('00000000-0000-4000-8000-000000000001', 'singapore-1', 'SG', 'AS', true, 40, 'AAAA', now(), now());
select setval('edge_artifacts_sequence_seq', 40);
insert into audit_logs (actor_id, action, metadata, created_at) select id, 'auth.login', '{}', now() from users;
"""

# People and an edge that can get in at the chosen minute, and lose some or all of that access afterwards.
ACCESS_SEED = """
insert into users (name, email, password, type, remember_token, created_at, updated_at) values
  ('Leaver', 'leaver@example.com', 'leaver-hash', 'admin', 'remember-me', now(), now()),
  ('Second', 'second@example.com', 'second-hash', 'admin', null, now(), now()),
  ('Customer', 'customer@example.com', 'customer-hash', 'user', null, now(), now());
insert into domain_user (domain_id, user_id) select d.id, u.id from domains d, users u where u.email in ('leaver@example.com', 'second@example.com');
insert into personal_access_tokens (tokenable_type, tokenable_id, name, token, abilities, created_at, updated_at)
  select 'App\\Models\\User', id, email, md5(email), '["*"]', now(), now() from users where email in ('leaver@example.com', 'second@example.com');
insert into personal_access_token_domains (personal_access_token_id, domain_id)
  select t.id, d.id from personal_access_tokens t, domains d where t.name = 'second@example.com';
insert into edges (id, name, country_code, continent_code, enabled, active_sequence, identity_certificate_serial, identity_hash, registered_at, created_at, updated_at)
  values ('00000000-0000-4000-8000-000000000002', 'frankfurt-1', 'DE', 'EU', true, 40, 'CCCC', repeat('c', 64), now(), now(), now());
insert into sessions (id, user_id, payload, last_activity) select 'session-' || id, id, '', 0 from users;
insert into password_reset_tokens (email, token, created_at) values ('leaver@example.com', 'link', now());
"""

# The access taken away afterwards: one account and one edge are deleted, one administrator is demoted, unassigned and
# takes over the deleted account's address, and a token is narrowed.
ACCESS_LATER = """
delete from domain_user where user_id in (select id from users where email = 'leaver@example.com');
delete from users where email = 'leaver@example.com';
delete from domain_user where user_id = (select id from users where email = 'second@example.com')
  and domain_id = (select id from domains where name = 'shop.example.com');
update users set type = 'user', email = 'leaver@example.com' where email = 'second@example.com';
update personal_access_tokens set abilities = '["read"]', expires_at = '2031-01-01' where name = 'second@example.com';
delete from edges where name = 'frankfurt-1';
"""

# What happened after the chosen minute: the mistake, and ordinary work that edges and DNS have already received.
LATER = """
delete from domains where name = 'example.com';
update domains set revision = 12, cache_epoch = 4 where name = 'shop.example.com';
update dns_deployments set deployed_revision = 12, desired_revision = 12, active_rrsets = '[{"name":"later"}]'
  where domain_id in (select id from domains where name = 'shop.example.com');
insert into domains (name, display_name, lifecycle_state, revision, created_at, updated_at) values ('new.example.com', 'new.example.com', 'active', 2, now(), now());
update users set password = 'new-password-hash';
select setval('edge_artifacts_sequence_seq', 90);
update edges set active_sequence = 90, identity_certificate_serial = 'BBBB';
insert into audit_logs (actor_id, action, metadata, created_at) select id, 'domain.deleted', '{}', now() from users where email = 'admin@example.com';
"""


def seeded(stack: Stack, node: str = "db") -> Node:
    server = stack.start(node)
    stack.migrate(server)
    server.sql(SEED)
    return server


def phase_restore(stack: Stack) -> None:
    db = seeded(stack)
    db.sql(ACCESS_SEED)
    print("backup", db.tool("backup")["type"])
    at = moment(db)
    db.sql(ACCESS_LATER)
    db.sql(LATER)
    before = db.sql("select string_agg(name || ':' || revision, ',' order by name) from domains")

    failed = db.tool("prepare", "--time", "2020-01-01T00:00:00Z", fails=True)
    check("error" in failed, f"a moment before the first backup is refused: {failed['error'][:120]}")
    check(db.sql("select count(*) from pg_database where datname like 'cdnf\\_restore\\_%'", "postgres") == "0", "a failed restore leaves no database behind")

    plan = db.tool("prepare", "--time", at)
    lost = plan["lost"]
    check(lost["domains_created_since"]["names"] == ["new.example.com"], "the plan names the domain that will be removed")
    check(lost["domains_coming_back"]["names"] == ["example.com"], "the plan names the domain that comes back")
    check(lost["domains_changed_since"]["names"] == ["shop.example.com"], "the plan names the domain that loses changes")
    check(db.sql("select string_agg(name || ':' || revision, ',' order by name) from domains") == before, "preparing changes nothing live")
    check(lost["users_returning_disabled"]["names"] == ["leaver@example.com"], "the plan names the deleted account that comes back")
    check(lost["edges_returning_revoked"]["names"] == ["frankfurt-1"], "the plan names the deleted edge that comes back")
    check(db.sql("select count(*) from domains", plan["database"]) == "2", "the restored copy holds the chosen minute")

    result = db.tool("switch", "--database", plan["database"])
    kept = result["kept"]
    revisions = dict(line.split("|") for line in db.sql("select name, revision from domains").splitlines())
    check(int(revisions["shop.example.com"]) == 13, "a changed domain is published above the revision already delivered (13 > 12)")
    check(int(revisions["example.com"]) > 1_000_000, "a domain that comes back is published far above anything delivered before")
    check(db.sql("select cache_epoch from domains where name = 'shop.example.com'") == "4", "the cache epoch never goes back and is not flushed again")
    check(db.sql("select lifecycle_state from domains where name = 'new.example.com'") == "deprovisioning",
          "a domain created since returns only to be removed from DNS and the edges")
    check(int(db.sql("select currval(x) from (select nextval('domains_id_seq'), 'domains_id_seq'::regclass x) s")) > 3, "identifiers are not used again")
    check(int(db.sql("select last_value from edge_artifacts_sequence_seq")) > 90, "the edge sequence is past what was delivered")
    check(db.sql("select bool_and(active_sequence = (select last_value from edge_artifacts_sequence_seq)) from edges") == "t", "an edge's report is never ahead of the issued sequence")
    check(db.sql("select identity_certificate_serial from edges where name = 'singapore-1'") == "BBBB", "an edge keeps the identity it uses today")
    check(db.sql("select password from users where email = 'admin@example.com'") == "new-password-hash", "a changed password stays changed")
    check_access(db)
    check(db.sql("select count(*) from audit_logs where action = 'domain.deleted'") == "1", "the audit log keeps what happened")
    check('"later"' in db.sql("select active_rrsets::text from dns_deployments d join domains o on o.id = d.domain_id where o.name = 'shop.example.com'"),
          "DNS knows what it holds now, so later records are removed")
    check(db.sql("select desired_revision from dns_deployments d join domains o on o.id = d.domain_id where o.name = 'shop.example.com'") == "13", "DNS is asked for the new revision")
    check(db.sql("select string_agg(name || ':' || revision, ',' order by name) from domains", kept) == before, "the replaced database is kept unchanged")

    back = db.tool("switch", "--database", kept)
    check(db.sql("select lifecycle_state from domains where name = 'example.com'") == "deprovisioning",
          "switching back returns the replaced state: the domain it had deleted is removed from DNS and the edges again")
    check(int(db.sql("select revision from domains where name = 'shop.example.com'")) > 13, "switching back also moves forward")
    db.tool("remove", "--database", back["kept"])
    check(db.sql("select count(*) from pg_database where datname like 'cdnf\\_%'", "postgres") == "0", "no extra database is left")
    refused = db.tool("remove", "--database", "cdnf", fails=True)
    check("not a database a restore created" in refused["error"], "the live database is never removed")


def check_access(db: Node) -> None:
    returned = db.sql("select disabled_at is not null, remember_token is null, email like 'returned-%' from users where name = 'Leaver'")
    check(returned == "t|t|t", "a deleted account comes back disabled and signed out, and gives up the address another account has now")
    check(db.sql("select type || ' ' || email from users where name = 'Second'") == "user leaver@example.com", "a demoted administrator stays demoted")
    assigned = db.sql("select string_agg(u.name || ':' || d.name, ',' order by u.name, d.name) from domain_user a "
                      "join users u on u.id = a.user_id join domains d on d.id = a.domain_id where u.name = 'Second'")
    check(assigned == "Second:example.com", f"a removed assignment stays removed, and a domain that returns keeps its own: {assigned}")
    check(db.sql("select string_agg(name, ',') from personal_access_tokens") == "second@example.com", "the deleted account's API token is gone")
    check(db.sql("select abilities || ' ' || (expires_at is not null)::text from personal_access_tokens") == '["read"] true', "a narrowed token stays narrow")
    scope = db.sql("select string_agg(d.name, ',' order by d.name) from personal_access_token_domains a join domains d on d.id = a.domain_id")
    check(scope == "example.com,shop.example.com", f"a token limited to domains stays limited to them when one returns: {scope}")
    edge = db.sql("select enabled, identity_revoked_at is not null, identity_certificate_serial is null, identity_hash is null, registered_at is null "
                  "from edges where name = 'frankfurt-1'")
    check(edge == "f|t|t|t|t", f"a deleted edge comes back disabled and revoked: {edge}")
    check(db.sql("select (select count(*) from sessions) + (select count(*) from password_reset_tokens)") == "0",
          "no session or password reset link of the restored moment works")


# Runs the tool and stops the process dead at one step of a switch, as a lost server or a stopped container does.
CUT_OFF = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("tool", "/usr/local/lib/cdnf/database_recovery.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
point, database = sys.argv[1], sys.argv[2]
rename, record = tool.rename, tool.record
def cut_rename(old, new, seconds=30):
    if point == "fenced" and old == tool.DATABASE:
        os._exit(9)
    rename(old, new, seconds)
    if (point == "renamed" and old == tool.DATABASE) or (point == "published" and new == tool.DATABASE):
        os._exit(9)
def cut_record(entry, step=""):
    record(entry, step)
    if point == step:
        os._exit(9)
tool.rename, tool.record = cut_rename, cut_record
tool.main(["switch", "--database", database])
"""


def cut_off(db: Node, point: str, database: str) -> None:
    result = subprocess.run(["docker", "exec", "-i", db.tool_name, "python3", "-", point, database], input=CUT_OFF,
                            capture_output=True, text=True, timeout=600)
    check(result.returncode == 9, f"the switch is cut off at '{point}' ({result.returncode} {result.stdout[-300:]})")


def phase_cutoff(stack: Stack) -> None:
    db = seeded(stack)
    db.tool("backup")
    at = moment(db)
    db.sql("update domains set revision = 12 where name = 'shop.example.com'")

    def revision(database: str = "cdnf") -> str:
        return db.sql("select revision from domains where name = 'shop.example.com'", database)

    for point in ("fenced", "renamed", "build", "publish", "published"):
        for ending in ("finish", "undo"):
            db.sql("update domains set revision = 12 where name = 'shop.example.com'")
            copy = db.tool("prepare", "--time", at)["database"]
            cut_off(db, point, copy)
            state = db.tool("switch-state")
            check(not state["running"] and state["interrupted"]["source"] == copy, f"{point}: the next run sees the cut-off switch")
            check("cut off" in db.tool("prepare", "--time", at, fails=True)["error"], f"{point}: no restore starts over it")
            check("cut off" in db.tool("switch", "--database", copy, fails=True)["error"], f"{point}: no switch starts over it")
            check("cut off" in db.tool("remove", "--database", copy, fails=True)["error"], f"{point}: its databases cannot be removed")
            if ending == "undo" and point == "published":
                check("finish" in db.tool("undo", fails=True)["error"], "published: a switch that took the live name is finished, not undone")
                ending = "finish"
            db.tool(ending)
            if ending == "finish":
                check(revision() == "13", f"{point}: finishing moves past the replaced database, not blind (13)")
            else:
                check(revision() == "12", f"{point}: undoing leaves the live database as it was")
                db.tool("remove", "--database", copy)
            check(db.sql("insert into domain_name_tombstones (name, source_domain_id, deprovisioned_at, reclaim_after, created_at, updated_at) "
                         "values ('probe.example.com', 1, now(), now(), now(), now()); delete from domain_name_tombstones; select 1") == "1",
                  f"{point}: the live database takes writes again")
            after = db.tool("switch-state")
            check(after["interrupted"] is None, f"{point}: nothing is left to end")
            for name in after["databases"]:
                db.tool("remove", "--database", name)


def phase_domain(stack: Stack) -> None:
    db = seeded(stack)
    db.sql("update domains set active_tls_certificate_id = null")
    db.sql(ACCESS_SEED)
    db.tool("backup")
    at = moment(db)
    db.sql("delete from domains where name = 'example.com'; insert into domain_name_tombstones (name, source_domain_id, deprovisioned_at, reclaim_after, created_at, updated_at) "
           "values ('example.com', 1, now(), now() + interval '1 day', now(), now()); update domains set revision = 9 where name = 'shop.example.com'")
    copy = db.tool("prepare", "--time", at)["database"]
    preview = db.tool("domain", "--name", "example.com", "--database", copy)
    check(not preview["applied"] and preview["rows"]["dns_records"] == 1, "the preview lists the rows and changes nothing")
    check(db.sql("select count(*) from domains where name = 'example.com'") == "0", "nothing is applied without --apply")
    db.tool("domain", "--name", "example.com", "--database", copy, "--apply")
    check(db.sql("select count(*) from dns_records r join domains d on d.id = r.domain_id where d.name = 'example.com'") == "1", "the deleted domain and its record are back")
    check(int(db.sql("select revision from domains where name = 'example.com'")) > 1_000_000, "it is published above anything delivered before")
    check(db.sql("select revision from domains where name = 'shop.example.com'") == "9", "the rest of the platform is untouched")
    check(db.sql("select count(*) from domain_name_tombstones where name = 'example.com'") == "0", "the reclaim cooldown does not block it")
    db.sql("delete from dns_records where domain_id = (select id from domains where name = 'example.com')")
    db.tool("domain", "--name", "example.com", "--database", copy, "--apply")
    check(db.sql("select count(*) from dns_records") == "2", "a damaged domain gets its records back")
    db.sql("delete from domain_user where domain_id = (select id from domains where name = 'shop.example.com'); "
           "insert into domain_user (domain_id, user_id) select d.id, u.id from domains d, users u where d.name = 'shop.example.com' and u.name = 'Customer'; "
           "update dns_deployments set tombstone = true, status = 'deprovisioned' where domain_id = (select id from domains where name = 'shop.example.com')")
    db.tool("domain", "--name", "shop.example.com", "--database", copy, "--apply")
    assigned = db.sql("select string_agg(u.name, ',') from domain_user a join users u on u.id = a.user_id join domains d on d.id = a.domain_id "
                      "where d.name = 'shop.example.com'")
    check(assigned == "Customer", f"a domain that is still there keeps who is assigned to it today: {assigned}")
    check(db.sql("select count(*) from dns_deployments where tombstone") == "0", "a domain that stays is not left marked as removed")
    db.sql("update domains set lifecycle_state = 'deprovisioning', deprovision_after = now() where name = 'example.com'")
    retiring = db.tool("prepare", "--time", moment(db))["database"]
    refused = db.tool("domain", "--name", "example.com", "--database", retiring, fails=True)
    check("already being deleted" in refused["error"], "a copy from after the deletion request is refused")
    missing = db.tool("domain", "--name", "missing.example.com", "--database", copy, fails=True)
    check("no domain" in missing["error"], "a name the copy does not hold is refused")


def phase_service(stack: Stack) -> None:
    db = seeded(stack)
    db.tool_container({"CDNF_RECOVERY_TICK_SECONDS": "3", "CDNF_RECOVERY_COPY_SECONDS": "20", "CDNF_RECOVERY_TRIAL_HOURS": "24"})
    run("docker", "exec", "-d", db.tool_name, "sh", "-c", f"python3 {TOOL} run > /tmp/service.log 2>&1")

    def status() -> dict:
        row = db.sql("select data from database_recovery_status")
        return json.loads(row) if row else {}

    wait_for("the first full backup, stored log and trial restore", lambda: status().get("copies", 0) >= 1 and status().get("trial_ok") is True
             and status().get("log_stored_at", 0) > 0, 120)
    first = status()
    check(first["copies"] >= 1 and first["trial_seconds"] > 0, f"the service took a backup and tried a restore in {first['trial_seconds']} s")
    wait_for("the next incremental backup", lambda: status().get("copies", 0) >= 2, 90)
    kinds = [b["type"] for b in db.tool("status")["backups"]]
    check(kinds[0] == "full" and "incr" in kinds, f"later backups hold only what changed: {kinds}")
    stored = status()["log_stored_at"]
    wait_for("the log age to advance with an idle application", lambda: status()["log_stored_at"] > stored, 150)
    check(True, "log files keep arriving while the application is idle")
    point = db.tool("restore-point", "before-upgrade")
    check(point["stored"], "a named restore point is stored")
    db.sql("delete from domains")
    plan = db.tool("prepare", "--point", "before-upgrade")
    check(plan["rows"]["domains"] == 2, "the restore point returns the state before the change")


def phase_failover(stack: Stack) -> None:
    primary = seeded(stack)
    primary.sql("create role replicator replication login password 'replica'")
    run("docker", "exec", primary.name, "sh", "-c", f"echo 'host replication replicator all scram-sha-256' >> {PGDATA}/pg_hba.conf && pg_ctl -D {PGDATA} reload")
    primary.tool("backup")
    standby = stack.start("standby", initialize=False)
    run("docker", "run", "--rm", "--network", stack.prefix, "--memory", "256m", "--user", "70:70", "-v", f"{standby.data}:/var/lib/postgresql",
        "-e", "PGPASSWORD=replica", "--entrypoint", "sh", stack.image, "-c",
        f"mkdir -p {PGDATA} && chmod 700 {PGDATA} && pg_basebackup -h {primary.name} -U replicator -D {PGDATA} -R -X stream")
    standby.boot()
    check(standby.sql("select pg_is_in_recovery()") == "t", "the standby follows the primary")
    at_before = moment(primary)
    primary.sql("insert into domains (name, display_name, lifecycle_state, revision, created_at, updated_at) values ('before-failover.example.com', 'b', 'active', 1, now(), now())")
    wait_for("replication", lambda: standby.sql("select count(*) from domains") == "3")
    primary.kill()
    standby.sql("select pg_promote(true)")
    standby.sql("insert into domains (name, display_name, lifecycle_state, revision, created_at, updated_at) values ('after-failover.example.com', 'a', 'active', 1, now(), now())")
    at_after = moment(standby)
    standby.sql("delete from domains")
    after = standby.tool("prepare", "--time", at_after)
    check(after["rows"]["domains"] == 4, "a minute after the failover is restored from the same repository")
    before = standby.tool("prepare", "--time", at_before)
    check(before["rows"]["domains"] == 2, "a minute before the failover is restored too")
    check(standby.tool("backup", "--type", "incr")["type"] == "incr", "the new primary continues the backups")


def phase_lost(stack: Stack) -> None:
    old = seeded(stack, "old")
    old.tool("backup")
    old.sql("update domains set revision = 8 where name = 'shop.example.com'")
    old.sql("select txid_current()")
    old.tool("restore-point", "last-stored")
    old.kill()
    new = stack.start("new")
    stack.migrate(new)
    plan = new.tool("prepare")
    check(plan["lost"] is None and plan["rows"]["domains"] == 2, "a replacement server is restored from the repository alone")
    result = new.tool("switch", "--database", plan["database"])
    check(not result["compared_with_live"], "without a live database the large step is used")
    check(int(new.sql("select revision from domains where name = 'shop.example.com'")) == 1_000_008, "revisions are far past anything delivered")
    check(int(new.sql("select last_value from edge_artifacts_sequence_seq")) > 1_000_000, "so are sequences")
    check(new.tool("backup")["type"] in ("full", "incr"), "the replacement server can back up to the same repository")


def phase_outage(stack: Stack) -> None:
    """The repository does not answer at all: a black hole address, as a lost network gives."""
    stack.environment.update({
        "PGBACKREST_REPO1_TYPE": "s3", "PGBACKREST_REPO1_S3_ENDPOINT": "192.0.2.1", "PGBACKREST_REPO1_S3_BUCKET": "backups",
        "PGBACKREST_REPO1_S3_REGION": "us-east-1", "PGBACKREST_REPO1_S3_KEY": "test", "PGBACKREST_REPO1_S3_KEY_SECRET": "test",
        "PGBACKREST_REPO1_PATH": "/control", "PGBACKREST_ARCHIVE_PUSH_QUEUE_MAX": "64MiB", "PGBACKREST_IO_TIMEOUT": "5",
        "PGBACKREST_DB_TIMEOUT": "10", "PGBACKREST_PROTOCOL_TIMEOUT": "15",
    })
    db = stack.start("db", settings=("max_wal_size=96MB", "min_wal_size=32MB", "checkpoint_timeout=30s"))
    db.sql("create table filler (id int, body text)")
    started = time.time()
    peak = 0
    # About 400 MiB of log against a 64 MiB queue. The test stops if the directory would grow with it.
    for round_number in range(25):
        db.sql(f"insert into filler select i, repeat(md5((i + {round_number})::text), 30) from generate_series(1, 16000) i; truncate filler; select pg_switch_wal(); checkpoint")
        size = int(run("docker", "exec", db.name, "du", "-sm", f"{PGDATA}/pg_wal").split()[0])
        peak = max(peak, size)
        check_quiet = db.sql("select txid_current()")
        assert check_quiet, "the database stopped answering"
    written = int(db.sql("select pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')::bigint / 1048576"))
    check(written > 350, f"{written} MiB of log was written while the repository did not answer")
    # The queue is checked before each push, so a little more than the bound can wait while one push times out.
    wait_for("the waiting log to fall to its bound", lambda: int(run("docker", "exec", db.name, "du", "-sm", f"{PGDATA}/pg_wal").split()[0]) < 260, 240)
    final = int(run("docker", "exec", db.name, "du", "-sm", f"{PGDATA}/pg_wal").split()[0])
    check(peak < 420 and final < 260, f"the log directory stayed bounded: peak {peak} MiB, now {final} MiB, after {time.time() - started:.0f} s")
    check(db.sql("insert into filler values (1, 'still writing'); select count(*) from filler") == "1", "the database still accepts writes")
    logs = run("docker", "logs", "--tail", "400", db.name) + subprocess.run(["docker", "logs", db.name], capture_output=True, text=True).stderr
    check("dropped WAL file" in logs, "dropped log is written to the database log")


def phase_damaged(stack: Stack) -> None:
    db = seeded(stack)
    db.tool("backup")
    at = moment(db)
    db.sql("update domains set revision = 6 where name = 'shop.example.com'")
    run("docker", "exec", "--user", "70", db.tool_name, "sh", "-c",
        "file=$(find /repository/backup/control -type f -name '*' ! -name '*.manifest*' ! -name '*.info*' ! -path '*history*' -size +4k | head -1); "
        "test -n \"$file\" && dd if=/dev/urandom of=\"$file\" bs=1k seek=2 count=2 conv=notrunc 2>/dev/null")
    failed = db.tool("prepare", "--time", at, fails=True)
    check("error" in failed, f"a damaged copy stops the restore: {failed['error'][:160]}")
    check(db.sql("select revision from domains where name = 'shop.example.com'") == "6", "the live database is as it was")
    check(db.sql("select count(*) from pg_database where datname like 'cdnf\\_%'", "postgres") == "0", "no half restored database remains")
    trial = db.tool("trial", fails=True)
    check(trial["trial_ok"] is False and trial["trial_error"], "the trial restore reports the damage")


def phase_rendered(stack: Stack) -> None:
    """The bundle Fleet renders: its own database and database-backup services, driven by Fleet's own commands."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from cdnfoundry_fleet.cli import parse_env as env_values
    from cdnfoundry_fleet.database_recovery_ops import RecoveryOps
    from cdnfoundry_fleet.render import Renderer
    from cdnfoundry_fleet.state import FleetState

    with tempfile.TemporaryDirectory(prefix=stack.prefix) as directory:
        root = Path(directory)
        repository = root / "repository"
        repository.mkdir()
        run("docker", "run", "--rm", "--user", "0", "--memory", "256m", "-v", f"{repository}:/repository", "--entrypoint", "chown",
            stack.image, "70:70", "/repository")
        store = FleetState(root / "state")
        with store.locked():
            store.init({"operator_domain": "ops.example.com", "platform_domain": "example.net", "release": "v1.0.0", "acme_email": "ops@example.com"})
            store.add_node(store.load(), {"name": "control-1", "role": "control", "region": "eu", "location": "control-1",
                                          "public_ipv4": "192.0.2.10", "bind_ipv4": "0.0.0.0"})
        store.configure_feature(store.load(), "database_recovery", {"enabled": True, "repository": {"type": "path", "path": str(repository)}})
        Renderer(ROOT, store, root / "bundles").render(store.load())
        bundle = root / "bundles/control-1"
        # Smaller than on a real host, so the test fits beside other work. Nothing else of the services is changed.
        (bundle / "compose.override.yml").write_text(
            "services:\n  control-db: {mem_limit: 768m, cpus: 2}\n  database-backup: {mem_limit: 768m, cpus: 2}\n")
        environment = {**os.environ, "COMPOSE_PROJECT_NAME": stack.prefix, "CDNF_CONTROL_DB_IMAGE": stack.image}

        def shell(_node: dict, command: str, stdin: str | None) -> str:
            result = subprocess.run(["sh", "-c", command], cwd=bundle, env=environment, input=stdin, capture_output=True, text=True, timeout=900)
            if result.returncode != 0:
                raise RuntimeError(f"{command[:120]} failed: {(result.stdout + result.stderr)[-1200:]}")
            return result.stdout

        compose = "docker compose --env-file .env.prod --profile database-recovery"
        ops = RecoveryOps(store, run=shell, apply_config=lambda: None, leader=lambda: None, say=lambda _m: None)
        try:
            shell({}, f"{compose} up -d --no-deps control-db", None)
            query = f"{compose} exec -T control-db psql -X -q -A -t -v ON_ERROR_STOP=1 -U cdnf -d cdnf -f -"
            wait_for("the rendered database", lambda: shell({}, query, "select 1").strip() == "1", 120)
            network = f"{stack.prefix}_control"
            service = shell({}, f"{compose} ps -q control-db", None).strip()
            alias = f"{stack.prefix}-rendered-db"
            run("docker", "network", "disconnect", network, service)
            run("docker", "network", "connect", "--alias", "control-db", "--alias", alias, network, service)
            stack.migrate(SimpleNamespace(name=alias), network=network, password=env_values(bundle / ".env.prod")["CONTROL_DB_PASSWORD"])
            shell({}, query, SEED)
            shell({}, f"{compose} up -d --no-deps database-backup", None)

            def recorded() -> dict:
                row = shell({}, query, "select data from database_recovery_status").strip()
                return json.loads(row) if row else {}

            wait_for("the rendered service to back up and try a restore", lambda: recorded().get("copies", 0) >= 1 and recorded().get("trial_ok") is True, 300)
            check(True, f"the rendered service took a backup and tried a restore: {recorded()['trial_seconds']} s")
            shell({}, f"{compose} exec -T database-backup python3 {TOOL} healthy", None)
            check(True, "its health check passes with a read-only file system and no added capability")
            status = ops.status()
            check(status["repository"] == "ok" and status["switch"] is None, f"Fleet reads its status: {status.get('repository')}")
            check(ops.restore_point("before-change")["stored"], "Fleet stores a restore point through it")
            shell({}, query, "delete from domains")
            plan = ops.prepare(point="before-change")
            check(plan["rows"]["domains"] == 2, "Fleet prepares a restore through it")
            state = ops._tool("switch-state")
            check(not state["running"] and state["interrupted"] is None and state["databases"] == [plan["database"]], "Fleet reads the switch state")
            result = ops._tool("switch", "--database", plan["database"])
            check(shell({}, query, "select count(*) from domains where lifecycle_state = 'active'").strip() == "2", "the switch runs inside the rendered service")
            check(result["compared_with_live"], "it compared with the replaced database")
            ops.remove(result["kept"])
        except BaseException:
            print(subprocess.run(["sh", "-c", f"{compose} logs --tail 40"], cwd=bundle, env=environment, capture_output=True, text=True).stdout[-4000:])
            raise
        finally:
            subprocess.run(["sh", "-c", f"{compose} --profile control down -v --remove-orphans"], cwd=bundle, env=environment, capture_output=True, text=True, timeout=300)
            run("docker", "run", "--rm", "--user", "0", "--memory", "256m", "-v", f"{repository}:/repository", "--entrypoint", "sh",
                stack.image, "-c", "rm -rf /repository/*", check=False)


# A stand-in for the repository sends 4 MiB; the tool's limit is 1 MiB a second.
BANDWIDTH = """
import importlib.util, os, socket, threading, time
os.environ.update({"PGBACKREST_REPO1_TYPE": "s3", "PGBACKREST_REPO1_S3_ENDPOINT": "127.0.0.1:8099", "CDNF_RECOVERY_BANDWIDTH_MIB": "1", "CDNF_RECOVERY_DIR": "/tmp/work"})
spec = importlib.util.spec_from_file_location("tool", "/usr/local/lib/cdnf/database_recovery.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
def serve():
    server = socket.socket()
    server.bind(("127.0.0.1", 8099))
    server.listen()
    while True:
        client, _ = server.accept()
        client.sendall(b"x" * 4194304)
        client.close()
threading.Thread(target=serve, daemon=True).start()
time.sleep(0.5)
with tool.throttled() as route:
    started = time.monotonic()
    client = socket.create_connection(("127.0.0.1", int(route[1].split("=")[1])))
    received = 0
    while chunk := client.recv(65536):
        received += len(chunk)
    print(received, time.monotonic() - started)
"""


def phase_bandwidth(stack: Stack) -> None:
    received, seconds = run("docker", "run", "--rm", "-i", "--memory", "256m", "--cpus", "1", "-v", f"{SCRIPT}:{TOOL}:ro",
                            "--entrypoint", "python3", stack.image, "-", input_text=BANDWIDTH).split()
    check(int(received) == 4194304 and 3 <= float(seconds) <= 8, f"backups and restores are held to the limit: 4 MiB took {float(seconds):.1f} s at 1 MiB/s")


# The S3 server the platform's optional object store uses, as the backup repository.
S3_IMAGE = "chrislusf/seaweedfs:4.58@sha256:f26673b1a6c7545d8b68f70513ebe07b71d2c5d1173357039e5b679bcb5ea168"


def phase_s3(stack: Stack) -> None:
    """A real S3 server over TLS: store, encrypt, and restore."""
    name = f"{stack.prefix}-s3"
    identities = {"identities": [{"name": "backup", "credentials": [{"accessKey": "test-access", "secretKey": "test-secret-key"}],
                                  "actions": ["Admin", "Read", "Write", "List"]}]}
    start = ("cd /tmp && openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=s3.test -keyout key.pem -out cert.pem 2>/dev/null; "
             f"echo '{json.dumps(identities)}' > s3.json; "
             "exec weed server -dir=/data -s3 -s3.port=8333 -s3.config=/tmp/s3.json -s3.cert.file=/tmp/cert.pem -s3.key.file=/tmp/key.pem")
    stack.containers.append(name)
    run("docker", "run", "-d", "--name", name, "--network", stack.prefix, "--network-alias", "s3.test", "--memory", "768m", "--cpus", "2",
        "--tmpfs", "/data:size=512m", "--entrypoint", "sh", S3_IMAGE, "-c",
        "command -v openssl >/dev/null || apk add --no-cache openssl >/dev/null; " + start)
    wait_for("the bucket", lambda: "backups" in run("docker", "exec", "-i", name, "weed", "shell", input_text="s3.bucket.create -name backups\ns3.bucket.list\n"), 120)
    stack.environment.update({
        "PGBACKREST_REPO1_TYPE": "s3", "PGBACKREST_REPO1_S3_ENDPOINT": "s3.test", "PGBACKREST_REPO1_STORAGE_PORT": "8333",
        "PGBACKREST_REPO1_STORAGE_VERIFY_TLS": "n", "PGBACKREST_REPO1_S3_URI_STYLE": "path", "PGBACKREST_REPO1_S3_BUCKET": "backups",
        "PGBACKREST_REPO1_S3_REGION": "us-east-1", "PGBACKREST_REPO1_S3_KEY": "test-access", "PGBACKREST_REPO1_S3_KEY_SECRET": "test-secret-key",
        "PGBACKREST_REPO1_PATH": "/control",
    })
    db = seeded(stack)
    db.tool_container({"CDNF_RECOVERY_BANDWIDTH_MIB": "50"})
    check(db.tool("backup")["type"] == "full", "a full backup is stored in the S3 repository through the bandwidth limit")
    at = moment(db)
    db.sql("delete from domains")
    plan = db.tool("prepare", "--time", at)
    check(plan["rows"]["domains"] == 2, "the chosen moment is restored from the S3 repository")
    check(db.tool("status")["repository"] == "ok", "the repository reports that it is sound")


PHASES = {"cutoff": phase_cutoff, "rendered": phase_rendered, "s3": phase_s3, "bandwidth": phase_bandwidth, "restore": phase_restore, "domain": phase_domain, "service": phase_service, "failover": phase_failover,
          "lost": phase_lost, "outage": phase_outage, "damaged": phase_damaged}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Control database image")
    parser.add_argument("--core-image", default="cdnfoundry-dev-core:latest", help="Application image that runs the migrations")
    parser.add_argument("--core-vendor", help="Volume with the PHP dependencies, when the image does not hold them")
    parser.add_argument("phase", choices=sorted(PHASES))
    args = parser.parse_args()
    started = time.time()
    with Stack(args.image, args.core_image, args.core_vendor) as stack:
        PHASES[args.phase](stack)
    print(f"phase {args.phase} passed in {time.time() - started:.0f} s")


if __name__ == "__main__":
    main()
