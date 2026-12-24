"""One cache per PoP: which PoPs run it, and what each of their hosts is given.

It is off until `peer-cache enable` names a PoP, the `pop` field of the inventory. The hosts of an enabled PoP get, per
cell: the list of the PoP's hosts, a certificate of an authority that belongs to this PoP alone, a listener published on
the host's private address, and a firewall rule that admits only the other hosts of the PoP. Every other bundle is
rendered exactly as without this module.

An address the administrator entered wins. A host without one is reached over the private network, when that is on: the
network gives every such pair of hosts a path (`network_pairs`).
"""
from __future__ import annotations

import copy
import ipaddress
import itertools
import json
import re
from pathlib import Path
from typing import Any

from .common import ValidationError, atomic_write

ROLES = frozenset({"edge", "dns-edge"})
MAXIMUM_MEMBERS = 16
CELL = re.compile(r"^cell-0([1-8])$")
# The owner listener of cell N is published on this port plus N.
BASE_PORT = 18600
CONTAINER_PORT = 8445
MOUNT = "/run/peer-cache"
SECRETS = "secrets/peer-cache"


def port(cell: int) -> int:
    return BASE_PORT + cell


def section(state: dict[str, Any]) -> dict[str, Any]:
    found = state.get("features", {}).get("peer_cache", {})
    return {"pops": list(found.get("pops", [])), "addresses": dict(found.get("addresses", {}))}


def pop_of(node: dict[str, Any]) -> str:
    return node.get("pop") or node["name"]


def members(state: dict[str, Any], pop: str) -> list[dict[str, Any]]:
    """The enabled edge hosts of a PoP, by name."""
    return sorted((n for n in state["nodes"].values() if n["role"] in ROLES and n.get("enabled", True) and pop_of(n) == pop),
                  key=lambda n: n["name"])


def addresses(state: dict[str, Any], name: str) -> list[str]:
    """The addresses the administrator entered for a host."""
    entry = section(state)["addresses"].get(name, {})
    return [entry[family] for family in ("ipv4", "ipv6") if entry.get(family)]


def _common_family(first: list[str], second: list[str]) -> bool:
    return bool({ipaddress.ip_address(a).version for a in first} & {ipaddress.ip_address(a).version for a in second})


def needs_path(state: dict[str, Any], a: str, b: str) -> bool:
    """Whether two hosts share a cache and the entered addresses do not already join them."""
    first, second = state["nodes"].get(a), state["nodes"].get(b)
    if a == b or not first or not second:
        return False
    pop = pop_of(first)
    if pop != pop_of(second) or pop not in section(state)["pops"]:
        return False
    hosts = members(state, pop)
    if len(hosts) > MAXIMUM_MEMBERS or not {a, b} <= {n["name"] for n in hosts}:
        return False
    return not _common_family(addresses(state, a), addresses(state, b))


def network_pairs(state: dict[str, Any]) -> list[tuple[str, str]]:
    """The pairs of edge hosts the private network has to join, for the PoPs that share a cache."""
    return [(a["name"], b["name"]) for pop in section(state)["pops"]
            for a, b in itertools.combinations(members(state, pop), 2) if needs_path(state, a["name"], b["name"])]


def dial(state: dict[str, Any], source: str, target: str) -> list[str]:
    """The addresses `source` tries for `target`, in order: the entered ones, and the network's where those are not enough."""
    from . import network  # imports this module

    entered = addresses(state, target)
    given = network.reach(state, source, target) if needs_path(state, source, target) else None
    if not given or given in entered:
        return entered
    # A cell accepts two addresses per host: the first entered one stays ahead of the network's.
    return [*entered[:1], given]


def listening(state: dict[str, Any], name: str) -> list[str]:
    """Every address a host's peer listeners are bound to."""
    found = list(addresses(state, name))
    for peer in members(state, pop_of(state["nodes"][name])):
        if peer["name"] != name:
            found += [a for a in dial(state, peer["name"], name) if a not in found]
    return found


