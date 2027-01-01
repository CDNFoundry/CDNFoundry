"""The key exchange of TLS connections: where the post-quantum hybrid one is offered beside the classic ones.

`auto`, the default, offers both, so a peer that only knows the classic ones still connects. `classic` stops offering the
hybrid one. The choice is made per direction for the whole fleet, and a host may differ. With `auto` everywhere, no
service is given anything.
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from .common import ValidationError, atomic_write

DIRECTIONS = {
    "visitors": "Visitors to the edges",
    "origins": "Edges to the origins",
    "internal": "Between edges, hubs and the control plane",
    "panels": "Panels, API, Grafana and log delivery",
}
AUTO, CLASSIC, INHERIT = "auto", "classic", "inherit"
CELLS = tuple(f"cell-0{n}" for n in range(1, 9))
# The variable of a direction, and the services that read it.
VARIABLES = {
    "visitors": ("EDGE_TLS_VISITORS", CELLS),
    "origins": ("EDGE_TLS_ORIGINS", (*CELLS, "edge-agent", "origin-probe")),
    "internal": ("EDGE_TLS_INTERNAL", (*CELLS, "edge-agent", "dns-agent", "hub")),
}
# The image holds a second configuration of the edge API that differs in this alone.
EDGE_CONTROL_COMMAND = ["nginx", "-c", "/etc/nginx/cdnf/classic.conf", "-g", "daemon off;"]
GATEWAYS = ("caddy", "telemetry-gateway")
GATEWAY_FILE = Path("generated/allowlists/key-exchange.caddy")
CADDY_CURVES = "tls {\n\tcurves x25519 secp256r1 secp384r1\n}\n"


def section(state: dict[str, Any]) -> dict[str, Any]:
    found = state.get("features", {}).get("key_exchange", {})
    return {"fleet": dict(found.get("fleet", {})), "nodes": {name: dict(entry) for name, entry in found.get("nodes", {}).items()}}


def setting(state: dict[str, Any], name: str, direction: str) -> str:
    """What a host uses: its own choice, then the fleet's."""
    found = section(state)
    return found["nodes"].get(name, {}).get(direction) or found["fleet"].get(direction, AUTO)


def classic(state: dict[str, Any], name: str, direction: str) -> bool:
    return setting(state, name, direction) == CLASSIC


def validate(state: dict[str, Any]) -> None:
    """State validation. A state written before this setting existed has no entry: `auto` everywhere."""
    found = state.get("features", {}).get("key_exchange", {})
    if not isinstance(found, dict) or set(found) - {"fleet", "nodes"} or not isinstance(found.get("nodes", {}), dict):
        raise ValidationError("Invalid key exchange settings")
    for entry in (found.get("fleet", {}), *found.get("nodes", {}).values()):
        if not isinstance(entry, dict) or set(entry) - set(DIRECTIONS) or not set(entry.values()) <= {AUTO, CLASSIC}:
            raise ValidationError("Invalid key exchange settings")
    for name in found.get("nodes", {}):
        if name not in state.get("nodes", {}):
            raise ValidationError(f"The key exchange settings name an unknown node: {name}")


def change(state: dict[str, Any], direction: str, value: str, node: str | None = None) -> dict[str, Any]:
    """The candidate state with one direction changed, for the fleet or for one host."""
    if direction not in DIRECTIONS:
        raise ValidationError(f"Unknown direction: {direction}. Choose one of {', '.join(DIRECTIONS)}")
    if value not in {AUTO, CLASSIC, INHERIT}:
        raise ValidationError(f"Unknown value: {value}. Choose {AUTO} or {CLASSIC}")
    if node is None and value == INHERIT:
        raise ValidationError(f"`{INHERIT}` is for one host: it removes the host's own choice. Name it with --node")
    if node is not None and node not in state["nodes"]:
        raise ValidationError(f"Unknown node: {node}")
    candidate = copy.deepcopy(state)
    found = section(candidate)
    entry = found["fleet"] if node is None else found["nodes"].setdefault(node, {})
    # The fleet's default is `auto`; a host stores it, because its fleet may say `classic`.
    if value == INHERIT or (node is None and value == AUTO):
        entry.pop(direction, None)
    else:
        entry[direction] = value
    found["nodes"] = {name: choices for name, choices in found["nodes"].items() if choices}
    candidate.setdefault("features", {})["key_exchange"] = {key: choices for key, choices in found.items() if choices}
    return candidate


def status(state: dict[str, Any]) -> list[dict[str, Any]]:
    found = section(state)
    return [{"direction": direction, "covers": covers, "fleet": found["fleet"].get(direction, AUTO),
             "hosts_that_differ": {name: entry[direction] for name, entry in sorted(found["nodes"].items()) if direction in entry}}
            for direction, covers in DIRECTIONS.items()]


def gateway_curves(state: dict[str, Any], name: str) -> str:
    return CADDY_CURVES if classic(state, name, "panels") else ""


def apply_compose(state: dict[str, Any], node: dict[str, Any], compose: dict[str, Any]) -> None:
    services = compose["services"]
    for direction, (variable, readers) in VARIABLES.items():
        if not classic(state, node["name"], direction):
            continue
        for name in readers:
            if name in services:
                services[name]["environment"] = {**services[name].get("environment", {}), variable: CLASSIC}
    if classic(state, node["name"], "internal") and "edge-control" in services:
        services["edge-control"]["command"] = list(EDGE_CONTROL_COMMAND)


def write_files(state: dict[str, Any], node: dict[str, Any], services: dict[str, Any], destination: Path) -> None:
    """The gateways read this file again on a reload. It is always there, so turning `classic` off leaves no old one behind."""
    if set(GATEWAYS) & set(services):
        atomic_write(destination / GATEWAY_FILE, gateway_curves(state, node["name"]) or "# auto: the gateway offers the hybrid key exchange beside the classic ones.\n", 0o644)
