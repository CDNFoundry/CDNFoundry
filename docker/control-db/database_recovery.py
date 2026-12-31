#!/usr/bin/env python3
"""Return the control database to any minute, with pgBackRest.

`run` is the long-running service: it keeps the repository supplied with hourly incremental backups (the stored
write-ahead log is PostgreSQL's own archive_command), tries a restore into a disposable database at an interval, and
records what it saw in the control database. The other commands are what Fleet runs on request.

A restore never touches the live database. The chosen minute is restored into a throwaway PostgreSQL in the work
directory, copied from there into a new database on the live server, and checked. Only `switch` renames databases, and it
keeps the replaced one. It records each step in the database server before taking it, so a switch that is cut off is seen
by the next command and either finished (`finish`) or undone (`undo`). Before the new database takes the live name, every number that edges and DNS have already seen is
moved past what they hold, so nothing ever goes backwards.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

STANZA = "control"
DATABASE = os.environ.get("PGDATABASE", "cdnf")
WORK = Path(os.environ.get("CDNF_RECOVERY_DIR", "/var/lib/cdnf-recovery"))
FULL_DAYS = int(os.environ.get("CDNF_RECOVERY_FULL_DAYS") or 7)
TRIAL_HOURS = int(os.environ.get("CDNF_RECOVERY_TRIAL_HOURS") or 24)
BANDWIDTH_MIB = int(os.environ.get("CDNF_RECOVERY_BANDWIDTH_MIB") or 0)
COPY_EVERY = int(os.environ.get("CDNF_RECOVERY_COPY_SECONDS") or 3600)
TICK = int(os.environ.get("CDNF_RECOVERY_TICK_SECONDS") or 60)
# The log has stopped being stored when nothing new was confirmed in the repository for this long.
LOG_STALE_SECONDS = 300
RESTORE_PREFIX, KEPT_PREFIX = "cdnf_restore_", "cdnf_before_"
# A switch in progress is recorded as the comment of the `postgres` database: it is replicated and survives a failover.
JOURNAL = "cdnf-switch:"
STAMPED = re.compile(r"^cdnf_(restore|before)_[0-9]{8}_[0-9]{6}$")

# Every counter the platform compares against something it has already handed to an edge or a DNS node. A test reads the
# schema and fails when a revision, sequence, serial or epoch column is added without a decision here.
#   (table, key columns, column, step): a value becomes at least `what the live database held + step`.
DELIVERED_COUNTERS = (
    ("domains", ("id",), "revision", 1),
    # A full purge raises the epoch. Equal to the live one keeps the cache; lower would serve purged content again.
    ("domains", ("id",), "cache_epoch", 0),
    ("edge_pools", ("id",), "revision", 1),
    ("edge_pool_endpoints", ("id",), "revision", 1),
    ("edge_pool_endpoints", ("id",), "gateway_revision", 0),
    ("emergency_modes", ("id",), "revision", 1),
    ("platform_dns_settings", ("id",), "revision", 1),
    # The platform zone's SOA serial. Customer zones use domains.revision.
    ("platform_dns_settings", ("id",), "soa_serial", 1),
    ("system_settings", ("group",), "revision", 1),
    ("control_plane_state", ("id",), "epoch", 0),
    # Edges apply a security overlay only when it is newer than the one they hold.
    ("domains", ("id",), "security_overlay_sequence", 1),
    ("purge_log_state", ("id",), "pruned_sequence", 0),
)
# Edges hold the highest revision of the whole table as the version of the set, and fetch again only when it differs.
# Every row moves past the replaced database's highest, so the version is one no edge has seen.
SET_VERSIONS = (("challenge_keys", "revision"), ("rate_mitigations", "revision"))
# What is added when the live database cannot be read (a lost server): more changes than any platform makes between a
# stored minute and the loss. Serials stay far inside the 32-bit DNS range.
BLIND_STEP = 1_000_000
SEQUENCE_STEP, BLIND_SEQUENCE_STEP = 1_000, 10_000_000

# History of what was delivered, and records that must survive a restore: taken from the replaced database as they are.
HISTORY_TABLES = ("audit_logs", "audit_chain_state", "platform_freezes", "change_log_objects", "change_log", "change_log_heads",
                  "change_log_segments", "change_log_snapshots", "dns_zone_changes", "usage_counter_producers", "usage_coverages")
# What DNS holds now. Restoring the older record would leave records added since in PowerDNS for ever.
DELIVERED_TABLES = ("dns_deployments", "platform_dns_deployments")
# Who may get in is what the live database says today, not what it said at the restored moment: a restore does not undo
# a renewed certificate, a revocation, a changed password or address, a disabled account, a demotion or a narrowed token.
CARRIED_COLUMNS = {
    "edges": ("identity_hash", "identity_revoked_at", "registered_at", "identity_certificate_serial", "identity_certificate_expires_at",
              "identity_csr_hash", "identity_certificate", "bootstrap_token_hash", "bootstrap_consumed_at", "bootstrap_expires_at",
              "pending_identity_certificate", "pending_identity_certificate_serial", "pending_identity_certificate_expires_at",
              "pending_identity_csr_hash"),
    "users": ("email", "email_verified_at", "type", "password", "remember_token", "disabled_at", "app_authentication_secret",
              "app_authentication_recovery_codes"),
    "personal_access_tokens": ("abilities", "expires_at", "allowed_networks", "confirmed_at"),
}
# Cleared on an edge that was deleted since the restored moment: it comes back retired, and enrolls again to serve.
REVOKED_EDGE_COLUMNS = ("identity_hash", "identity_certificate_serial", "identity_certificate_expires_at", "identity_csr_hash",
                        "identity_certificate", "bootstrap_token_hash", "bootstrap_expires_at", "pending_identity_certificate",
                        "pending_identity_certificate_serial", "pending_identity_certificate_expires_at", "pending_identity_csr_hash",
                        "registered_at")
# Rows of a domain that say who may work with it.
ACCESS_TABLES = ("domain_user", "personal_access_token_domains")
# Rows of a domain that are compiled or recorded from its settings; a reconcile makes them again.
DERIVED_DOMAIN_TABLES = ("dns_deployments", "domain_edge_cells", "domain_edge_placements", "edge_artifacts", "edge_revisions",
                         "security_events", "usage_rollups", "cache_purges", "operations", "tls_orders")


class Failure(Exception):
    pass


def say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp() -> str:
    return now().strftime("%Y%m%d_%H%M%S")


def command(args: list[str], *, input_text: str | None = None, check: bool = True, timeout: int = 14400, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    result = subprocess.run(args, input=input_text, capture_output=True, text=True, timeout=timeout, env=env)
    if check and result.returncode != 0:
        lines = (result.stderr or result.stdout).strip().splitlines()
        # pgBackRest and PostgreSQL mark the line that says what went wrong; what follows it is detail.
        tail = " | ".join([" ".join(line.split()) for line in lines if "ERROR" in line][:3] or lines[-4:])
        raise Failure(f"{Path(args[0]).name} failed ({result.returncode}): {tail[:600]}")
    return result


# -- PostgreSQL -------------------------------------------------------------------------------------------

def psql(sql: str, database: str = DATABASE, *, server: list[str] | None = None) -> str:
    return command(["psql", "-X", "-q", "-A", "-t", "-F", "\t", "-v", "ON_ERROR_STOP=1", *(server or []), "-d", database, "-f", "-"],
                   input_text=sql).stdout.rstrip("\n")


def rows(sql: str, database: str = DATABASE, **options: Any) -> list[list[str]]:
    return [line.split("\t") for line in psql(sql, database, **options).splitlines() if line]


def quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def is_primary() -> bool:
    return psql("select pg_is_in_recovery()", "postgres") == "f"


def database_exists(name: str) -> bool:
    return psql(f"select 1 from pg_database where datname = {quote(name)}", "postgres") == "1"


def columns(table: str, database: str) -> list[str]:
    """Stored columns of a table in their order; empty when the schema of this database does not have it."""
    return [row[0] for row in rows(
        "select column_name from information_schema.columns where table_schema = 'public' and is_generated = 'NEVER' "
        f"and table_name = {quote(table)} order by ordinal_position", database)]


def shared_columns(table: str, first: str, second: str) -> list[str]:
    other = set(columns(table, second))
    return [name for name in columns(table, first) if name in other]


def copy_out(sql: str, database: str) -> str:
    return command(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", database, "-c", f"COPY ({sql}) TO STDOUT"]).stdout


# -- pgBackRest -------------------------------------------------------------------------------------------

@contextmanager
def throttled() -> Iterator[list[str]]:
    """Route a copy or restore through a local proxy that limits its speed. The stored log is not slowed."""
    endpoint = os.environ.get("PGBACKREST_REPO1_S3_ENDPOINT")
    if BANDWIDTH_MIB <= 0 or os.environ.get("PGBACKREST_REPO1_TYPE") != "s3" or not endpoint:
        yield []
        return
    host, _, port = endpoint.removeprefix("https://").partition(":")
    port = port or os.environ.get("PGBACKREST_REPO1_STORAGE_PORT") or "443"
    listen = 9443
    rate = BANDWIDTH_MIB * 1024 * 1024
    WORK.mkdir(parents=True, exist_ok=True)
    config = WORK / "bandwidth.cfg"
    config.write_text(f"""global
  maxconn 64
