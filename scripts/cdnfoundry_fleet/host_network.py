"""The optional host network mode of edge hosts: the cells listen on their pool addresses themselves, and the gateway holds no listener.

It is off until `host-network enable` names a host, and it needs the runtime store on that host. A host passes through
two stages, and each is deployed and checked before the next one:

- `prepared`: the cells run on the host network and hold only loopback listeners, on the ports the gateway already
  targets. The gateway still serves every public address.
- `active`: the edge agent tells the cells their pool addresses, and the gateway releases them.

Turning it off walks the same stages backwards, so the path that takes over is ready before the other one stops.

HTTP/3 is a second, separate switch of an `active` host: the cells add QUIC listeners on UDP 443 of the same addresses.
"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import time
from typing import Any, Callable

from .common import FleetError, RenderError, ValidationError

ROLES = frozenset({"edge", "dns-edge"})
STAGES = ("prepared", "active")
CELLS = tuple(f"cell-{number:02d}" for number in range(1, 9))
# The loopback ports the cells publish in compose.prod.yml. The gateway targets the first two, and keeps doing so.
HTTP_PORT, HTTPS_PORT, STATUS_PORT = 18081, 18444, 19081
SOCKET_VOLUME = "edge-cell-sockets"
SOCKET_DIR = "/run/cdnfoundry-cells"
START_SCRIPT = "/usr/local/bin/cdnfoundry-edge-host-network"
DEFAULT_EDGE_SUBNET = "172.29.250.0/24"
# What a cell reports while it holds no service address.
NO_ADDRESSES = hashlib.sha256(b"").hexdigest()


def probe(node: dict[str, Any], platform_domain: str) -> dict[str, bool]:
    from .packet_filter import probe as reach  # the packet filter imports the firewall, which imports this module

    return reach(node, platform_domain)


def hosts(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return state.get("features", {}).get("host_network", {}).get("hosts", {})


def validate(features: dict[str, Any]) -> None:
    """State validation. A state written before the mode existed has no entry: every host is without it."""
    section = features.get("host_network", {})
    if not isinstance(section, dict) or set(section) - {"hosts"} or not isinstance(section.get("hosts", {}), dict):
        raise ValidationError("Invalid host network settings")
    for settings in section.get("hosts", {}).values():
        if not isinstance(settings, dict) or set(settings) - {"stage", "http3"} or settings.get("stage") not in STAGES:
            raise ValidationError(f"A host network host has a stage, one of: {', '.join(STAGES)}")
        if "http3" in settings and (settings["http3"] is not True or settings["stage"] != "active"):
            raise ValidationError("HTTP/3 is true or absent, and only for a host in the active stage")


def stage_of(state: dict[str, Any], node: dict[str, Any]) -> str | None:
    found = hosts(state).get(node["name"])
    return found["stage"] if found and node["role"] in ROLES else None


def serves_http3(state: dict[str, Any], node: dict[str, Any]) -> bool:
    return stage_of(state, node) == "active" and hosts(state)[node["name"]].get("http3") is True


def has_runtime_store(node: dict[str, Any]) -> bool:
    return node.get("extra_env", {}).get("EDGE_RUNTIME_STORE") == "true"


def apply_compose(state: dict[str, Any], node: dict[str, Any], base: dict[str, Any], compose: dict[str, Any]) -> None:
    """Rewrite the edge services of a host that runs the mode. Every other bundle is unchanged."""
    stage = stage_of(state, node)
    if stage is None:
        return
    name = node["name"]
    if not has_runtime_store(node):
        raise RenderError(f"{name}: host network mode needs the runtime store. Set it with `update-node --node {name} --extra-env EDGE_RUNTIME_STORE=true`, "
                          f"or turn the mode off with `host-network disable {name}`")
    services = compose["services"]
    telemetry = ""
    if "vector" in services:
        # A cell on the host network cannot resolve container names, so the log collector gets a fixed address.
        subnet = ipaddress.ip_network(node.get("extra_env", {}).get("EDGE_NETWORK_SUBNET") or DEFAULT_EDGE_SUBNET)
        telemetry = str(subnet.broadcast_address - 1)
        networks = services["vector"]["networks"]
        networks = dict(networks) if isinstance(networks, dict) else {network: {} for network in networks}
        networks["edge"] = {**(networks.get("edge") or {}), "ipv4_address": telemetry}
        services["vector"]["networks"] = networks
    for number, cell in enumerate(CELLS):
        if cell not in services:
            continue
        service = services[cell] = copy.deepcopy(services[cell])
        for key in ("networks", "ports", "sysctls"):
            service.pop(key, None)
        service["network_mode"] = "host"
        service["cap_add"] = [*service.get("cap_add", []), "NET_BIND_SERVICE"]
        service["ulimits"] = {"nofile": {"soft": 131072, "hard": 131072}}
        # An image without the start script fails to start here: it never runs half in this mode.
        service["entrypoint"] = [START_SCRIPT]
        service["command"] = ["/usr/local/openresty/bin/openresty", "-g", "daemon off;"]
        environment = {
            **service["environment"],
            "EDGE_LOOPBACK_HTTP_PORT": str(HTTP_PORT + number),
            "EDGE_LOOPBACK_HTTPS_PORT": str(HTTPS_PORT + number),
            "EDGE_LOOPBACK_STATUS_PORT": str(STATUS_PORT + number),
            "EDGE_CELL_SOCKET_DIR": SOCKET_DIR,
            "EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS": "127.0.0.1/32",
        }
        if telemetry:
            environment["EDGE_TELEMETRY_HOST"] = telemetry
        if serves_http3(state, node):
            environment["EDGE_HTTP3"] = "true"
        connections = node.get("extra_env", {}).get("EDGE_WORKER_CONNECTIONS")
        if connections:
            environment["EDGE_WORKER_CONNECTIONS"] = connections
        service["environment"] = environment
        service["volumes"] = [*service["volumes"], f"{SOCKET_VOLUME}:{SOCKET_DIR}"]
        service["healthcheck"] = {**service["healthcheck"], "test": ["CMD", "wget", "-qO-", f"http://127.0.0.1:{STATUS_PORT + number}/healthz"]}
    agent = services["edge-agent"]
    agent["environment"] = {**agent["environment"], "EDGE_CELL_SOCKET_DIR": SOCKET_DIR, "EDGE_HOST_NETWORK": "true" if stage == "active" else "false"}
    agent["volumes"] = [*agent["volumes"], f"{SOCKET_VOLUME}:{SOCKET_DIR}"]
    compose.setdefault("volumes", {})[SOCKET_VOLUME] = {}


def _metrics_port(node: dict[str, Any]) -> str:
    return node.get("extra_env", {}).get("EDGE_GATEWAY_METRICS_ADDRESS", "0.0.0.0:9105").rsplit(":", 1)[-1]


def gateway_listeners(run: Callable[[str], str], node: dict[str, Any]) -> int:
    port = _metrics_port(node)
    if not port.isdigit():
        raise FleetError(f"{node['name']}: EDGE_GATEWAY_METRICS_ADDRESS has no port")
    for line in run(f"curl -fsS -m 5 http://127.0.0.1:{port}/metrics").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "cdnfoundry_gateway_listeners" and parts[1].isdigit():
            return int(parts[1])
    raise FleetError(f"{node['name']}: the gateway did not report its listeners")


def holding_cells(run: Callable[[str], str]) -> list[str]:
    """The cells that hold service addresses right now. Every cell must answer."""
    ports = " ".join(str(STATUS_PORT + number) for number in range(len(CELLS)))
    digests = run(f"for port in {ports}; do curl -fsS -m 5 http://127.0.0.1:$port/listeners || exit 1; echo; done").split()
    if len(digests) != len(CELLS):
        raise FleetError("Not every cell reported its listeners")
    return [cell for cell, digest in zip(CELLS, digests) if digest != NO_ADDRESSES]


def _node(state: dict[str, Any], name: str) -> dict[str, Any]:
    if name not in state["nodes"]:
        raise ValidationError(f"Unknown node: {name}")
    return {**state["nodes"][name], "name": name}


def _deploy(engine: Any, name: str, stage: str | None, http3: bool | None = None) -> None:
    """Record the stage of one host, then deploy it. `http3` left out keeps what an active host already serves."""
    candidate = copy.deepcopy(engine.state())
    entries = dict(hosts(candidate))
    if stage is None:
        entries.pop(name, None)
    else:
        keep = entries.get(name, {}).get("http3", False) if http3 is None else http3
        entries[name] = {"stage": stage, **({"http3": True} if keep and stage == "active" else {})}
    candidate.setdefault("features", {})["host_network"] = {"hosts": entries}
    engine.store.validate(candidate, require_secrets=False)
    engine.store._write(candidate)
    outcome = engine.apply_config()
    if not outcome.ok:
        raise FleetError(f"{outcome.failed}: {outcome.detail}")


def _wait(check: Callable[[], str], sleep: Callable[[float], None]) -> None:
    """`check` returns what is still wrong, or nothing. The handover takes seconds; this waits a bounded minute or two."""
    problem = ""
    for _ in range(45):
        try:
            problem = check()
        except FleetError as exc:
            problem = str(exc)
        if not problem:
            return
        sleep(2)
    raise FleetError(problem)


def _lost(node: dict[str, Any], domain: str, before: dict[str, bool], prober: Callable[..., dict[str, bool]]) -> str:
    after = prober(node, domain)
    lost = sorted(check for check, ok in before.items() if ok and not after.get(check))
    return f"{node['name']} stopped answering: {', '.join(lost)}" if lost else ""


def enable(engine: Any, name: str, *, prober: Callable[..., dict[str, bool]] = probe,
           sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Move one installed edge host to the mode. A step that fails walks the host back to the gateway path."""
    say = say or engine.say
    state = engine.state()
    node = _node(state, name)
    if node["role"] not in ROLES or not node.get("enabled", True):
        raise ValidationError(f"{name} is not an enabled edge host")
    if not has_runtime_store(node):
        raise ValidationError(f"{name}: host network mode needs the runtime store. Run `update-node --node {name} --extra-env EDGE_RUNTIME_STORE=true` "
                              "and `apply-config`, check the PoP, then enable the mode")
    if name not in engine.installed() or engine.release_manifest() is None:
        raise ValidationError(f"{name} is not installed yet; deploy it first")
    if engine.held_rollout():
        raise ValidationError("A rollout in waves is held; finish it before changing the host network mode")
    pending, _ = engine.config_plan()
    if pending.steps:
        raise ValidationError("Other configuration changes are not deployed yet; run `apply-config` first, so a refused switch can be undone alone")
    domain = state["global"]["platform_domain"]
    before = prober(node, domain)
    started = stage_of(state, node)

    def run(command: str) -> str:
        return engine.run_on(name, command)

    try:
        if started != "active":
            say(f"{name}: moving the cells to the host network; the gateway keeps serving")
            _deploy(engine, name, "prepared")

            def prepared() -> str:
                holding_cells(run)  # every cell answers
                return _lost(node, domain, before, prober)

            _wait(prepared, sleep)
        relayed = gateway_listeners(run, node)
        say(f"{name}: handing the service addresses from the gateway to the cells")
        _deploy(engine, name, "active")

        def switched() -> str:
            if gateway_listeners(run, node):
                return f"{name}: the gateway still holds listeners; the edge agent has not published the addresses"
            if relayed and not holding_cells(run):
                return f"{name}: no cell holds a service address"
            return _lost(node, domain, before, prober)

        _wait(switched, sleep)
    except Exception as exc:
        if started == "active":
            raise
        say(f"{name}: {exc}. Returning to the gateway path.")
        try:
            disable(engine, name, prober=prober, sleep=sleep, say=say)
        except FleetError as undo:
            raise FleetError(f"{exc}. Returning also failed: {undo}. Run `host-network status {name}`, then `host-network disable {name}`") from exc
        raise FleetError(f"{exc}. The host is back on the gateway path") from exc
    engine.events.append({"kind": "host-network-enabled", "node": name})
    return {"node": name, "stage": "active", "cells": holding_cells(run)}


