"""The regional cache tier (origin shield): which edge hosts are in it, and what every edge host is given.

It is off until `cache-tier add` names an edge host. That host then belongs to the tier of its region, the `region`
field of the inventory. Every edge host gets the list of all tier hosts and a certificate of one authority for the
tier; only a tier host also gets a listener and a firewall rule that admits the edge hosts of the fleet. Without a tier
host every bundle is rendered exactly as without this module.

The hop between PoPs uses the public addresses of the inventory: it is encrypted, both ends prove a certificate, and
an edge host always has one. No tunnel is made for it, because every PoP can ask every region.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .common import ValidationError, atomic_write
from .peer_cache import CELL, ROLES

MAXIMUM_REGIONS = 32
MAXIMUM_HOSTS_PER_REGION = 8
# The tier listener of cell N is published on this port plus N.
BASE_PORT = 18610
CONTAINER_PORT = 8446
SECRETS, LISTS = "secrets/cache-tier", "generated/cache-tier"
SECRETS_MOUNT, LIST_MOUNT = "/run/cache-tier", "/run/cache-tier-list"


def port(cell: int) -> int:
    return BASE_PORT + cell


def named(state: dict[str, Any]) -> list[str]:
    return list(state.get("features", {}).get("cache_tier", {}).get("hosts", []))


def hosts(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The enabled tier hosts, by name. A drained host leaves the list and comes back with it."""
    return [state["nodes"][name] for name in sorted(named(state)) if state["nodes"].get(name, {}).get("enabled", True) and name in state["nodes"]]


def edges(state: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted((n for n in state["nodes"].values() if n["role"] in ROLES), key=lambda n: n["name"])


def regions(state: dict[str, Any]) -> list[str]:
    return sorted({n["region"] for n in hosts(state)})


def addresses(node: dict[str, Any]) -> list[str]:
    return [node[field] for field in ("public_ipv4", "public_ipv6") if node.get(field)]


def enabled_for(state: dict[str, Any], node: dict[str, Any]) -> bool:
    return node["role"] in ROLES and bool(hosts(state))


def validate(state: dict[str, Any]) -> None:
    """State validation. A state written before the tier existed has no entry: it is off."""
    found = state.get("features", {}).get("cache_tier", {})
    if not isinstance(found, dict) or set(found) - {"hosts"}:
        raise ValidationError("Invalid cache tier settings")
    names = found.get("hosts", [])
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names) or len(names) != len(set(names)):
        raise ValidationError("Invalid cache tier settings")
    count: dict[str, int] = {}
    for name in names:
        node = state.get("nodes", {}).get(name)
        if node is None or node["role"] not in ROLES:
            raise ValidationError(f"{name} is in the cache tier but is not an edge host")
        count[node["region"]] = count.get(node["region"], 0) + 1
    if len(count) > MAXIMUM_REGIONS:
        raise ValidationError(f"The cache tier holds at most {MAXIMUM_REGIONS} regions")
    for region, number in count.items():
        if number > MAXIMUM_HOSTS_PER_REGION:
            raise ValidationError(f"Region {region} has {number} cache tier hosts; the most is {MAXIMUM_HOSTS_PER_REGION}")


def tier_list(state: dict[str, Any], node: dict[str, Any], cell: int) -> dict[str, Any]:
    return {"schema_version": 1, "self": node["name"], "region": node["region"], "regions": {
        region: [{"name": n["name"], "addresses": addresses(n), "port": port(cell)} for n in hosts(state) if n["region"] == region]
        for region in regions(state)}}


def apply_compose(state: dict[str, Any], node: dict[str, Any], compose: dict[str, Any]) -> list[int]:
    """Give every cell of the bundle the tier. Returns the cell numbers that have it."""
    if not enabled_for(state, node):
        return []
    serves = node["name"] in {n["name"] for n in hosts(state)}
    cells = []
    for name, service in compose["services"].items():
        match = CELL.match(name)
        if not match:
            continue
        cell = int(match[1])
        cells.append(cell)
        service["environment"] = {**service.get("environment", {}), "EDGE_CACHE_TIER": "true"}
        service["volumes"] = [*service.get("volumes", []), f"./{SECRETS}/{name}:{SECRETS_MOUNT}:ro", f"./{LISTS}/{name}:{LIST_MOUNT}:ro"]
        if not serves:
            continue
        # The public address may be one the host cannot bind (NAT, a floating address), so the bind addresses are used.
        bind = [node["bind_ipv4"], *([f"[{node.get('bind_ipv6') or '::'}]"] if node.get("public_ipv6") else [])]
        if service.get("network_mode") == "host":
            service["environment"]["EDGE_TIER_LISTEN"] = ",".join(f"{a}:{port(cell)}" for a in bind)
        else:
            service["environment"]["EDGE_TIER_LISTEN"] = f"{CONTAINER_PORT},[::]:{CONTAINER_PORT}"
            service["ports"] = [*service.get("ports", []), *(f"{a}:{port(cell)}:{CONTAINER_PORT}/tcp" for a in bind)]
    return sorted(cells)


def write_files(state: dict[str, Any], node: dict[str, Any], destination: Path, cells: list[int], pki: Any) -> None:
    if not cells:
        return
    # A drained host keeps its certificate: replacing the authority would make every other host redeploy.
    ca, certificate, key = pki.ensure_tier_certificate(node["name"], [n["name"] for n in edges(state)])
    for cell in cells:
        directory = destination / SECRETS / f"cell-0{cell}"
        atomic_write(directory / "ca.crt", ca.read_bytes(), 0o644)
        atomic_write(directory / "node.crt", certificate.read_bytes(), 0o644)
        atomic_write(directory / "node.key", key.read_bytes(), 0o640)
        atomic_write(destination / LISTS / f"cell-0{cell}" / "tier.json", json.dumps(tier_list(state, node, cell), sort_keys=True) + "\n", 0o644)


def firewall_rules(state: dict[str, Any], node: dict[str, Any]) -> list[tuple[str, str]]:
    """(port range, admitted source address): a tier host admits the other edge hosts of the fleet and nothing else."""
    if node["name"] not in {n["name"] for n in hosts(state)}:
        return []
    ports = f"{port(1)}:{port(8)}"
    return [(ports, address) for n in edges(state) if n["name"] != node["name"] for address in addresses(n)]


def change(state: dict[str, Any], name: str, add: bool) -> dict[str, Any]:
    """The candidate state with a host added to, or removed from, the tier of its region."""
    if name not in state["nodes"]:
        raise ValidationError(f"Unknown node: {name}")
    if state["nodes"][name]["role"] not in ROLES:
        raise ValidationError(f"{name} is not an edge host")
    candidate = copy.deepcopy(state)
    chosen = set(named(state)) - {name} | ({name} if add else set())
    candidate.setdefault("features", {})["cache_tier"] = {"hosts": sorted(chosen)}
    validate(candidate)
    return candidate


def status(state: dict[str, Any]) -> dict[str, Any]:
    """The tier of each region, and the regions whose PoPs go straight to the origin."""
    found = {region: [{"node": n["name"], "addresses": addresses(n)} for n in hosts(state) if n["region"] == region] for region in regions(state)}
    without = sorted({n["region"] for n in edges(state)} - set(found))
    return {"enabled": bool(found), "regions": found, "regions_without_tier": without,
            "drained": sorted(set(named(state)) - {n["name"] for n in hosts(state)})}


def environment(state: dict[str, Any]) -> str:
    """The regions a domain can pin, for the control plane."""
    return ",".join(regions(state))