resolvers system
  parse-resolv-conf
defaults
  mode tcp
  timeout connect 10s
  timeout client 1h
  timeout server 1h
listen repository
  bind 127.0.0.1:{listen}
  filter bwlim-in upload default-limit {rate} default-period 1s
  filter bwlim-out download default-limit {rate} default-period 1s
  tcp-request content set-bandwidth-limit upload
  tcp-request content set-bandwidth-limit download
  server repository {host}:{port} resolvers system init-addr libc,none
""")
    proxy = subprocess.Popen(["haproxy", "-db", "-f", str(config)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.5)
        if proxy.poll() is not None:
            raise Failure("the bandwidth limit proxy did not start")
        yield ["--repo1-storage-host=127.0.0.1", f"--repo1-storage-port={listen}"]
    finally:
        proxy.terminate()
        proxy.wait(10)


def pgbackrest(*args: str, check: bool = True, timeout: int = 14400, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return command(["pgbackrest", f"--stanza={STANZA}", "--log-level-console=warn", "--log-level-file=off", *args],
                   check=check, timeout=timeout, env=env)


def repository() -> dict[str, Any]:
    """What the repository holds: backups and the newest stored log file."""
    output = pgbackrest("info", "--output=json", timeout=120).stdout
    stanzas = json.loads(output or "[]")
    stanza = stanzas[0] if stanzas else {}
    status = (stanza.get("status") or {}).get("message", "missing")
    backups = [{"label": b["label"], "type": b["type"], "started": b["timestamp"]["start"], "finished": b["timestamp"]["stop"],
                "size_bytes": b.get("info", {}).get("repository", {}).get("delta", 0)} for b in stanza.get("backup", [])]
    newest_log = max((a["max"] for a in stanza.get("archive", []) if a.get("max")), default=None)
    return {"status": status, "backups": backups, "newest_log": newest_log}


def ensure_repository() -> None:
    if repository()["status"] not in ("ok", "no valid backups"):
        pgbackrest("stanza-create", timeout=300)


def backup(kind: str | None = None) -> dict[str, Any]:
    ensure_repository()
    held = repository()["backups"]
    if kind is None:
        fulls = [b["finished"] for b in held if b["type"] == "full"]
        kind = "full" if not fulls or time.time() - max(fulls) >= FULL_DAYS * 86400 else "incr"
    with throttled() as route:
        pgbackrest(f"--type={kind}", "--start-fast", *route, "backup")
    return repository()["backups"][-1]


# -- the service ------------------------------------------------------------------------------------------

def read_status() -> dict[str, Any]:
    try:
        return json.loads((WORK / "status.json").read_text())
    except (OSError, ValueError):
        return {}


def write_status(status: dict[str, Any]) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    temporary = WORK / "status.json.new"
    temporary.write_text(json.dumps(status))
    temporary.replace(WORK / "status.json")


def publish(status: dict[str, Any]) -> None:
    """Hand the facts to the control plane, which turns them into metrics. A database without the table is left alone."""
    if psql("select to_regclass('public.database_recovery_status') is not null") != "t":
        return
    psql("insert into database_recovery_status (id, data, updated_at) values (1, "
         f"{quote(json.dumps(status))}::jsonb, now()) on conflict (id) do update set data = excluded.data, updated_at = excluded.updated_at")


@contextmanager
def exclusive(wait: bool = True) -> Iterator[bool]:
    """One backup, trial or restore at a time: they share the work directory and the disk."""
    WORK.mkdir(parents=True, exist_ok=True)
    with open(WORK / "lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def waiting_log_bytes() -> int:
    """Log files that wait to be stored."""
    return int(psql("select coalesce(count(*), 0) * pg_size_bytes(current_setting('wal_segment_size')) from pg_ls_dir('pg_wal/archive_status') f where f like '%.ready'", "postgres"))


def tick(status: dict[str, Any], clock: float) -> dict[str, Any]:
    # A commit every round: an idle database still produces a log file each archive_timeout, so silence means a fault.
    psql("select txid_current()", "postgres")
    # What was never stored or copied is as old as the watching.
    status.setdefault("watching_since", int(clock))
    status["waiting_log_bytes"] = waiting_log_bytes()
    stored, failed, last_failed = rows(
        "select coalesce(last_archived_wal, ''), failed_count, coalesce(extract(epoch from last_failed_time)::bigint, 0) from pg_stat_archiver", "postgres")[0]
    status["log_failures"], status["last_log_failure_at"] = int(failed), int(last_failed)
    try:
        ensure_repository()
        held = repository()
    except (Failure, subprocess.TimeoutExpired) as exc:
        status["error"] = str(exc)[:500]
        return status
    status.pop("error", None)
    # PostgreSQL also counts a file that pgBackRest dropped at the queue limit, so only the repository is believed.
    expected = status.get("expected_log")
    if held["newest_log"] and (expected is None or held["newest_log"] >= expected):
        status["log_stored_at"] = int(clock)
    status["expected_log"] = stored or None
    finished = [b["finished"] for b in held["backups"]]
    status["copies"] = len(finished)
    status["newest_copy_at"] = max(finished, default=0)
    status["oldest_copy_at"] = min(finished, default=0)
    gap = bool(status.get("log_gap"))
    if status.get("log_stored_at") and clock - status["log_stored_at"] > LOG_STALE_SECONDS:
        status["log_gap"] = True
    elif gap and status.get("log_stored_at") == int(clock):
        status["log_gap"] = False
    # After an outage some log may be missing, so a new copy is taken at once: minutes after it can be restored again.
    due = not finished or clock - max(finished) >= COPY_EVERY or (gap and not status["log_gap"])
    if due and not status.get("log_gap"):
        try:
            with exclusive(wait=False) as free:
                if free:
                    status["newest_copy_at"] = backup()["finished"]
                    status["copies"] += 1
        except (Failure, subprocess.TimeoutExpired) as exc:
            status["error"] = str(exc)[:500]
    if status.get("copies") and TRIAL_HOURS and clock - status.get("trial_at", 0) >= TRIAL_HOURS * 3600:
        with exclusive(wait=False) as free:
            if free:
                status.update(trial())
    return status


def run() -> int:
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
    while not stopping:
        started = time.monotonic()
        try:
            status = read_status()
            status["checked_at"] = int(time.time())
            status["primary"] = is_primary()
            if status["primary"]:
                status = tick(status, time.time())
                publish(status)
            write_status(status)
        except Exception as exc:  # a fault never ends the service; it is recorded and tried again
            say(f"recovery service: {exc}")
        while not stopping and time.monotonic() - started < TICK:
            time.sleep(1)
    return 0


def healthy() -> int:
    """The container's health check: the service went round recently. A long copy or trial holds the lock instead."""
    if time.time() - read_status().get("checked_at", 0) < TICK * 5:
        return 0
    with exclusive(wait=False) as free:
        return 1 if free else 0