def disable(engine: Any, name: str, *, prober: Callable[..., dict[str, bool]] = probe,
            sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Return one host to the gateway path: the gateway takes the addresses back before the cells leave the host network."""
    say = say or engine.say
    state = engine.state()
    node = _node(state, name)
    stage = hosts(state).get(name, {}).get("stage")
    if stage is None:
        return {"node": name, "stage": None}
    installed = name in engine.installed()
    if installed and node["role"] in ROLES and has_runtime_store(node):

        def run(command: str) -> str:
            return engine.run_on(name, command)

        domain = state["global"]["platform_domain"]
        before = prober(node, domain)
        # Unreadable cells count as serving: the gateway must then prove it holds listeners again.
        try:
            serving = bool(holding_cells(run))
        except FleetError:
            serving = stage == "active"
        say(f"{name}: handing the service addresses back to the gateway")
        _deploy(engine, name, "prepared")

        def returned() -> str:
            if serving and not gateway_listeners(run, node):
                return f"{name}: the gateway holds no listener yet, so the cells keep the addresses. The edge agent needs the control plane to publish them"
            if holding_cells(run):
                return f"{name}: a cell still holds a service address"
            return _lost(node, domain, before, prober)

        _wait(returned, sleep)
    say(f"{name}: moving the cells back to their container networks")
    if installed:
        _deploy(engine, name, None)
    else:
        candidate = copy.deepcopy(engine.state())
        candidate["features"]["host_network"]["hosts"].pop(name, None)
        engine.store._write(candidate)
    engine.events.append({"kind": "host-network-disabled", "node": name})
    return {"node": name, "stage": None}


def quic_listening(run: Callable[[str], str]) -> bool:
    return bool(run("ss -Hlun 'sport = :443'").strip())


def _require_active(engine: Any, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    state = engine.state()
    node = _node(state, name)
    if stage_of(state, node) != "active":
        raise ValidationError(f"{name}: HTTP/3 needs host network mode on this host, because the gateway path carries no UDP. "
                              f"Run `host-network enable {name}` first")
    if engine.held_rollout():
        raise ValidationError("A rollout in waves is held; finish it before changing HTTP/3")
    pending, _ = engine.config_plan()
    if pending.steps:
        raise ValidationError("Other configuration changes are not deployed yet; run `apply-config` first, so a refused switch can be undone alone")
    return state, node


def enable_http3(engine: Any, name: str, *, prober: Callable[..., dict[str, bool]] = probe,
                 sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Add QUIC listeners to a host whose cells hold the addresses. A host that then has none is returned to TCP only."""
    say = say or engine.say
    state, node = _require_active(engine, name)
    domain = state["global"]["platform_domain"]
    before = prober(node, domain)
    already = serves_http3(state, node)

    def run(command: str) -> str:
        return engine.run_on(name, command)

    say(f"{name}: adding HTTP/3 on UDP 443; the cells restart")
    try:
        _deploy(engine, name, "active", True)

        def serving() -> str:
            if holding_cells(run) and not quic_listening(run):
                return f"{name}: nothing listens on UDP 443; the release of this host may not offer HTTP/3, or another program holds the port"
            return _lost(node, domain, before, prober)

        _wait(serving, sleep)
    except Exception as exc:
        if already:
            raise
        say(f"{name}: {exc}. Turning HTTP/3 off again.")
        try:
            _deploy(engine, name, "active", False)
        except FleetError as undo:
            raise FleetError(f"{exc}. Turning it off also failed: {undo}. Run `host-network disable-http3 {name}`") from exc
        raise FleetError(f"{exc}. HTTP/3 is off on this host again") from exc
    engine.events.append({"kind": "http3-enabled", "node": name})
    return {"node": name, "stage": "active", "http3": True}


def disable_http3(engine: Any, name: str, *, say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Stop offering HTTP/3. Visitors that still remember it find UDP 443 closed and use HTTP/2."""
    say = say or engine.say
    state = engine.state()
    node = _node(state, name)
    if not serves_http3(state, node):
        return {"node": name, "stage": stage_of(state, node), "http3": False}
    _require_active(engine, name)
    say(f"{name}: removing HTTP/3; the cells restart")
    _deploy(engine, name, "active", False)
    engine.events.append({"kind": "http3-disabled", "node": name})
    return {"node": name, "stage": "active", "http3": False}


def check(run: Callable[[str], str], node: dict[str, Any], stage: str, http3: bool = False) -> str:
    """For `doctor`: what is wrong with a host's mode, or nothing."""
    try:
        listeners = gateway_listeners(run, node)
        holding = holding_cells(run)
        quic = not http3 or not holding or quic_listening(run)
    except FleetError as exc:
        return str(exc)
    if stage == "active" and listeners:
        return f"the gateway still holds {listeners} listener(s); run `host-network status {node['name']}`"
    if stage == "prepared" and holding:
        return f"{', '.join(holding)} still hold(s) service addresses; run `host-network disable {node['name']}` again"
    if not quic:
        return f"HTTP/3 is on, but nothing listens on UDP 443; run `host-network status {node['name']}`"
    return ""


def status(engine: Any, name: str | None = None) -> list[dict[str, Any]]:
    state = engine.state()
    if name is not None:
        _node(state, name)
    rows = []
    for host in [name] if name else sorted(set(hosts(state)) & set(state["nodes"])):
        node = _node(state, host)
        stage = hosts(state).get(host, {}).get("stage")
        row: dict[str, Any] = {"node": host, "stage": stage, "http3": serves_http3(state, node)}
        if stage:

            def run(command: str, host: str = host) -> str:
                return engine.run_on(host, command)

            try:
                row.update(gateway_listeners=gateway_listeners(run, node), cells=holding_cells(run))
            except FleetError as exc:
                row["error"] = str(exc)
        rows.append(row)
    return rows
