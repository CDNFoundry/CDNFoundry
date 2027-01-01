"""Optional return of the control database to any minute, with pgBackRest. Off by default.

With it on, the control database stores its write-ahead log in a backup repository as it goes, and a `database-backup`
service beside it adds hourly incremental and periodic full backups, tries restores, and serves the restores Fleet asks
for. The repository is encrypted with a key that only the vault holds. A repository that does not answer never stops the
database: log that waits beyond the limit is dropped, and the gap is closed by the next backup.
"""
from __future__ import annotations

import re
from typing import Any

from . import database_cluster
from .common import ValidationError, validate_hostname

PROFILE = "database-recovery"
CIPHER_SECRET = "database-recovery-cipher-pass"
ACCESS_SECRET = "database-recovery-access-key"
KEY_SECRET = "database-recovery-secret-key"
SECRET_NAMES = (CIPHER_SECRET, ACCESS_SECRET, KEY_SECRET)
STANZA = "control"
SOCKET_VOLUME = "control-db-socket"
REPOSITORY_PATH = "/var/lib/pgbackrest-repo"
ARCHIVE_COMMAND = f"pgbackrest --stanza={STANZA} archive-push %p"
# A log file is closed at least this often, so the newest restorable minute is never far behind.
ARCHIVE_TIMEOUT = 60
DEFAULTS = {"keep_days": 14, "full_days": 7, "queue_max_mib": 4096, "bandwidth_mib": 0, "trial_hours": 24}
LIMITS = {"keep_days": (2, 3650), "full_days": (1, 90), "queue_max_mib": (256, 1048576), "bandwidth_mib": (0, 100000),
          "trial_hours": (1, 720)}
BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
SAFE_PATH = re.compile(r"^/[A-Za-z0-9_./-]{0,200}$")


def section(state: dict[str, Any]) -> dict[str, Any]:
    value = (state.get("features") or {}).get("database_recovery")
    return value if isinstance(value, dict) else {}


def enabled(state: dict[str, Any]) -> bool:
    return bool(section(state).get("enabled"))


def normalize(config: dict[str, Any]) -> dict[str, Any]:
    """A validated `features.database_recovery` entry that is on."""
    repository = config.get("repository") or {}
    kind = repository.get("type")
    entry: dict[str, Any] = {"enabled": True}
    path = str(repository.get("path") or "/control")
    if not SAFE_PATH.fullmatch(path) or ".." in path:
        raise ValidationError("The repository path must be an absolute path of letters, digits and . _ / -")
    if kind == "path":
        if path == "/control":
            raise ValidationError("A directory repository needs --repository-path, a directory on the database host")
        entry["repository"] = {"type": "path", "path": path}
    elif kind == "s3":
        endpoint = str(repository.get("endpoint") or "")
        host, _, port = endpoint.removeprefix("https://").partition(":")
        if "/" in host or (port and not port.isdigit()):
            raise ValidationError("The S3 endpoint is a host name with an optional port, without a path")
        validate_hostname(host)
        bucket = str(repository.get("bucket") or "")
        if not BUCKET.fullmatch(bucket):
            raise ValidationError("The S3 bucket name holds lower-case letters, digits, dots and dashes")
        region = str(repository.get("region") or "us-east-1")
        if not re.fullmatch(r"[a-z0-9-]{1,40}", region):
            raise ValidationError("The S3 region holds lower-case letters, digits and dashes")
        style = str(repository.get("uri_style") or "host")
        if style not in {"host", "path"}:
            raise ValidationError("The S3 URI style is host or path")
        entry["repository"] = {"type": "s3", "endpoint": host + (f":{port}" if port else ""), "bucket": bucket, "region": region,
                               "uri_style": style, "path": path}
    else:
        raise ValidationError("Give the repository: an S3 endpoint and bucket, or a directory on the database host")
    for key, default in DEFAULTS.items():
        value = config.get(key)
        value = default if value is None else value
        low, high = LIMITS[key]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValidationError(f"{key} must be a whole number from {low} to {high}")
        entry[key] = value
    if entry["full_days"] > entry["keep_days"]:
        raise ValidationError("keep_days must be at least full_days")
    return entry


def refusal(state: dict[str, Any], entry: dict[str, Any]) -> str | None:
    """Why the control database of this fleet cannot be returned to any minute, or None."""
    controls = [n for n in state["nodes"].values() if n["role"] == "control" and n.get("enabled", True)]
    if not controls:
        return "There is no enabled control node"
    external = any(n.get("extra_env", {}).get("DB_URL") or n.get("extra_env", {}).get("DB_HOST", "control-db") != "control-db" for n in controls)
    if external or (state.get("features", {}).get("databases", {}).get("control") or {}).get("mode") == "remote":
        return "The control database is external. Its provider keeps its log and backups; see the backup and recovery page"
    if (database_cluster.active(state) or (state.get("ha") or {}).get("standby")) and entry["repository"]["type"] != "s3":
        return "With a standby database the repository must be S3, so that either database host reaches it"
    return None


def validate(state: dict[str, Any]) -> None:
    if not enabled(state):
        return
    entry = normalize(section(state))
    if reason := refusal(state, entry):
        raise ValidationError(reason)


def profiles(state: dict[str, Any], node: dict[str, Any]) -> set[str]:
    """The service runs beside every copy of the control database; only the primary's does anything."""
    if not enabled(state):
        return set()
    if node["role"] == "control" or (database_cluster.active(state) and database_cluster.holds_data(node)):
        return {PROFILE}
    return set()