# -- the throwaway copy -----------------------------------------------------------------------------------

def parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise Failure(f"{value!r} is not a time such as 2026-12-24T14:04:00+00:00") from exc
    if parsed.tzinfo is None:
        raise Failure("the time needs a zone, such as 2026-12-24T14:04:00+00:00 or 2026-12-24T14:04:00Z")
    if parsed > now():
        raise Failure("the chosen time is in the future")
    return parsed


def target_options(at: str | None, point: str | None) -> list[str]:
    if at:
        moment = parse_time(at).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f+00")
        return ["--type=time", f"--target={moment}", "--target-action=promote"]
    if point:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", point):
            raise Failure("a restore point name holds letters, digits, dot, dash and underscore")
        return ["--type=name", f"--target={point}", "--target-action=promote"]
    return []


def free_space_check(factor: float) -> None:
    size = int(psql(f"select pg_database_size({quote(DATABASE)})")) if is_reachable() else 0
    free = shutil.disk_usage(WORK).free
    needed = int(size * factor) + 512 * 1024 * 1024
    if free < needed:
        raise Failure(f"not enough free disk for a restore: {needed // 2**20} MiB needed, {free // 2**20} MiB free")


def is_reachable() -> bool:
    return command(["psql", "-X", "-q", "-d", DATABASE, "-c", "select 1"], check=False, timeout=30).returncode == 0


@contextmanager
def scratch(at: str | None, point: str | None) -> Iterator[list[str]]:
    """Restore the chosen moment into a PostgreSQL of its own that listens on a socket only, and remove it afterwards.

    Nothing of it reaches the repository: it never archives. Yields the psql options that reach it.
    """
    directory = WORK / "scratch"
    shutil.rmtree(directory, ignore_errors=True)
    data, sockets = directory / "data", directory / "socket"
    data.mkdir(parents=True, mode=0o700)
    sockets.mkdir(mode=0o700)
    hba = directory / "hba.conf"
    hba.write_text("local all all trust\n")
    server = ["-h", str(sockets), "-p", "5432"]
    log = directory / "server.log"
    process = None
    try:
        # The limit proxy stays up until recovery ends: PostgreSQL fetches log files through it.
        with throttled() as route:
            pgbackrest(f"--pg1-path={data}", "--archive-mode=off", *target_options(at, point), *route, "restore")
            settings = ("listen_addresses=", f"unix_socket_directories={sockets}", "port=5432", f"hba_file={hba}", "shared_buffers=64MB",
                        "hot_standby=off", "archive_mode=off", "synchronous_standby_names=", "logging_collector=off")
            # A child of this process, not of pg_ctl, so that it ending is seen at once.
            with log.open("w") as output:
                process = subprocess.Popen(["postgres", "-D", str(data), *[part for value in settings for part in ("-c", value)]],
                                           stdout=output, stderr=subprocess.STDOUT)
            deadline = time.monotonic() + 3600
            while command(["pg_isready", "-q", *server], check=False).returncode != 0 or psql("select pg_is_in_recovery()", "postgres", server=server) != "f":
                if process.poll() is not None or time.monotonic() > deadline:
                    lines = log.read_text(errors="replace").splitlines()
                    reason = next((line for line in reversed(lines) if "FATAL" in line or "PANIC" in line), " | ".join(lines[-3:]))
                    raise Failure(f"the restored copy did not reach the chosen moment: {reason[:600]}")
                time.sleep(1)
            yield server
    finally:
        if process is not None:
            process.send_signal(signal.SIGQUIT)
            try:
                process.wait(120)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(directory, ignore_errors=True)


def check(database: str, **options: Any) -> dict[str, int]:
    """A restored copy must be a platform database that can be read from end to end."""
    counts = {}
    for table in ("users", "domains", "dns_records", "edges", "migrations"):
        counts[table] = int(psql(f"select count(*) from {table}", database, **options))
    if counts["users"] == 0 or counts["migrations"] == 0:
        raise Failure("the restored copy holds no user or no migration record; it is not a usable platform database")
    return counts