def ready(state: dict[str, Any], pop: str) -> bool:
    """Whether every host of the PoP has an address for every other."""
    names = [n["name"] for n in members(state, pop)]
    return all(dial(state, a, b) for a, b in itertools.permutations(names, 2))


def private_address(value: str, version: int) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise ValidationError(f"Not an IP address: {value}") from exc
    if address.version != version:
        raise ValidationError(f"{value} is not an IPv{version} address")
    if not address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast:
        raise ValidationError(f"{value} is not a private network address; the peer hop never uses a public one")
    return str(address)


def problems(state: dict[str, Any], pop: str) -> list[str]:
    """Why the hosts of a PoP cannot share their caches. Empty when they can."""
    hosts = members(state, pop)
    if len(hosts) < 2:
        return [f"PoP {pop} has {len(hosts)} enabled edge host(s); one cache per PoP needs at least two"]
    if len(hosts) > MAXIMUM_MEMBERS:
        return [f"PoP {pop} has {len(hosts)} edge hosts; a peer list holds at most {MAXIMUM_MEMBERS}"]
    from . import network  # imports this module

    if network.enabled(state):
        return []
    missing = [n["name"] for n in hosts if not addresses(state, n["name"])]
    if missing:
        return [f"No private peer address for {', '.join(missing)}; set it with `peer-cache address`, or turn on the private network"]
    for version in (4, 6):
        if all(any(ipaddress.ip_address(a).version == version for a in addresses(state, n["name"])) for n in hosts):
            return []
    return [f"The hosts of PoP {pop} share no address family: give every one an IPv4 address, or every one an IPv6 address"]


def validate(features: dict[str, Any]) -> None:
    """State validation. A state written before the peer cache existed has no entry: it is off everywhere."""
    found = features.get("peer_cache", {})
    if not isinstance(found, dict) or set(found) - {"pops", "addresses"}:
        raise ValidationError("Invalid peer cache settings")
    pops, entries = found.get("pops", []), found.get("addresses", {})
    if not isinstance(pops, list) or len(pops) != len(set(pops)) or not all(isinstance(p, str) and p for p in pops) or not isinstance(entries, dict):
        raise ValidationError("Invalid peer cache settings")
    seen: set[str] = set()
    for name, entry in entries.items():
        if not isinstance(entry, dict) or not entry or set(entry) - {"ipv4", "ipv6"}:
            raise ValidationError(f"Invalid peer address of {name}")
        for family, value in entry.items():
            address = private_address(value, 4 if family == "ipv4" else 6)
            if address in seen:
                raise ValidationError(f"Duplicate peer address: {address}")
            seen.add(address)


def enabled_for(state: dict[str, Any], node: dict[str, Any]) -> bool:
    """A PoP that no longer qualifies (a host drained out of the plan) renders without the cache, never with a bad list."""
    return (node["role"] in ROLES and node.get("enabled", True) and pop_of(node) in section(state)["pops"]
            and not problems(state, pop_of(node)) and ready(state, pop_of(node)))


def peer_list(state: dict[str, Any], node: dict[str, Any], cell: int) -> dict[str, Any]:
    own = node["name"]
    return {"schema_version": 1, "self": own, "members": [
        {"name": n["name"], "addresses": listening(state, own)[:2] if n["name"] == own else dial(state, own, n["name"]), "port": port(cell)}
        for n in members(state, pop_of(node))]}