def environment(state: dict[str, Any]) -> dict[str, str]:
    """pgBackRest is configured by environment; the three secrets come from .env.prod."""
    entry = normalize(section(state))
    repository = entry["repository"]
    values = {
        "PGBACKREST_STANZA": STANZA,
        "PGBACKREST_PG1_PATH": database_cluster.PGDATA,
        "PGBACKREST_PG1_SOCKET_PATH": "/var/run/postgresql",
        "PGBACKREST_REPO1_BUNDLE": "y",
        "PGBACKREST_REPO1_BLOCK": "y",
        "PGBACKREST_REPO1_CIPHER_TYPE": "aes-256-cbc",
        "PGBACKREST_REPO1_CIPHER_PASS": "${DATABASE_RECOVERY_CIPHER_PASS:?}",
        "PGBACKREST_REPO1_RETENTION_FULL_TYPE": "time",
        "PGBACKREST_REPO1_RETENTION_FULL": str(entry["keep_days"]),
        "PGBACKREST_ARCHIVE_PUSH_QUEUE_MAX": f"{entry['queue_max_mib']}MiB",
        "PGBACKREST_COMPRESS_TYPE": "zst",
        "PGBACKREST_LOG_LEVEL_FILE": "off",
        # A repository that does not answer fails a push quickly, so the waiting log is checked against its limit often.
        "PGBACKREST_IO_TIMEOUT": "30",
        "PGBACKREST_DB_TIMEOUT": "600",
        "PGBACKREST_PROTOCOL_TIMEOUT": "630",
    }
    if repository["type"] == "path":
        values |= {"PGBACKREST_REPO1_TYPE": "posix", "PGBACKREST_REPO1_PATH": REPOSITORY_PATH}
    else:
        host, _, port = repository["endpoint"].partition(":")
        values |= {"PGBACKREST_REPO1_TYPE": "s3", "PGBACKREST_REPO1_PATH": repository["path"],
                   "PGBACKREST_REPO1_S3_ENDPOINT": host, "PGBACKREST_REPO1_S3_BUCKET": repository["bucket"],
                   "PGBACKREST_REPO1_S3_REGION": repository["region"], "PGBACKREST_REPO1_S3_URI_STYLE": repository["uri_style"],
                   "PGBACKREST_REPO1_S3_KEY": "${DATABASE_RECOVERY_S3_KEY:?}",
                   "PGBACKREST_REPO1_S3_KEY_SECRET": "${DATABASE_RECOVERY_S3_SECRET:?}",
                   **({"PGBACKREST_REPO1_STORAGE_PORT": port} if port else {})}
    return values


def server_options() -> list[str]:
    return [part for option in ("archive_mode=on", f"archive_command={ARCHIVE_COMMAND}", f"archive_timeout={ARCHIVE_TIMEOUT}")
            for part in ("-c", option)]


def apply_compose(state: dict[str, Any], node: dict[str, Any], compose: dict[str, Any]) -> None:
    """Give the database containers of this node the repository, and fill in the service beside them."""
    services, volumes = compose["services"], compose.setdefault("volumes", {})
    if not profiles(state, node):
        services.pop("database-backup", None)
        return
    entry = normalize(section(state))
    shared = environment(state)
    repository = entry["repository"]
    socket = f"{SOCKET_VOLUME}:/var/run/postgresql"
    mounts = [socket]
    if repository["type"] == "path":
        mounts.append(f"{repository['path']}:{REPOSITORY_PATH}")
    databases = [name for name in ("control-db", "database-member") if name in services]
    # With a cluster, `control-db` on the control node is the router, not a database.
    if database_cluster.active(state):
        databases = [name for name in databases if name == "database-member"]
    for name in databases:
        service = services[name]
        service.setdefault("environment", {}).update(shared)
        service["volumes"] = [*service.get("volumes", []), *mounts]
        # The socket directory is now a volume, shared with the backup tool; one path cannot be both.
        service["tmpfs"] = [path for path in service.get("tmpfs", []) if path != "/var/run/postgresql"]
        service["networks"] = sorted({*service.get("networks", []), "egress"})
        if name == "control-db":
            # The same PostgreSQL image with pgBackRest added; the data directory is used as it is.
            service["image"] = "${CDNF_CONTROL_DB_IMAGE:?CDNF_CONTROL_DB_IMAGE must be an immutable image reference}"
            service["entrypoint"] = ["docker-entrypoint.sh"]
            service["user"] = f"{database_cluster.POSTGRES_UID}:{database_cluster.POSTGRES_UID}"
            service["command"] = ["postgres", *server_options()]
    if tool := services.get("database-backup"):
        tool.setdefault("environment", {}).update({
            **shared,
            "CDNF_RECOVERY_FULL_DAYS": str(entry["full_days"]),
            "CDNF_RECOVERY_TRIAL_HOURS": str(entry["trial_hours"]),
            "CDNF_RECOVERY_BANDWIDTH_MIB": str(entry["bandwidth_mib"]),
        })
        if repository["type"] == "path":
            tool["volumes"] = [*tool.get("volumes", []), mounts[1]]
    volumes.setdefault(SOCKET_VOLUME, {})
    compose.setdefault("networks", {}).setdefault("egress", {})