def trial() -> dict[str, Any]:
    """Restore the newest state into a disposable database, read all of it, and remove it."""
    started = time.monotonic()
    try:
        free_space_check(1.5)
        with scratch(None, None) as server:
            check(DATABASE, server=server)
            # Every row of every table is read; a damaged page or file stops it.
            command(["pg_dump", *server, "-d", DATABASE, "-f", "/dev/null"])
        outcome = {"trial_ok": True, "trial_error": None}
    except (Failure, subprocess.TimeoutExpired) as exc:
        say(f"trial restore failed: {exc}")
        outcome = {"trial_ok": False, "trial_error": str(exc)[:500]}
    return {**outcome, "trial_at": int(time.time()), "trial_seconds": round(time.monotonic() - started, 1)}


def copy_database(server: list[str], target: str) -> None:
    """Copy the throwaway copy into a new database on the live server, with the live database's own grants and settings."""
    encoding, collate, ctype = rows(f"select pg_encoding_to_char(encoding), datcollate, datctype from pg_database where datname = {quote(DATABASE)}", "postgres")[0]
    psql(f"create database {ident(target)} template template0 encoding {quote(encoding)} lc_collate {quote(collate)} lc_ctype {quote(ctype)}", "postgres")
    grants = rows("select case when a.grantee = 0 then 'public' else pg_get_userbyid(a.grantee) end, a.privilege_type "
                  f"from pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a where d.datname = {quote(DATABASE)}", "postgres")
    statements = [f"revoke all on database {ident(target)} from public"]
    statements += [f"grant {privilege} on database {ident(target)} to {'public' if role == 'public' else ident(role)}" for role, privilege in grants]
    for role, setting in rows("select coalesce(pg_get_userbyid(nullif(setrole, 0)), ''), unnest(setconfig) from pg_db_role_setting "
                              f"where setdatabase = (select oid from pg_database where datname = {quote(DATABASE)})", "postgres"):
        name, _, value = setting.partition("=")
        where = f"alter role {ident(role)} in database {ident(target)}" if role else f"alter database {ident(target)}"
        statements.append(f"{where} set {ident(name)} = {quote(value)}")
    psql(";\n".join(statements), "postgres")
    dump = subprocess.Popen(["pg_dump", *server, "-d", DATABASE, "-Fc"], stdout=subprocess.PIPE)
    restore = subprocess.run(["pg_restore", "--exit-on-error", "-d", target], stdin=dump.stdout, capture_output=True, text=True)
    dump.stdout.close()
    if dump.wait() != 0 or restore.returncode != 0:
        raise Failure(f"copying the restored data failed: {restore.stderr.strip()[-400:]}")


# -- restore ----------------------------------------------------------------------------------------------

def differences(restored: str, live: str, since: str | None) -> dict[str, Any]:
    """What the live database holds that the restored one does not: what a switch loses."""
    def names(database: str) -> dict[str, tuple[str, str]]:
        return {r[0]: (r[1], r[2]) for r in rows("select id, name, revision from domains where deleted_at is null", database)}

    old, current = names(restored), names(live)
    changed = sorted(current[k][0] for k in current.keys() & old.keys() if current[k][1] != old[k][1])
    created = sorted(current[k][0] for k in current.keys() - old.keys())
    returning = sorted(old[k][0] for k in old.keys() - current.keys())
    lost: dict[str, Any] = {
        "domains_created_since": {"count": len(created), "names": created[:50]},
        "domains_changed_since": {"count": len(changed), "names": changed[:50]},
        "domains_coming_back": {"count": len(returning), "names": returning[:50]},
    }
    for table, label in (("dns_records", "records_changed"), ("users", "users_changed"), ("edges", "edges_added"),
                         ("personal_access_tokens", "tokens_changed"), ("security_rules", "rules_changed")):
        a = {r[0]: r[1] for r in rows(f"select id, coalesce(extract(epoch from {'created_at' if table == 'edges' else 'updated_at'}), 0) from {table}", live)}
        b = {r[0]: r[1] for r in rows(f"select id, coalesce(extract(epoch from {'created_at' if table == 'edges' else 'updated_at'}), 0) from {table}", restored)}
        lost[label] = sum(1 for key, value in a.items() if b.get(key) != value)
    for table, column, label in (("users", "email", "users_returning_disabled"), ("edges", "name", "edges_returning_revoked")):
        then = dict(rows(f"select id::text, {column} from {table}", restored))
        gone = sorted(then[k] for k in then.keys() - {r[0] for r in rows(f"select id::text from {table}", live)})
        lost[label] = {"count": len(gone), "names": gone[:50]}
    last = rows("select coalesce(max(created_at)::text, '') from audit_logs", restored)[0]
    lost["last_recorded_change_in_copy"] = last[0] if last else ""
    if columns("audit_logs", live):
        lost["changes_since_in_audit_log"] = int(psql(
            f"select count(*) from audit_logs where id > {int(psql('select coalesce(max(id), 0) from audit_logs', restored))}", live))
    return lost


def prepare(at: str | None, point: str | None) -> dict[str, Any]:
    """Build the new database beside the live one and say what switching to it would lose. Changes nothing live."""
    require_no_switch()
    if at:
        parse_time(at)
    live = is_reachable() and database_exists(DATABASE)
    # A replacement server holds an empty platform: there is nothing to compare with and nothing to carry.
    lost_live = not live or psql("select to_regclass('public.users') is null") == "t" or psql("select count(*) from users") == "0"
    if not is_reachable() and command(["psql", "-X", "-q", "-d", "postgres", "-c", "select 1"], check=False).returncode != 0:
        raise Failure("the database server does not answer")
    if database_exists(DATABASE):
        free_space_check(2.5)
    if not lost_live:
        # Make everything up to now restorable: a commit after the chosen moment, then close and store the log file.
        psql("select txid_current()", "postgres")
        newest = psql("select pg_walfile_name(pg_current_wal_lsn())", "postgres")
        psql("select pg_switch_wal()", "postgres")
        wait_stored(newest)
    name = RESTORE_PREFIX + stamp()
    with scratch(at, point) as server:
        check(DATABASE, server=server)
        try:
            copy_database(server, name)
            counts = check(name)
        except Failure:
            drop(name, cleanup=True)
            raise
    return {"database": name, "chosen": at or point or "the newest stored moment", "rows": counts,
            "lost": None if lost_live else differences(name, DATABASE, at)}


