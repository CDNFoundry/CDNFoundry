"""Stack checks behind `cdnfoundry-fleet doctor` and the fleet web "Run check" button."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

from . import clickhouse_cluster, ha, host_network, monitoring_cluster, octane
from .common import FleetError
from .ssh import SshError, Target


@dataclass
class Check:
    node: str
    name: str
    ok: bool
    detail: str = ""


def check_node(transport: Any, target: Target, expected_release: str) -> list[Check]:
    name = target.name
    try:
        reachable = transport.run(target, "true")
    except SshError as exc:
        return [Check(name, "Host reachable", False, str(exc))]
    if not reachable.ok:
        return [Check(name, "Host reachable", False, (reachable.stderr or "ssh failed").strip()[:200])]
    checks = [Check(name, "Host reachable", True)]
    healthy, detail = _containers(transport, target)
    checks.append(Check(name, "Containers healthy", healthy, detail))
    checks.append(_cert_check(transport, target))
    release = transport.run(target, "cat /opt/cdnfoundry/RELEASE 2>/dev/null")
    running = release.stdout.strip()
    checks.append(Check(name, "Release matches", running == expected_release, f"running {running or 'unknown'}, expected {expected_release}"))
    return checks


REMOTE = "/opt/cdnfoundry"
CERT_WARN_DAYS = 30


def _containers(transport: Any, target: Target) -> tuple[bool, str]:
    """Every long-running service of the bundle (restart policy other than "no") must be running and not unhealthy."""
    base = f"cd {REMOTE} && docker compose --env-file .env.prod --profile '*'"
    r = transport.run(target, f"{base} ps -a --format json")
    if not r.ok:
        return False, "docker compose ps failed"
    rows = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if line:
            parsed = json.loads(line)
            rows += parsed if isinstance(parsed, list) else [parsed]
    expected: set[str] | None = None
    config = transport.run(target, f"{base} config --format json")
    if config.ok and config.stdout.strip():
        try:
            services = json.loads(config.stdout)["services"]
            expected = {name for name, svc in services.items() if svc.get("restart", "no") != "no"}
        except (ValueError, KeyError, TypeError):
            expected = None
    seen = {x.get("Service", x.get("Name", "?")): x for x in rows}
    bad = []
    for name, x in sorted(seen.items()):
        running = x.get("State") == "running"
        if x.get("Health") == "unhealthy" or x.get("State") in {"restarting", "dead"}:
            bad.append(name)
        elif expected is not None:
            if name in expected and not running:
                bad.append(name)
        elif not running and x.get("ExitCode", 0) not in (0, None):
            bad.append(name)
    if expected is not None:
        bad += sorted(n for n in expected if n not in seen)
    return not bad, ", ".join(bad[:5]) + (" and more" if len(bad) > 5 else "")


def node_gate(transport: Any, target: Target, node: dict[str, Any], state: dict[str, Any]) -> tuple[bool, str]:
    """After-upgrade gate: containers healthy, DNS over UDP and TCP, control health."""
    ok, detail = _containers(transport, target)
    if not ok:
        return False, f"containers not healthy: {detail}"
    role = node["role"]
    zone = state["global"]["platform_domain"]
    # Probe the address the node really serves on: its bind address, or loopback when it binds the wildcard.
    v4 = node.get("bind_ipv4") or "0.0.0.0"
    families = [("127.0.0.1" if v4 == "0.0.0.0" else v4, "127.0.0.1" if v4 == "0.0.0.0" else v4)]
    v6 = node.get("bind_ipv6") or ""
    if node.get("public_ipv6") or v6:
        host6 = "::1" if v6 in ("", "::") else v6
        families.append((host6, f"[{host6}]"))
    for addr, url_host in families:
        if role in {"dns", "dns-edge"}:
            for proto in ("", "+tcp"):
                # Any reply proves DNSdist is serving; a PoP that has not received its zones yet answers REFUSED, which is fine.
                r = transport.run(target, f"dig @{addr} {proto} +time=3 +tries=1 +noall +comments SOA {zone}".replace("  ", " "))
                if not r.ok or "status:" not in r.stdout:
                    return False, f"DNS did not answer {proto.lstrip('+') or 'udp'} on {addr}"
    if role in {"edge", "dns-edge"}:
        ok, detail = _public_listeners(transport, target, node)
        if not ok:
            return False, detail
    if role == "control":
        host = f"control.{state['global']['operator_domain']}"
        r = transport.run(target, f"curl -fsk -m 8 --resolve {host}:443:127.0.0.1 https://{host}/api/health")
        if not r.ok:
            return False, "control /api/health did not answer"
        # The administrator panel must answer from the host's own fleet address, which is always a management network.
        # A bare 403 here means the management-network check rejects everyone (a wrong or missing proxy hop, a changed allowlist).
        address = node.get("public_ipv4") or "127.0.0.1"
        r = transport.run(target, f"curl -sk -m 8 -o /dev/null -w '%{{http_code}}' --resolve {host}:443:{address} https://{host}/admin/login")
        code = r.stdout.strip()
        if not (code.isdigit() and 200 <= int(code) < 400):
            return False, f"the administrator panel answered {code or 'nothing'} instead of the login page"
    return True, ""


def _public_listeners(transport: Any, target: Target, node: dict[str, Any]) -> tuple[bool, str]:
    """Ports 80 and 443 must accept connections on the node's public addresses, never on loopback.

    The gateway opens listeners only for the pool addresses placed on this PoP, so a PoP with nothing placed has no listener
    on the port at all. That is not a fault; once any listener exists, the public address must answer too.
    """
    addresses = [a for a in (node.get("public_ipv4"), node.get("public_ipv6")) if a]
    if not addresses:
        addresses = [a for a in (node.get("bind_ipv4"), node.get("bind_ipv6")) if a and a not in {"0.0.0.0", "::"}]
    for scheme, port in (("http", 80), ("https", 443)):
        listening = transport.run(target, f"ss -H -ltn 'sport = :{port}'")
        if not listening.ok or not listening.stdout.strip():
            continue
        for addr in addresses:
            r = transport.run(target, f"timeout 6 bash -c 'exec 3<>/dev/tcp/{addr}/{port}'")
            if not r.ok:
                return False, f"{scheme} is listening on this host but not accepting connections on the public address {addr}:{port}"
    return True, ""


def dns_port_conflicts(transport: Any, target: Target, node: dict[str, Any], *, allow_resolved: bool = False) -> tuple[bool, str]:
    """DNSdist publishes port 53. A host resolver already on it (Ubuntu's systemd-resolved listens on 127.0.0.x) breaks a wildcard bind."""
    if node["role"] not in {"dns", "dns-edge"}:
        return True, ""
    result = transport.run(target, "ss -H -ltnup 'sport = :53'")
    if not result.ok:
        return True, ""  # cannot tell; the start itself will report a real conflict
    # Docker's own proxy on the port is this stack from an earlier start, not a foreign listener.
    owners = [line.split()[4].rsplit(":", 1)[0].strip("[]") for line in result.stdout.splitlines()
              if len(line.split()) >= 5 and "docker-proxy" not in line and not (allow_resolved and 'systemd-resolve' in line)]
    families = ((node.get("bind_ipv4") or "0.0.0.0", "0.0.0.0"), (node.get("bind_ipv6") or "", "::"))
    for bind, wildcard in families:
        if not bind:
            continue
        clash = sorted({o for o in owners if (":" in o) == (":" in wildcard) and (bind == wildcard or o in (bind, wildcard, "*"))})
        if clash:
            return False, (f"port 53 on {', '.join(clash)} is already in use (the host resolver?). A wildcard bind cannot share it: "
                           f"set the node's bind address to its public address with `update-node --node {node['name']} --bind-ipv4 <address>`"
                           f"{' --bind-ipv6 <address>' if node.get('bind_ipv6') else ''}")
    return True, ""


def gate_with_retry(check: Any, *, attempts: int = 18, delay: float = 10.0, sleep: Any = None, report: Any = None) -> tuple[bool, str]:
    """Services take a while to answer after a start; the gate passes as soon as one attempt does and fails after a bounded wait."""
    import time

    sleep = sleep or time.sleep
    detail = ""
    for attempt in range(attempts):
        ok, detail = check()
        if ok:
            return True, ""
        if report:
            report(f"gate attempt {attempt + 1}/{attempts} failed: {detail}")
        if attempt < attempts - 1:
            sleep(delay)
    return False, detail


def _cert_check(transport: Any, target: Target) -> Check:
    days = CERT_WARN_DAYS
    r = transport.run(target, f"cd {REMOTE} && openssl x509 -checkend {days * 86400} -noout -in pki/node.crt")
    return Check(target.name, "Node certificate valid", r.ok, "" if r.ok else f"expires within {days} days or unreadable")


def control_components(transport: Any, target: Target) -> list[Check]:
    r = transport.run(target, f"cd {REMOTE} && docker compose --env-file .env.prod exec -T core php artisan cdnf:system:components")
    if not r.ok:
        return [Check(target.name, "Control plane components", False, "could not read component health")]
    try:
        data = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return [Check(target.name, "Control plane components", False, "unreadable component output")]
    out = [Check(target.name, f"Component {name}", c.get("status") == "healthy", "" if c.get("status") == "healthy" else str(c.get("details", ""))[:160])
           for name, c in sorted(data.get("components", {}).items())]
    out += [Check(target.name, f"Queue {name}", q.get("status") in {"healthy", "ok"}, "" if q.get("status") in {"healthy", "ok"} else str(q)[:160])
            for name, q in sorted(data.get("queues", {}).items())]
    return out


def monitoring_checks(transport: Any, target: Target) -> list[Check]:
    # Prometheus publishes no host port (telemetry stays private), so the query runs inside the container's own network namespace, as the reload checks already do.
    r = transport.run(target, f"cd {REMOTE} && docker compose --env-file .env.prod exec -T prometheus wget -qO- "
                               "'http://127.0.0.1:9090/api/v1/query?query=ALERTS%7Balertname%3D%22Watchdog%22%7D'")
    firing = r.ok and '"alertname":"Watchdog"' in r.stdout.replace(" ", "")
    return [Check(target.name, "Watchdog alert firing", firing, "" if firing else "Prometheus does not report Watchdog")]


def member_checks(transport: Any, target: Target, state: dict[str, Any]) -> list[Check]:
    """Each service this node runs for the monitoring cluster answers, and an Alertmanager sees every other member."""
    duties = monitoring_cluster.duties(state, target.name)
    if target.name == monitoring_cluster.monitoring_host(state):
        duties = ["alertmanager"] if monitoring_cluster.enabled(state) else []
    probes = {"prometheus": ("Regional Prometheus ready", "prometheus", "http://127.0.0.1:9090/-/ready"),
              "central": ("Central Prometheus ready", "prometheus", "http://127.0.0.1:9090/-/ready"),
              "alertmanager": ("Alertmanager ready", "alertmanager", "http://127.0.0.1:9093/-/ready")}
    out = []
    for duty in duties:
        if duty not in probes:
            continue
        label, service, url = probes[duty]
        ok = transport.run(target, f"cd {REMOTE} && docker compose --env-file .env.prod exec -T {service} wget -qO- '{url}'").ok
        out.append(Check(target.name, label, ok, "" if ok else f"{service} does not answer"))
    expected = len(monitoring_cluster.alertmanagers(state))
    if "alertmanager" in duties and expected > 1:
        r = transport.run(target, f"cd {REMOTE} && docker compose --env-file .env.prod exec -T alertmanager wget -qO- 'http://127.0.0.1:9093/metrics'")
        seen = next((line.split()[-1] for line in r.stdout.splitlines() if line.startswith("alertmanager_cluster_members ")), "0") if r.ok else "0"
        ok = seen == str(expected)
        out.append(Check(target.name, "Alertmanager cluster complete", ok, "" if ok else f"sees {seen} of {expected} members; check port 9094 on the private network"))
    return out


def clickhouse_checks(transport: Any, target: Target, state: dict[str, Any]) -> list[Check]:
    """A server's replicated tables are writable and every replica answers; a Keeper member answers."""
    out: list[Check] = []
    compose = f"cd {REMOTE} && docker compose --env-file .env.prod exec -T"
    if target.name in clickhouse_cluster.replicas(state):
        r = transport.run(target, f"{compose} clickhouse sh /cluster.sh status")
        try:
            status = json.loads(r.stdout.strip().splitlines()[-1]) if r.ok else {}
            ok = bool(status) and int(status["readonly"]) == 0 and int(status["incomplete"]) == 0
            detail = "" if ok else f"{status.get('readonly')} read-only table(s), {status.get('incomplete')} table(s) with a replica missing"
        except (ValueError, KeyError, IndexError):
            ok, detail = False, "ClickHouse does not answer"
        out.append(Check(target.name, "ClickHouse replication", ok, detail))
    if target.name in clickhouse_cluster.keeper_nodes(state):
        r = transport.run(target, f"{compose} clickhouse-keeper clickhouse keeper-client -h 127.0.0.1 -p {clickhouse_cluster.KEEPER_PORT} -q ruok")
        ok = r.ok and "imok" in r.stdout
        out.append(Check(target.name, "Keeper member answers", ok, "" if ok else "no answer"))
    return out


def host_network_check(transport: Any, target: Target, node: dict[str, Any], stage: str, http3: bool = False) -> Check:
    def run(command: str) -> str:
        r = transport.run(target, command)
        if not r.ok:
            raise FleetError(f"`{command[:60]}` failed")
        return r.stdout

    detail = host_network.check(run, {**node, "name": target.name}, stage, http3)
    return Check(target.name, f"Host network mode ({stage}{', HTTP/3' if http3 else ''})", not detail, detail)


def octane_check(transport: Any, target: Target) -> Check:
    """The web server of a node in Octane mode reaches Octane, which answers the application's health route."""
    r = transport.run(target, f"cd {REMOTE} && docker compose --env-file .env.prod --profile '*' exec -T web wget -qO- -T 5 http://octane-app:8000/up")
    return Check(target.name, "Octane serves the panels", r.ok, "" if r.ok else "the web container cannot reach Octane; see the octane service logs")


def run_checks(transport: Any, targets: dict[str, Target], release: str, roles: dict[str, str] | None = None, monitoring_hosts: set[str] | None = None, progress: Any = None,
               state: dict[str, Any] | None = None) -> list[Check]:
    out: list[Check] = []
    roles = roles or {}
    if progress:
        progress.plan([{"id": f"{t.name}:check", "node": t.name, "kind": "check", "label": f"{t.name}: check"} for t in targets.values()])
    for target in targets.values():
        step = f"{target.name}:check"
        if progress:
            progress.step(step, "running")
        before = len(out)
        node_checks = check_node(transport, target, release)
        out += node_checks
        if all(c.ok for c in node_checks if c.name == "Host reachable"):
            if roles.get(target.name) == "control":
                out += control_components(transport, target)
            if target.name in (monitoring_hosts or set()):
                out += monitoring_checks(transport, target)
            if state and monitoring_cluster.enabled(state):
                out += member_checks(transport, target, state)
            if state and clickhouse_cluster.enabled(state):
                out += clickhouse_checks(transport, target, state)
            node = (state or {}).get("nodes", {}).get(target.name)
            # A standby runs no web server until it is promoted.
            if node and octane.enabled(node) and ha.role_of(state, node["name"]) != "standby":
                out.append(octane_check(transport, target))
            stage = host_network.stage_of(state, {**node, "name": target.name}) if node else None
            if stage:
                out.append(host_network_check(transport, target, node, stage, host_network.serves_http3(state, {**node, "name": target.name})))
        if progress:
            bad = [c for c in out[before:] if not c.ok]
            made = len(out) - before
            progress.line(f"{target.name}: {made} checks, " + (f"{len(bad)} failing: " + ", ".join(c.name + (f" ({c.detail})" if c.detail else "") for c in bad) if bad else "all passed"))
            progress.step(step, "failed" if bad else "ok", "; ".join(f"{c.name}" for c in bad)[:200])
    return out


def as_dicts(checks: list[Check]) -> list[dict[str, Any]]:
    return [asdict(c) for c in checks]
