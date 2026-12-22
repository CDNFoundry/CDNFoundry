"""The optional XDP packet filter on edge and DNS hosts: which hosts run it, how it renders, and how it is turned on and off.

It is off until `packet-filter enable` names a host. The program and its loader are part of the edge gateway image, so the
release manifest that pins that image covers them. The loader holds the program's attachment: a loader that stops, for
any reason, leaves the host without a filter. A newly enabled filter also detaches by itself unless Fleet confirms it
after checking that the host still answers.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import re
import secrets
import socket
import struct
import time
from typing import Any, Callable

from .common import FleetError, ValidationError
from .firewall import fleet_addresses

SERVICE = "packet-filter"
VOLUMES = ("packet-filter-state", "packet-filter-metrics")
ROLES = frozenset({"edge", "dns", "dns-edge"})
DEFAULTS = {"syn_per_second": 1000, "udp_per_second": 10000}
RATE_BOUNDS = (10, 10_000_000)
MAXIMUM_INTERFACES = 8
MAXIMUM_ALLOWED = 1024
# A filter that Fleet does not confirm within this time detaches by itself.
CONFIRM_SECONDS = 180
MINIMUM_KERNEL = (5, 9)
INTERFACE = re.compile(r"^[A-Za-z0-9_.@-]{1,15}$")
TEXTFILES = "/textfile"
# Every command names the container by its Compose label, so detaching works whatever the bundle on the host says.
# A step that fails stops the command, so a host is never reported detached when Docker could not be asked.
DETACH = (f"ids=$(docker ps -aq --filter label=com.docker.compose.service={SERVICE}) && {{ [ -z \"$ids\" ] || docker rm -f $ids >/dev/null; }} && "
          f"volumes=$(docker volume ls -q --filter label=com.docker.compose.volume={VOLUMES[0]}) && {{ [ -z \"$volumes\" ] || docker volume rm $volumes >/dev/null; }}")
COMPOSE = "docker compose --env-file .env.prod --profile '*'"
EXEC = f"{COMPOSE} exec -T {SERVICE} packet-filter"
# A one-off container, so the confirmation can be withdrawn whether or not the loader is running.
UNCONFIRM = f"{COMPOSE} run --rm --no-deps -T {SERVICE} unconfirm"
# A restarted loader attaches again with a new confirmation window, also when the deployment changed nothing.
RESTART = f"{COMPOSE} restart {SERVICE}"


def hosts(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return state.get("features", {}).get("packet_filter", {}).get("hosts", {})


def normalize(settings: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(settings) - {*DEFAULTS, "interfaces"})
    if unknown:
        raise ValidationError(f"Unknown packet filter setting(s): {', '.join(unknown)}")
    result: dict[str, Any] = {}
    for name, fallback in DEFAULTS.items():
        value = settings.get(name, fallback)
        if type(value) is not int or not RATE_BOUNDS[0] <= value <= RATE_BOUNDS[1]:
            raise ValidationError(f"{name} must be a whole number from {RATE_BOUNDS[0]} to {RATE_BOUNDS[1]}")
        result[name] = value
    interfaces = settings.get("interfaces", [])
    if not isinstance(interfaces, list) or len(interfaces) > MAXIMUM_INTERFACES or not all(isinstance(i, str) and INTERFACE.match(i) for i in interfaces):
        raise ValidationError(f"interfaces must be at most {MAXIMUM_INTERFACES} network interface names")
    if any(i == "lo" or i.startswith(("docker", "br-", "veth")) for i in interfaces):
        raise ValidationError("The packet filter never attaches to loopback, a container bridge or a container interface")
    result["interfaces"] = interfaces
    return result


def validate(features: dict[str, Any]) -> None:
    """State validation. A state written before the filter existed has no entry: every host is without it."""
    section = features.get("packet_filter", {})
    if not isinstance(section, dict) or set(section) - {"hosts"} or not isinstance(section.get("hosts", {}), dict):
        raise ValidationError("Invalid packet filter settings")
    for settings in section.get("hosts", {}).values():
        normalize(settings)


def settings_for(state: dict[str, Any], node: dict[str, Any]) -> dict[str, Any] | None:
    found = hosts(state).get(node["name"])
    return normalize(found) if found is not None and node["role"] in ROLES else None


def allowed(state: dict[str, Any]) -> list[str]:
    """Never filtered: every fleet address and the operator's management networks."""
    v4, v6 = fleet_addresses(state)
    networks = [*v4, *v6, *state["global"].get("management_networks", [])]
    if len(networks) > MAXIMUM_ALLOWED:
        raise ValidationError(f"The packet filter holds at most {MAXIMUM_ALLOWED} unfiltered networks; this fleet needs {len(networks)}")
    return networks