def wait_stored(wal: str, seconds: int = 120) -> None:
    deadline = time.monotonic() + seconds
    while True:
        newest = repository()["newest_log"]
        if newest and newest >= wal:
            return
        if time.monotonic() > deadline:
            raise Failure("the repository did not receive the newest log file; is it reachable?")
        time.sleep(2)


def drop(name: str, *, cleanup: bool = False) -> None:
    if not cleanup:
        require_no_switch()
    if not STAMPED.match(name):
        raise Failure(f"{name} is not a database a restore created; it is not removed")
    psql(f"drop database if exists {ident(name)} with (force)", "postgres")


# -- moving past what was delivered -----------------------------------------------------------------------

# A deployment marked as a removal is left out of drift repair and alerts for good; a domain that stays is not one.
REVIVE_DEPLOYMENTS = ("update dns_deployments d set tombstone = false, deprovisioned_at = null, status = 'pending' "
                      "from domains o where o.id = d.domain_id and d.tombstone and o.lifecycle_state <> 'deprovisioning'")


def access_script(target: str, source: str) -> list[str]:
    """Statements that give access to the restored database exactly as the replaced one gives it, and to nobody more.

    A user or an edge that was deleted since the restored moment comes back, because it is part of the restored data, but
    disabled or revoked. Sessions and password reset links of the restored moment are dropped.
    """
    out: list[str] = []

    def load(name: str, like: str, names: list[str], select: str) -> None:
        listed = ", ".join(map(ident, names))
        out.append(f"create temp table {name} on commit drop as select {listed} from {like} limit 0;")
        out.append(f"copy {name} ({listed}) from stdin;")
        out.append(copy_out(select, source) + "\\.")

    load("live_users", "users", ["id", "email"], "select id, email from users")
    load("live_edges", "edges", ["id"], "select id from edges")
    load("live_domains", "domains", ["id"], "select id from domains")
    gone_user = "id not in (select id from live_users)"
    # Addresses are unique: a returned account gives its address up to the live account that has it now, and the live
    # ones are parked first so that two which exchanged addresses can both take theirs.
    out.append(f"update users set email = 'returned-' || id || '@restored.invalid' where {gone_user} "
               "and lower(email) in (select lower(email) from live_users);")
    out.append("update users set email = 'carry-' || id || '@restored.invalid' where id in (select id from live_users);")
    for table, carried in CARRIED_COLUMNS.items():
        shared = [name for name in shared_columns(table, target, source) if name in carried]
        if not shared:
            continue
        load(f"carried_{table}", table, ["id", *shared], f"select {', '.join(map(ident, ['id', *shared]))} from {table}")
        out.append(f"update {table} t set {', '.join(f'{ident(n)} = c.{ident(n)}' for n in shared)} from carried_{table} c where t.id = c.id;")
    out.append(f"update users set disabled_at = coalesce(disabled_at, now()), remember_token = null where {gone_user};")

    present = columns("edges", target)
    revoked = [f"{name} = null" for name in REVOKED_EDGE_COLUMNS if name in present]
    revoked += ["identity_revoked_at = coalesce(identity_revoked_at, now())", "enabled = false"]
    out.append(f"update edges set {', '.join(revoked)} where id not in (select id from live_edges);")

    # A token that is gone was revoked or has expired; a restore does not bring it back.
    load("live_tokens", "personal_access_tokens", ["id"], "select id from personal_access_tokens")
    out.append("delete from personal_access_tokens where id not in (select id from live_tokens) "
               "or tokenable_id not in (select id from live_users);")
    out.append("delete from personal_access_token_domains where personal_access_token_id not in (select id from personal_access_tokens);")

    # For a domain that is still there, who is assigned to it and which tokens are limited to it are today's. A domain
    # that comes back has no live rows, so it keeps the restored ones.
    for table, holder, parent in (("domain_user", "user_id", "users"),
                                  ("personal_access_token_domains", "personal_access_token_id", "personal_access_tokens")):
        shared = shared_columns(table, target, source)
        load(f"live_{table}", table, shared, f"select {', '.join(map(ident, shared))} from {table}")
        out.append(f"delete from {table} where domain_id in (select id from live_domains);")
        listed = ", ".join(map(ident, shared))
        out.append(f"insert into {table} ({listed}) select {listed} from live_{table} "
                   f"where {holder} in (select id from {parent}) and domain_id in (select id from domains);")

    for table in ("sessions", "password_reset_tokens"):
        if columns(table, target):
            out.append(f"delete from {table};")
    return out


