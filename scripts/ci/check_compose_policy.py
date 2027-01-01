#!/usr/bin/env python3
"""Fail when a production Compose service lacks a health check, hardening, a memory or process limit, or a read-only root.

Reads the output of `docker compose ... config --format json` on stdin, so it checks the
configuration Compose would actually run, after anchors, merges, and variable substitution.
"""
from __future__ import annotations

import json
import sys

# Capabilities a service may add back. Anything else needs a reason in this list.
# KILL is for the ClickHouse image entrypoint, which stops its temporary init server after the first start.
ALLOWED_CAP_ADD = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL", "SETGID", "SETUID", "NET_BIND_SERVICE"}
SOCKET = "docker.sock"
# Services whose first process is root, and why. Everything else runs as its own user. A new service belongs here only with a
# reason, and docs/reference/services-and-ports.md lists the same ones; tests/e2e/manual_compose_install.py reads the real users.
_DATA = "takes ownership of its data volume, then continues as its own user"
_NGINX = "the nginx master opens what only root may read; requests are served by unprivileged workers"
ROOT = {
    "control-db": _DATA, "usage-db": _DATA, "pdns-db": _DATA, "redis": _DATA, "cache": _DATA, "clickhouse": _DATA,
    "object-store": _DATA, "object-store-node": _DATA, "upload-scanner": _DATA,
    "loki-data-init": "only changes the owner of a volume, then ends", "edge-gateway-state-init": "only changes the owner of a volume, then ends",
    "core": "prepares storage ownership; PHP runs as www-data", "octane": "prepares storage ownership; PHP runs as www-data",
    "horizon": "prepares storage ownership; PHP runs as www-data", "scheduler": "prepares storage ownership; PHP runs as www-data",
    "notifier": "prepares storage ownership; PHP runs as www-data", "log-pusher": "prepares storage ownership; PHP runs as www-data",
    "migrate": "prepares storage ownership; PHP runs as www-data",
    "edge-control": _NGINX, "application-listeners": _NGINX, **{f"cell-{number:02d}": _NGINX for number in range(1, 9)},
    "mmdb-updater": "writes the GeoIP files that other services only read",
    # Root without any of root's capabilities.
    "vector": "its buffer volume belongs to root", "log-collector": "its buffer volume belongs to root", "etcd": "its data volume belongs to root",
    "caddy": "its certificate volume belongs to root", "telemetry-gateway": "its certificate volume belongs to root",
    "docker-socket-proxy": "only root may open the Docker socket", "packet-filter": "loads the packet filter into the kernel",
    "object-store-balancer": "keeps nothing and has no capability", "grafana-bootstrap": "reads its password file, which belongs to root",
    "grafana-plugins-init": "only fills a volume, then ends", "grafana-control-db-provision": "only runs SQL, then ends",
    "pdns-migrate": "only runs SQL, then ends", "clickhouse-migrate": "only runs SQL, then ends",
}
# Capabilities that only a root process has a use for.
ROOT_CAPABILITIES = ALLOWED_CAP_ADD - {"NET_BIND_SERVICE"}
# Services that may write outside their volumes, and why. None at present.
WRITABLE: dict[str, str] = {}


def memory_limit(service: dict) -> object:
    return service.get("mem_limit") or ((service.get("deploy") or {}).get("resources") or {}).get("limits", {}).get("memory")


def process_limit(service: dict) -> int:
    return int(service.get("pids_limit") or ((service.get("deploy") or {}).get("resources") or {}).get("limits", {}).get("pids") or 0)


def check(config: dict) -> list[str]:
    problems: list[str] = []
    for name, service in sorted(config.get("services", {}).items()):
        # A one-shot tool never runs long enough to need a probe; everything else must be probed.
        oneshot = service.get("restart") == "no" or "tools" in (service.get("profiles") or []) or name.endswith("-init") or name.endswith("-provision")
        health = service.get("healthcheck") or {}
        if not oneshot and (not health or health.get("disable")):
            problems.append(f"{name}: no health check")
        if "no-new-privileges:true" not in (service.get("security_opt") or []):
            problems.append(f"{name}: missing security_opt no-new-privileges:true")
        if "ALL" not in [str(cap).upper() for cap in service.get("cap_drop") or []]:
            problems.append(f"{name}: cap_drop must include ALL")
        extra = {str(cap).upper() for cap in service.get("cap_add") or []} - ALLOWED_CAP_ADD
        if extra:
            problems.append(f"{name}: cap_add outside the allowed set: {', '.join(sorted(extra))}")
        if not memory_limit(service):
            problems.append(f"{name}: no memory limit")
        if process_limit(service) <= 0:
            problems.append(f"{name}: no process limit")
        if not service.get("read_only") and name not in WRITABLE:
            problems.append(f"{name}: writable root file system without a reason")
        if name not in ROOT and ROOT_CAPABILITIES & {str(cap).upper() for cap in service.get("cap_add") or []}:
            problems.append(f"{name}: root capabilities without a reason")
        if service.get("privileged"):
            problems.append(f"{name}: privileged")
        for volume in service.get("volumes") or []:
            source = volume.get("source", "") if isinstance(volume, dict) else str(volume)
            if SOCKET in source and name != "docker-socket-proxy":
                problems.append(f"{name}: mounts the Docker socket")
    return problems


if __name__ == "__main__":
    problems = check(json.load(sys.stdin))
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"compose_policy={'failed' if problems else 'passed'}")
    sys.exit(1 if problems else 0)