def apply_compose(state: dict[str, Any], node: dict[str, Any], compose: dict[str, Any]) -> list[int]:
    """Give every cell of the bundle its peer listener. Returns the cell numbers that have one."""
    if not enabled_for(state, node):
        return []
    cells = []
    for name, service in compose["services"].items():
        match = CELL.match(name)
        if not match:
            continue
        cell = int(match[1])
        cells.append(cell)
        service["environment"] = {**service.get("environment", {}), "EDGE_PEER_CACHE": "true"}
        service["volumes"] = [*service.get("volumes", []), f"./{SECRETS}/{name}:{MOUNT}:ro"]
        own = [f"[{a}]" if ":" in a else a for a in listening(state, node["name"])]
        if service.get("network_mode") == "host":
            # Every cell shares the host's ports here, so each binds its own port on the private addresses only.
            service["environment"]["EDGE_PEER_LISTEN"] = ",".join(f"{a}:{port(cell)}" for a in own)
        else:
            service["ports"] = [*service.get("ports", []), *(f"{a}:{port(cell)}:{CONTAINER_PORT}/tcp" for a in own)]
    return sorted(cells)


def write_files(state: dict[str, Any], node: dict[str, Any], destination: Path, cells: list[int], pki: Any) -> None:
    if not cells:
        return
    pop = pop_of(node)
    ca, certificate, key = pki.ensure_peer_certificate(pop, node["name"], [n["name"] for n in members(state, pop)])
    for cell in cells:
        directory = destination / SECRETS / f"cell-0{cell}"
        atomic_write(directory / "ca.crt", ca.read_bytes(), 0o644)
        atomic_write(directory / "node.crt", certificate.read_bytes(), 0o644)
        atomic_write(directory / "node.key", key.read_bytes(), 0o640)
        atomic_write(directory / "peers.json", json.dumps(peer_list(state, node, cell), sort_keys=True) + "\n", 0o644)


def firewall_rules(state: dict[str, Any], node: dict[str, Any]) -> list[tuple[int, str]]:
    """(port, admitted source address): each peer listener admits the other hosts of the PoP and nothing else."""
    if not enabled_for(state, node):
        return []
    sources = [a for n in members(state, pop_of(node)) if n["name"] != node["name"] for a in dial(state, node["name"], n["name"])]
    return [(port(cell), source) for cell in range(1, 9) for source in sources]


def set_address(state: dict[str, Any], name: str, ipv4: str | None, ipv6: str | None) -> dict[str, Any]:
    """The candidate state with a host's private addresses; neither given removes them."""
    if name not in state["nodes"]:
        raise ValidationError(f"Unknown node: {name}")
    if state["nodes"][name]["role"] not in ROLES:
        raise ValidationError(f"{name} is not an edge host")
    candidate = copy.deepcopy(state)
    found = section(candidate)
    entry = {}
    if ipv4:
        entry["ipv4"] = private_address(ipv4, 4)
    if ipv6:
        entry["ipv6"] = private_address(ipv6, 6)
    if entry:
        found["addresses"][name] = entry
    else:
        found["addresses"].pop(name, None)
    candidate.setdefault("features", {})["peer_cache"] = found
    return candidate


def set_enabled(state: dict[str, Any], pop: str, enabled: bool) -> dict[str, Any]:
    candidate = copy.deepcopy(state)
    found = section(candidate)
    if enabled:
        if not members(candidate, pop):
            raise ValidationError(f"No edge host has the PoP {pop}")
        reasons = problems(candidate, pop)
        if reasons:
            raise ValidationError(reasons[0])
    found["pops"] = sorted(set(found["pops"]) - {pop} | ({pop} if enabled else set()))
    candidate.setdefault("features", {})["peer_cache"] = found
    return candidate


def status(state: dict[str, Any]) -> list[dict[str, Any]]:
    found = section(state)
    names = sorted({pop_of(n) for n in state["nodes"].values() if n["role"] in ROLES})
    rows = []
    for pop in names:
        enabled = pop in found["pops"]
        reasons = problems(state, pop) if enabled else []
        if enabled and not reasons and not ready(state, pop):
            reasons = ["The private network has no path between these hosts yet; `apply-config` sets it up"]
        rows.append({"pop": pop, "enabled": enabled,
                     "hosts": [{"node": n["name"], "addresses": listening(state, n["name"])} for n in members(state, pop)],
                     "problems": reasons})
    return rows