def advance_script(target: str, source: str | None) -> str:
    """One transaction on the new database that moves every delivered number past the replaced database's.

    `source` is the replaced database, or None when nothing is left of it.
    """
    out = ["\\set ON_ERROR_STOP on", "begin;", "set local session_replication_role = replica;"]

    def load(name: str, columns_sql: str, select: str) -> None:
        out.append(f"create temp table {name} ({columns_sql}) on commit drop;")
        out.append(f"copy {name} from stdin;")
        out.append(copy_out(select, source) + "\\.")

    # Numbers: identifiers and sequences first, so no identifier the platform has handed out is used again.
    step = SEQUENCE_STEP if source else BLIND_SEQUENCE_STEP
    live_sequences = dict(rows("select sequencename, coalesce(last_value, 0) from pg_sequences where schemaname = 'public'", source)) if source else {}
    for name, current, maximum in rows("select sequencename, coalesce(last_value, 0), max_value from pg_sequences where schemaname = 'public'", target):
        value = min(max(int(current), int(live_sequences.get(name, 0))) + step, int(maximum))
        out.append(f"select setval({quote('public.' + ident(name))}, {value});")

    if source:
        # Domains created after the chosen moment: they come along as domains to remove, so their zones leave DNS and
        # their configuration leaves the edges. Their records are gone.
        domain_columns = shared_columns("domains", target, source)
        known = psql("select coalesce(string_agg(id::text, ','), '0') from domains", target)
        gone = f"select {', '.join(map(ident, domain_columns))} from domains where id not in ({known})"
        out.append("create temp table gone (like domains including defaults) on commit drop;")
        out.append(f"copy gone ({', '.join(map(ident, domain_columns))}) from stdin;")
        out.append(copy_out(gone, source) + "\\.")
        removal = ["lifecycle_state = 'deprovisioning'", "deprovision_after = now()", "active_tls_certificate_id = null",
                   "nameservers_verified_by = null", "revision = revision + 1"]
        out.append(f"update gone set {', '.join(c for c in removal if c.split(' =')[0] in domain_columns)};")
        out.append(f"insert into domains ({', '.join(map(ident, domain_columns))}) select {', '.join(map(ident, domain_columns))} from gone;")

    for table, key, column, plus in DELIVERED_COUNTERS:
        if column not in columns(table, target):
            continue
        blind = f"{ident(column)} + {BLIND_STEP}"
        if source and column in columns(table, source):
            alias = f"floor_{table}_{column}"
            types = ", ".join(f"k{i} text" for i in range(len(key))) + ", v bigint"
            load(alias, types, f"select {', '.join(f'{ident(k)}::text' for k in key)}, {ident(column)} from {table}")
            match = " and ".join(f"t.{ident(k)}::text = f.k{i}" for i, k in enumerate(key))
            out.append(f"update {table} t set {ident(column)} = greatest(t.{ident(column)}, f.v + {plus}) from {alias} f where {match};")
            # A row the live database no longer had was delivered at least once: move it on by the large step.
            if plus or column == "cache_epoch":
                out.append(f"update {table} t set {ident(column)} = {blind} where not exists (select 1 from {alias} f where {match});")
        elif source is None:
            out.append(f"update {table} set {ident(column)} = {blind};")

    for table, column in SET_VERSIONS:
        if column not in columns(table, target):
            continue
        highest = int(psql(f"select coalesce(max({ident(column)}), 0) from {table}", source)) if source and column in columns(table, source) else BLIND_STEP
        out.append(f"update {table} set {ident(column)} = {ident(column)} + {highest};")

    if source:
        for table in DELIVERED_TABLES:
            shared = shared_columns(table, target, source)
            if not shared:
                continue
            names = ", ".join(map(ident, shared))
            known = psql("select coalesce(string_agg(id::text, ','), '0') from domains", target)
            existing = psql("select coalesce(string_agg(id::text, ','), '0') from domains", source)
            where = f" where domain_id in ({known},{existing})" if "domain_id" in shared else ""
            clusters = psql("select coalesce(string_agg(id::text, ','), '0') from dns_clusters", target)
            where += (" and " if where else " where ") + f"dns_cluster_id in ({clusters})"
            out.append(f"delete from {table};")
            out.append(f"copy {table} ({names}) from stdin;")
            out.append(copy_out(f"select {names} from {table}{where}", source) + "\\.")
        for table in HISTORY_TABLES:
            shared = shared_columns(table, target, source)
            if not shared:
                continue
            names = ", ".join(map(ident, shared))
            out.append(f"delete from {table};")
            out.append(f"copy {table} ({names}) from stdin;")
            out.append(copy_out(f"select {names} from {table}", source) + "\\.")
        # Usage is history too, but rows of a domain that was deleted since exist only in the restored copy.
        shared = shared_columns("usage_rollups", target, source)
        if shared:
            names = ", ".join(map(ident, shared))
            existing = psql("select coalesce(string_agg(id::text, ','), '0') from domains", source)
            out.append(f"delete from usage_rollups where domain_id in ({existing});")
            out.append(f"copy usage_rollups ({names}) from stdin;")
            out.append(copy_out(f"select {names} from usage_rollups", source) + "\\.")
        out += access_script(target, source)
        # A record carried over may name a user or an edge that the restored moment does not have yet.
        for table, column, parent in (("audit_logs", "actor_id", "users"), ("platform_freezes", "frozen_by", "users"),
                                      ("platform_freezes", "lifted_by", "users"), ("domains", "nameservers_verified_by", "users")):
            if column in columns(table, target):
                out.append(f"update {table} set {column} = null where {column} is not null and {column} not in (select id from {parent});")

    # Every domain's configuration is made again from here, at a new revision.
    if "active_sequence" in columns("edges", target):
        out.append("select setval('public.edge_artifacts_sequence_seq', nextval('public.edge_artifacts_sequence_seq'));")
        # What an edge reports must not be ahead of what was issued, or its heartbeat is refused.
        out.append("update edges set active_sequence = currval('public.edge_artifacts_sequence_seq');")
    if "tombstone" in columns("dns_deployments", target):
        out.append(REVIVE_DEPLOYMENTS + ";")
    if "desired_revision" in columns("dns_deployments", target):
        out.append("update dns_deployments d set desired_revision = o.revision, "
                   "status = case when d.tombstone then d.status else 'pending' end from domains o where o.id = d.domain_id;")
    if columns("database_recovery_status", target):
        out.append("delete from database_recovery_status;")
    out.append("commit;")
    return "\n".join(out) + "\n"


def journal() -> dict[str, Any] | None:
    """The switch that was started and not finished, or None."""
    comment = psql("select shobj_description(oid, 'pg_database') from pg_database where datname = 'postgres'", "postgres")
    return json.loads(comment.removeprefix(JOURNAL)) if comment.startswith(JOURNAL) else None


def record(entry: dict[str, Any] | None, step: str = "") -> None:
    """Commit the step that comes next, or with None that nothing is in progress."""
    value = "null" if entry is None else quote(JOURNAL + json.dumps({**entry, "step": step}))
    if entry is not None:
        entry["step"] = step
    psql(f"comment on database postgres is {value}", "postgres")