def apply_compose(state: dict[str, Any], node: dict[str, Any], base: dict[str, Any], compose: dict[str, Any]) -> None:
    """Add the service to the bundle of a host that runs the filter. Every other bundle is unchanged."""
    settings = settings_for(state, node)
    if settings is None:
        return
    service = copy.deepcopy(base["services"][SERVICE])
    service["environment"] = {
        "PACKET_FILTER_ALLOW": ",".join(allowed(state)),
        "PACKET_FILTER_INTERFACES": ",".join(settings["interfaces"]),
        "PACKET_FILTER_SYN_PER_SECOND": str(settings["syn_per_second"]),
        "PACKET_FILTER_UDP_PER_SECOND": str(settings["udp_per_second"]),
        "PACKET_FILTER_CONFIRM_SECONDS": str(CONFIRM_SECONDS),
    }
    compose["services"][SERVICE] = service
    for volume in VOLUMES:
        compose.setdefault("volumes", {})[volume] = copy.deepcopy(base["volumes"][volume])
    exporter = compose["services"].get("node-exporter")
    if exporter is not None:
        # The counters reach Prometheus through the node metrics the host already exports.
        exporter["volumes"] = [*exporter.get("volumes", []), f"{VOLUMES[1]}:{TEXTFILES}:ro"]
        exporter["command"] = [*exporter.get("command", []), f"--collector.textfile.directory={TEXTFILES}"]


def probe(node: dict[str, Any], platform_domain: str, timeout: float = 3.0) -> dict[str, bool]:
    """What this workstation can reach on the host's public addresses. Compared before and after attaching."""
    results: dict[str, bool] = {}
    for address in (node.get("public_ipv4"), node.get("public_ipv6")):
        if not address:
            continue
        family = socket.AF_INET6 if ipaddress.ip_address(address).version == 6 else socket.AF_INET
        if node["role"] in {"dns", "dns-edge"}:
            identifier = secrets.randbits(16)
            question = b"".join(bytes([len(label)]) + label.encode() for label in platform_domain.split(".")) + b"\x00\x00\x06\x00\x01"
            answered = False
            for _ in range(2):
                with socket.socket(family, socket.SOCK_DGRAM) as sock:
                    sock.settimeout(timeout)
                    try:
                        sock.sendto(struct.pack(">HHHHHH", identifier, 0x0100, 1, 0, 0, 0) + question, (address, 53))
                        answered = sock.recv(512)[:2] == struct.pack(">H", identifier)
                    except OSError:
                        pass
                if answered:
                    break
            results[f"DNS {address}"] = answered
        if node["role"] in {"edge", "dns-edge"}:
            for port in (80, 443):
                try:
                    socket.create_connection((address, port), timeout=timeout).close()
                    results[f"TCP {address} port {port}"] = True
                except OSError:
                    results[f"TCP {address} port {port}"] = False
    return results


def _node(engine: Any, state: dict[str, Any], name: str) -> dict[str, Any]:
    if name not in state["nodes"]:
        raise ValidationError(f"Unknown node: {name}")
    return {**state["nodes"][name], "name": name}


def _save(engine: Any, name: str, settings: dict[str, Any] | None) -> None:
    state = engine.state()
    candidate = copy.deepcopy(state)
    entries = dict(hosts(candidate))
    if settings is None:
        entries.pop(name, None)
    else:
        entries[name] = settings
    candidate.setdefault("features", {})["packet_filter"] = {"hosts": entries}
    engine.store.validate(candidate, require_secrets=False)
    engine.store._write(candidate)