@contextmanager
def switch_lock() -> Iterator[bool]:
    """Held for as long as a switch, finish or undo runs, including while it waits for a backup to end."""
    WORK.mkdir(parents=True, exist_ok=True)
    with open(WORK / "switch.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def switch_running() -> bool:
    with switch_lock() as free:
        return not free


def require_no_switch() -> None:
    if journal():
        raise Failure("a switch was cut off before it ended; `finish` it or `undo` it first")


def completed(entry: dict[str, Any]) -> bool:
    """The new database has the live name; only the tidying up may be left."""
    return entry["step"] == "publish" and not database_exists(entry["working"]) and database_exists(DATABASE)


def exchange(entry: dict[str, Any]) -> None:
    """Take every step of a switch that is not taken yet. From any point it was cut off at, it ends in the same state."""
    source, kept, working = entry["source"], entry["kept"], entry["working"]
    if kept and not database_exists(kept):
        psql(f"alter database {ident(DATABASE)} allow_connections false;\n"
             f"select pg_terminate_backend(pid) from pg_stat_activity where datname = {quote(DATABASE)} and pid <> pg_backend_pid();", "postgres")
        record(entry, "keep")
        rename(DATABASE, kept)
    if kept:
        psql(f"alter database {ident(kept)} allow_connections true", "postgres")
    floors = None
    if kept and not entry["blind"] and psql("select to_regclass('public.users') is not null", kept) == "t" and psql("select count(*) from users", kept) != "0":
        floors = kept
    entry["compared"] = floors is not None
    record(entry, "build")
    psql(f"drop database if exists {ident(working)} with (force)", "postgres")
    # The source stays as it was restored: the work happens on a copy of it, so a failure can be tried again.
    psql(f"create database {ident(working)} template {ident(source)}", "postgres")
    copy_database_settings(source, working)
    command(["psql", "-X", "-q", "-d", working, "-f", "-"], input_text=advance_script(working, floors))
    check(working)
    record(entry, "publish")
    rename(working, DATABASE)


def settle(entry: dict[str, Any]) -> dict[str, Any]:
    """What follows the last rename."""
    psql(f"drop database if exists {ident(entry['source'])} with (force)", "postgres")
    if not entry["compared"]:
        # A replacement server is a new PostgreSQL system: the repository accepts its log only after this.
        pgbackrest("stanza-upgrade", check=False, timeout=300)
    record(None)
    return {"live": DATABASE, "kept": entry["kept"], "compared_with_live": entry["compared"]}


def put_live_name_back(entry: dict[str, Any]) -> None:
    """Undo a switch that has not published: the replaced database gets its name back, unchanged."""
    psql(f"drop database if exists {ident(entry['working'])} with (force)", "postgres")
    if entry["kept"] and database_exists(entry["kept"]):
        rename(entry["kept"], DATABASE)
    if database_exists(DATABASE):
        psql(f"alter database {ident(DATABASE)} allow_connections true", "postgres")
    record(None)


def switch(source: str, *, blind: bool = False) -> dict[str, Any]:
    """Give `source` the live name after moving its numbers past the live database, which is kept under another name.

    From the first rename until the last nobody can connect to the live name, so no write is lost in between. Any failure
    gives the live database its name back, unchanged. A switch that is cut off (the process or the server stops) stays
    recorded, and `finish` or `undo` ends it.
    """
    require_no_switch()
    if not STAMPED.match(source) or not database_exists(source):
        raise Failure(f"{source} is not a restored or kept database on this server")
    check(source)
    entry = {"source": source, "kept": KEPT_PREFIX + stamp() if database_exists(DATABASE) else None,
             "working": RESTORE_PREFIX + stamp() + "_w", "blind": blind, "compared": False}
    record(entry, "keep")
    try:
        exchange(entry)
    except Exception:
        if not completed(entry):
            put_live_name_back(entry)
        raise
    return settle(entry)


def finish() -> dict[str, Any]:
    entry = journal()
    if not entry:
        raise Failure("no switch was cut off; there is nothing to finish")
    if not completed(entry):
        exchange(entry)
    return settle(entry)


def undo() -> dict[str, Any]:
    entry = journal()
    if not entry:
        raise Failure("no switch was cut off; there is nothing to undo")
    if completed(entry):
        raise Failure("the switch had already taken the live name; `finish` it, and then "
                      + (f"`switch --database {entry['kept']}` returns to the replaced database" if entry["kept"] else "it cannot be undone"))
    put_live_name_back(entry)
    return {"live": DATABASE if database_exists(DATABASE) else None, "undone": True, "source": entry["source"]}


def restored_databases() -> list[str]:
    return [r[0] for r in rows("select datname from pg_database where datname ~ '^cdnf_(restore|before)_' order by datname", "postgres")]


def switch_state() -> dict[str, Any]:
    """What Fleet asks before it stops or starts a writer. It waits for nothing."""
    running = switch_running()
    entry = journal()
    if entry:
        entry["completed"] = completed(entry)
    return {"running": running, "interrupted": entry, "live": database_exists(DATABASE), "databases": restored_databases()}


def rename(old: str, new: str, seconds: int = 30) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            psql(f"select pg_terminate_backend(pid) from pg_stat_activity where datname = {quote(old)} and pid <> pg_backend_pid();\n"
                 f"alter database {ident(old)} rename to {ident(new)}", "postgres")
            return
        except Failure:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def copy_database_settings(source: str, target: str) -> None:
    """CREATE DATABASE ... TEMPLATE copies the data but not the database's grants and settings."""
    grants = rows("select case when a.grantee = 0 then 'public' else pg_get_userbyid(a.grantee) end, a.privilege_type "
                  f"from pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a where d.datname = {quote(source)}", "postgres")
    statements = [f"revoke all on database {ident(target)} from public"]
    statements += [f"grant {privilege} on database {ident(target)} to {'public' if role == 'public' else ident(role)}" for role, privilege in grants]
    for role, setting in rows("select coalesce(pg_get_userbyid(nullif(setrole, 0)), ''), unnest(setconfig) from pg_db_role_setting "
                              f"where setdatabase = (select oid from pg_database where datname = {quote(source)})", "postgres"):
        name, _, value = setting.partition("=")
        where = f"alter role {ident(role)} in database {ident(target)}" if role else f"alter database {ident(target)}"
        statements.append(f"{where} set {ident(name)} = {quote(value)}")
    psql(";\n".join(statements), "postgres")


# -- one domain -------------------------------------------------------------------------------------------

def domain_tables(database: str) -> list[tuple[str, str]]:
    """(table, column) of every table whose rows belong to a domain and are not made again by a reconcile."""
    found = rows("select c.conrelid::regclass::text, a.attname from pg_constraint c "
                 "join pg_attribute a on a.attrelid = c.conrelid and a.attnum = c.conkey[1] "
                 "where c.contype = 'f' and c.confrelid = 'public.domains'::regclass and c.confdeltype = 'c'", database)
    return sorted((table, column) for table, column in found if table not in DERIVED_DOMAIN_TABLES)


def put_back(name: str, source: str, apply: bool) -> dict[str, Any]:
    """Put one deleted or damaged domain back from a restored copy. Nothing else of the platform changes."""
    require_no_switch()
    if not STAMPED.match(source) or not database_exists(source):
        raise Failure(f"{source} is not a restored database on this server")
    held = rows(f"select id, lifecycle_state from domains where name = {quote(name)} and deleted_at is null "
                "order by (lifecycle_state = 'deprovisioning'), (lifecycle_state = 'active') desc, id desc", source)
    if not held:
        raise Failure(f"the restored copy has no domain {name}; choose an earlier moment")
    domain = int(held[0][0])
    # It would be created only to be removed again, by the next run of the retirement jobs.
    if held[0][1] == "deprovisioning":
        raise Failure(f"{name} was already being deleted at that moment; choose an earlier one")
    present = psql(f"select 1 from domains where id = {domain}") == "1"
    other = rows(f"select id from domains where name = {quote(name)} and deleted_at is null and id <> {domain} and lifecycle_state <> 'deprovisioning'")
    if other:
        raise Failure(f"{name} exists again as another domain; delete that one first, so this one can take the name back")

    script = ["\\set ON_ERROR_STOP on", "begin;"]
    plan: dict[str, int] = {}
    skipped: dict[str, int] = {}
    column_list = shared_columns("domains", source, DATABASE)
    names = ", ".join(map(ident, column_list))
    script.append("create temp table incoming (like domains including defaults) on commit drop;")
    script.append(f"copy incoming ({names}) from stdin;")
    script.append(copy_out(f"select {names} from domains where id = {domain}", source) + "\\.")
    certificate = "active_tls_certificate_id" in column_list
    if certificate:
        script.append("create temp table incoming_certificate on commit drop as select id, active_tls_certificate_id as certificate from incoming;")
        script.append("update incoming set active_tls_certificate_id = null;")
    script.append("update incoming set nameservers_verified_by = null where nameservers_verified_by not in (select id from users);")
    step = 1 if present else BLIND_STEP
    if present:
        script.append(f"update incoming i set revision = greatest(i.revision, d.revision) + 1, cache_epoch = greatest(i.cache_epoch, d.cache_epoch) + 1 "
                      "from domains d where d.id = i.id;")
    else:
        # A full purge for this domain: content purged since the moment restored must not come back.
        script.append(f"update incoming set revision = revision + {step}, cache_epoch = cache_epoch + {step};")

    # Who may work with a domain that is still there is what it says now, not what the copy says.
    tables = [(t, c) for t, c in domain_tables(DATABASE) if not (present and t in ACCESS_TABLES)]
    for table, column in tables:
        shared = shared_columns(table, source, DATABASE)
        if not shared:
            continue
        where = f"{ident(column)} = {domain}"
        extra = ""
        # A row that points at a user or token which is gone now is left out, and said so.
        for reference, parent in (("user_id", "users"), ("personal_access_token_id", "personal_access_tokens"), ("owner_id", "users")):
            if reference in shared:
                alive = psql(f"select coalesce(string_agg(id::text, ','), '0') from {parent}")
                extra += f" and {reference} in ({alive})"
        total = int(psql(f"select count(*) from {table} where {where}", source))
        kept = int(psql(f"select count(*) from {table} where {where}{extra}", source))
        plan[table] = kept
        if total != kept:
            skipped[table] = total - kept
        columns_sql = ", ".join(map(ident, shared))
        script.append(f"delete from {table} where {where};")
        script.append(f"create temp table put_{table} (like {table} including defaults) on commit drop;")
        script.append(f"copy put_{table} ({columns_sql}) from stdin;")
        script.append(copy_out(f"select {columns_sql} from {table} where {where}{extra}", source) + "\\.")

    if present:
        assignments = ", ".join(f"{ident(c)} = i.{ident(c)}" for c in column_list if c != "id")
        script.append(f"update domains d set {assignments} from incoming i where d.id = i.id;")
    else:
        script.append(f"insert into domains ({names}) select {names} from incoming;")
    # Certificates before the rows that name them; the domain row already exists for all of them.
    for table, _ in sorted(tables, key=lambda item: item[0] != "tls_certificates"):
        shared = shared_columns(table, source, DATABASE)
        if shared:
            columns_sql = ", ".join(map(ident, shared))
            script.append(f"insert into {table} ({columns_sql}) select {columns_sql} from put_{table};")
    if certificate:
        script.append("update domains d set active_tls_certificate_id = c.certificate from incoming_certificate c "
                      "where d.id = c.id and exists (select 1 from tls_certificates t where t.id = c.certificate);")
    script.append(f"delete from domain_name_tombstones where name = {quote(name)};")
    script.append(f"{REVIVE_DEPLOYMENTS} and o.id = {domain};")
    script.append("commit;")
    result = {"domain": name, "id": domain, "state_now": "present, its settings are replaced" if present else "deleted, it is created again",
              "rows": plan, "left_out": skipped, "applied": False}
    if apply:
        command(["psql", "-X", "-q", "-d", DATABASE, "-f", "-"], input_text="\n".join(script) + "\n")
        result["applied"] = True
    return result


# -- the command line -------------------------------------------------------------------------------------

def restore_point(name: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", name):
        raise Failure("a restore point name holds letters, digits, dot, dash and underscore")
    ensure_repository()
    wal = psql(f"select pg_walfile_name(pg_create_restore_point({quote(name)}))", "postgres")
    psql("select pg_switch_wal()", "postgres")
    wait_stored(wal)
    return {"restore_point": name, "stored": True}


def status() -> dict[str, Any]:
    result = dict(read_status())
    try:
        held = repository()
        result.update({"repository": held["status"], "backups": held["backups"][-30:]})
    except (Failure, subprocess.TimeoutExpired) as exc:
        result["repository"] = f"not reachable: {exc}"
    # The live database may be missing after a cut-off switch; the server's own database still answers.
    if command(["psql", "-X", "-q", "-d", "postgres", "-c", "select 1"], check=False, timeout=30).returncode == 0:
        result["waiting_log_bytes"] = waiting_log_bytes()
        result["databases"] = restored_databases()
        result["switch"] = journal()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Return the control database to any minute.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "healthy", "status", "trial", "switch-state", "finish", "undo"):
        sub.add_parser(name)
    copy = sub.add_parser("backup")
    copy.add_argument("--type", choices=["full", "incr"])
    sub.add_parser("restore-point").add_argument("name")
    restore = sub.add_parser("prepare")
    group = restore.add_mutually_exclusive_group()
    group.add_argument("--time")
    group.add_argument("--point")
    swap = sub.add_parser("switch")
    swap.add_argument("--database", required=True)
    swap.add_argument("--without-live", action="store_true", help="the live database is damaged: take no numbers or records from it")
    sub.add_parser("remove").add_argument("--database", required=True)
    one = sub.add_parser("domain")
    one.add_argument("--name", required=True)
    one.add_argument("--database", required=True)
    one.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "run":
        return run()
    if args.command == "healthy":
        return healthy()
    try:
        if args.command == "status":
            result: Any = status()
        elif args.command == "switch-state":
            result = switch_state()
        elif args.command == "restore-point":
            # Writing a restore point shares nothing with a backup or a trial, and an upgrade waits for it.
            result = restore_point(args.name)
        elif args.command in ("switch", "finish", "undo"):
            with switch_lock() as free:
                if not free:
                    raise Failure("a switch is already running")
                with exclusive():
                    result = (switch(args.database, blind=args.without_live) if args.command == "switch"
                              else finish() if args.command == "finish" else undo())
        else:
            with exclusive():
                if args.command == "backup":
                    result = backup(args.type)
                elif args.command == "trial":
                    result = trial()
                    write_status({**read_status(), **result})
                elif args.command == "prepare":
                    result = prepare(args.time, args.point)
                elif args.command == "remove":
                    drop(args.database)
                    result = {"removed": args.database}
                else:
                    result = put_back(args.name, args.database, args.apply)
    except (Failure, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    print(json.dumps(result))
    return 0 if args.command != "trial" or result.get("trial_ok") else 1


if __name__ == "__main__":
    sys.exit(main())