def _status(engine: Any, name: str) -> dict[str, Any]:
    try:
        return json.loads(engine.run_on(name, f"{EXEC} status").strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise FleetError(f"{name}: the packet filter did not report a status") from exc


def _wait_attached(engine: Any, name: str, sleep: Callable[[float], None]) -> dict[str, Any]:
    problem = "the loader did not report"
    for _ in range(30):
        try:
            report = _status(engine, name)
        except FleetError as exc:
            problem = str(exc)
        else:
            # "stopped" is the last word of the loader that the restart replaced.
            if report.get("attached") or report.get("reason") not in (None, "", "stopped"):
                return report
        sleep(2)
    raise FleetError(f"{name}: {problem}")


def _apply(engine: Any, node: dict[str, Any], settings: dict[str, Any], before: dict[str, bool], *, running: bool,
           domain: str, prober: Callable[..., dict[str, bool]], sleep: Callable[[float], None]) -> dict[str, Any]:
    """Deploy one set of settings unconfirmed and confirm it only after the loader reports and the host still answers."""
    name = node["name"]
    _save(engine, name, settings)
    if running:
        # From here on a host that Fleet can no longer reach frees itself.
        engine.run_on(name, UNCONFIRM)
    outcome = engine.apply_config()
    if not outcome.ok:
        raise FleetError(f"{outcome.failed}: {outcome.detail}")
    engine.run_on(name, UNCONFIRM)
    engine.run_on(name, RESTART)
    report = _wait_attached(engine, name, sleep)
    if not report.get("attached"):
        raise FleetError(f"{name}: the filter is not attached: {report.get('reason')}")
    after = prober(node, domain)
    lost = sorted(check for check, ok in before.items() if ok and not after.get(check))
    if lost:
        raise FleetError(f"{name}: stopped answering with the filter attached: {', '.join(lost)}")
    engine.run_on(name, f"{EXEC} confirm")
    return report


def enable(engine: Any, name: str, changes: dict[str, Any], *, prober: Callable[..., dict[str, bool]] = probe,
           sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Attach the filter on one installed host, or change its settings, and keep the result only if the host still answers.

    A first attach that fails is removed. A failed change puts the previous settings back.
    """
    say = say or engine.say
    state = engine.state()
    node = _node(engine, state, name)
    if node["role"] not in ROLES or not node.get("enabled", True):
        raise ValidationError(f"{name} is not an enabled edge or DNS host")
    if name not in engine.installed() or engine.release_manifest() is None:
        raise ValidationError(f"{name} is not installed yet; deploy it first")
    if engine.held_rollout():
        raise ValidationError("A rollout in waves is held; finish it before changing the packet filter")
    previous = hosts(state).get(name)
    settings = normalize({**(previous or {}), **changes})
    release = engine.run_on(name, "uname -r").strip()
    kernel = re.match(r"(\d+)\.(\d+)", release)
    if kernel is None or (int(kernel[1]), int(kernel[2])) < MINIMUM_KERNEL:
        raise ValidationError(f"{name} runs kernel {release}; the packet filter needs {MINIMUM_KERNEL[0]}.{MINIMUM_KERNEL[1]} or later")
    pending, _ = engine.config_plan()
    if pending.steps:
        raise ValidationError("Other configuration changes are not deployed yet; run `apply-config` first, so a refused filter can be undone alone")
    domain = state["global"]["platform_domain"]
    before = prober(node, domain)

    def apply(wanted: dict[str, Any], running: bool) -> dict[str, Any]:
        return _apply(engine, node, wanted, before, running=running, domain=domain, prober=prober, sleep=sleep)

    lost_host = (f"An unconfirmed filter detaches by itself within {CONFIRM_SECONDS} seconds; then run "
                 f"`packet-filter disable {name}`")
    try:
        report = apply(settings, previous is not None)
    except Exception as exc:
        if previous is None:
            say(f"{name}: {exc}. Removing the filter again.")
            try:
                disable(engine, name, say=say)
            except FleetError as undo:
                raise FleetError(f"{exc}. Removing it also failed: {undo}. {lost_host}") from exc
            raise
        say(f"{name}: {exc}. Putting the previous settings back.")
        try:
            apply(normalize(previous), True)
        except FleetError as undo:
            raise FleetError(f"{exc}. Restoring the previous settings also failed: {undo}. The fleet records the previous settings. {lost_host}") from exc
        raise FleetError(f"{exc}. The previous settings are attached again") from exc
    if not any(before.values()):
        say(f"{name}: this workstation reached no public service before attaching, so only the loader's own report was checked")
    generic = [i["name"] for i in report.get("interfaces", []) if i.get("mode") == "generic"]
    if generic:
        say(f"{name}: {', '.join(generic)} runs the filter in generic mode, which is slower than driver mode")
    engine.events.append({"kind": "packet-filter-enabled", "node": name})
    return {"node": name, "attached": True, "interfaces": report.get("interfaces", []), "checks": sorted(k for k, ok in before.items() if ok), **settings}


def disable(engine: Any, name: str, *, say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Detach on one host, at once, then record it and bring the host's bundle up to date."""
    say = say or engine.say
    _node(engine, engine.state(), name)
    engine.run_on(name, DETACH)
    say(f"{name}: the filter is detached")
    if name in hosts(engine.state()):
        _save(engine, name, None)
        if name in engine.installed():
            outcome = engine.apply_config()
            if not outcome.ok:
                raise FleetError(f"The filter is detached, but the host's configuration was not updated: {outcome.failed}: {outcome.detail}. Run `apply-config`")
    engine.events.append({"kind": "packet-filter-disabled", "node": name})
    return {"node": name, "attached": False}


def status(engine: Any, name: str | None = None) -> list[dict[str, Any]]:
    state = engine.state()
    if name is not None:
        _node(engine, state, name)
    rows = []
    for host in [name] if name else sorted(set(hosts(state)) & set(state["nodes"])):
        if host not in hosts(state):
            rows.append({"node": host, "enabled": False})
            continue
        try:
            rows.append({"node": host, "enabled": True, **_status(engine, host)})
        except FleetError as exc:
            rows.append({"node": host, "enabled": True, "attached": None, "reason": str(exc)})
    return rows
