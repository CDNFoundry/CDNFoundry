"""How nodes reach each other: an entered address, else a proven private path, else a WireGuard tunnel.

Off until `network apply` accepts a plan, and a fleet without it renders as before. This module holds the rules only:
which pairs of nodes talk, which path each pair takes, the tunnel addresses, the peers, and the firewall of the tunnel.
`network_ops` reads the hosts and changes them.

A node that reaches another asks `reach` (one pair) or `group_address` (a cluster whose members advertise one address).
Both return None when the network is off, and the caller then uses the address it used before.
"""
from __future__ import annotations

import ipaddress
import itertools
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import database_cluster, ha, peer_cache
from .common import ValidationError
from .dns_distribution import lightning_enabled
from .host_network import stage_of
from .object_store import NODE_PORTS, S3_PORT, STORE_ROLE, kind as store_kind

PATHS = ("entered", "private", "tunnel")
DEFAULT_RANGE4 = "10.213.0.0/16"
DEFAULT_RANGE6 = "fd4e:c3f1:9a20::/64"
DEFAULT_PORT = 51830
HUB_PORT = 8443
TELEMETRY_PORT = 8444
MIN_MTU, MAX_MTU = 1280, 1420
OVERHEAD = 80  # WireGuard over IPv6, the larger of the two
CARRIER_GRADE = ipaddress.ip_network("100.64.0.0/10")
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7"))
# Why a running service keeps an unencrypted path after encryption is turned on, and how to move it.
HELD_PATHS = {
    "standby": "The databases of the standby know each other by these addresses. Remove the standby and add it again to move it into the tunnel.",
    "database": "The running database cluster knows its members by these addresses. Turn failover off, run `network apply`, and turn it on again to move it into the tunnel.",
}
EDGE_ROLES = ("edge", "dns-edge")
DNS_ROLES = ("dns", "dns-edge")


def section(state: dict[str, Any]) -> dict[str, Any]:
    value = (state.get("features") or {}).get("network")
    return value if isinstance(value, dict) else {}


def enabled(state: dict[str, Any]) -> bool:
    return bool(section(state).get("enabled"))


def settings(state: dict[str, Any]) -> dict[str, Any]:
    current = section(state)
    return {"range4": current.get("range4", DEFAULT_RANGE4), "range6": current.get("range6", DEFAULT_RANGE6), "port": int(current.get("port", DEFAULT_PORT))}


def encryption_choice(state: dict[str, Any]) -> dict[str, bool]:
    """The operator's choice, or nothing. A fleet whose network is older than the choice has none and keeps its paths."""
    current = section(state)
    return {"encrypt": bool(current["encrypt"])} if "encrypt" in current else {}


def encrypts(state: dict[str, Any]) -> bool:
    """Whether database, cache, and application traffic between hosts must travel in a WireGuard tunnel."""
    return bool(encryption_choice(state).get("encrypt"))


def pair(a: str, b: str) -> str:
    return "|".join(sorted((a, b)))


def validate_settings(range4: str, range6: str, port: int) -> None:
    for value, version, smallest in ((range4, 4, 24), (range6, 6, 112)):
        try:
            network = ipaddress.ip_network(value)
        except ValueError as exc:
            raise ValidationError(f"Invalid tunnel range: {value!r}") from exc
        if network.version != version or network.prefixlen > smallest or not any(network.subnet_of(p) for p in PRIVATE_NETWORKS if p.version == version):
            raise ValidationError(f"The IPv{version} tunnel range {value} must be a private range of at least /{smallest}")
    if not 1024 <= port <= 65500:
        raise ValidationError("The tunnel port must be between 1024 and 65500")


def validate(state: dict[str, Any]) -> None:
    current = section(state)
    if not current:
        return
    if not isinstance(current.get("enabled", False), bool) or not isinstance(current.get("encrypt", False), bool):
        raise ValidationError("Invalid private network settings")
    validate_settings(**settings(state))
    for name, link in current.get("links", {}).items():
        if link.get("path") not in PATHS or set(link.get("addresses", {})) != set(name.split("|")):
            raise ValidationError(f"Invalid private network link: {name}")
    indexes = [node["index"] for node in current.get("nodes", {}).values()]
    if len(indexes) != len(set(indexes)):
        raise ValidationError("Two nodes have the same tunnel address")


# -- which nodes talk ----------------------------------------------------------------------------------------
@dataclass
class Want:
    """One pair of nodes that must reach each other: what each accepts from the other, and the clusters it belongs to."""

    accepts: dict[str, set[tuple[int, str]]] = field(default_factory=dict)
    groups: set[str] = field(default_factory=set)
    plain: bool = False  # carries database, cache, queue, or application data that the services themselves do not encrypt


def _enabled_nodes(state: dict[str, Any], *roles: str) -> list[dict[str, Any]]:
    return [node for _, node in sorted(state["nodes"].items()) if node.get("enabled", True) and (not roles or node["role"] in roles)]


def monitoring_host(state: dict[str, Any]) -> str | None:
    feature = state["features"]["monitoring"]
    if feature["mode"] == "disabled":
        return None
    if feature["mode"] == "dedicated":
        return feature.get("host") if feature.get("host") in state["nodes"] else None
    return ha.telemetry_owner(state) or next((n["name"] for n in _enabled_nodes(state, "control")), None)


def hubs_for(state: dict[str, Any], node: dict[str, Any]) -> list[dict[str, Any]]:
    """The hubs an edge host tries before the control region: the enrolled, serving hubs of its region first, then the others, at most two."""
    if node["role"] not in EDGE_ROLES:
        return []
    hubs = [n for n in state["nodes"].values() if n["role"] == "hub" and n.get("enabled", True) and not n.get("draining") and n.get("extra_env", {}).get("EDGE_ID")]
    return sorted(hubs, key=lambda hub: (hub["region"] != node["region"], hub["name"]))[:2]


def monitoring_peers(state: dict[str, Any]) -> set[str]:
    """The monitoring host and the members of the monitoring cluster, when there is one. Each is known by one address."""
    from . import monitoring_cluster

    if not monitoring_cluster.enabled(state):
        return set()
    names = {name for service in monitoring_cluster.SERVICES for name in monitoring_cluster.members(state, service)}
    host = monitoring_cluster.monitoring_host(state)
    return {name for name in {*names, host} if name in state["nodes"]}


def wanted(state: dict[str, Any]) -> dict[str, Want]:
    """Every pair that needs a path, from the roles and features of the inventory."""
    wants: dict[str, Want] = {}

    def need(source: str, target: str, ports: Iterable[tuple[int, str]] = (), group: str = "", plain: bool = False) -> None:
        if source == target:
            return
        want = wants.setdefault(pair(source, target), Want())
        want.accepts.setdefault(source, set())
        want.accepts.setdefault(target, set()).update(ports)
        if group:
            want.groups.add(group)
        want.plain = want.plain or plain

    def tcp(*ports: int) -> list[tuple[int, str]]:
        return [(port, "tcp") for port in ports]

    nodes = _enabled_nodes(state)
    controls = [n["name"] for n in nodes if n["role"] == "control"]
    if ha.enabled(state):
        for source, target in itertools.permutations(controls, 2):
            need(source, target, tcp(ha.CONTROL_DB_PORT, ha.PDNS_DB_PORT, ha.VALKEY_PORT), plain=True)
    from . import application  # application asks this module for addresses

    for node in application.nodes(state):
        for control in controls:
            need(control, node["name"], tcp(application.WEB_PORT), plain=True)
            need(node["name"], control, tcp(*(published for published, _ in application.LISTENERS.values())), plain=True)
    # A replacement member is in the plan disabled, and needs its path before it is switched in.
    members = [name for name, node in sorted(state["nodes"].items()) if node["role"] == database_cluster.ROLE]
    if members:
        for source, target in itertools.permutations([*controls, *members], 2):
            need(source, target, tcp(*database_cluster.CLUSTER_PORTS), group="database", plain=True)
    if store_kind(state) == "distributed" and state["features"]["object_store"].get("network"):
        stores = [n["name"] for n in nodes if n["role"] == STORE_ROLE]
        for source, target in itertools.permutations(stores, 2):
            need(source, target, NODE_PORTS, group="object-store")
        for store in stores:
            for control in controls:
                need(control, store, NODE_PORTS, group="object-store")
            if lightning_enabled(state):
                for node in (n for n in nodes if n["role"] in DNS_ROLES):
                    need(node["name"], store, tcp(S3_PORT), group="object-store")
    from . import clickhouse_cluster, hub_telemetry  # both ask this module for addresses

    # Each host maps a ClickHouse or Keeper name to its own path, so these pairs need no shared address.
    for name in clickhouse_cluster.member_names(state):
        for port, sources in clickhouse_cluster.listeners(state, name, monitoring_host(state)):
            for source in sources:
                need(source, name, tcp(port), plain=True)
    if hub_telemetry.present(state):
        for node in (n for n in nodes if n["role"] in hub_telemetry.SENDER_ROLES):
            for hub in hub_telemetry.hubs_for(state, node):
                need(node["name"], hub["name"], tcp(*hub_telemetry.PORTS.values()))
    for usage in (n["name"] for n in nodes if n["role"] == "usage"):
        for reader in [*controls, *([monitoring_host(state)] if monitoring_host(state) else [])]:
            need(reader, usage, tcp(5432))
    from . import monitoring_cluster  # asks this module for member addresses

    monitor = monitoring_host(state)
    watchers = [n["name"] for n in nodes if n["role"] == "control" and ha.is_watcher(state, n)]
    members = monitoring_peers(state)
    for name in sorted(members):
        for (_, port, protocol), sources in monitoring_cluster.published(state, name).items():
            for source in sources:
                need(source, name, [(port, protocol)], group="monitoring")
    logs = state["features"]["logs"]
    log_host = logs.get("host") if logs.get("mode") == "centralized" else None
    for node in nodes:
        ports = tcp(9100)
        if node["role"] in EDGE_ROLES:
            ports += tcp(9105, 9598)
        if node["role"] in DNS_ROLES:
            ports += tcp(8083, 9598) + (tcp(8500) if lightning_enabled(state) else [])
        if log_host:
            ports += tcp(9599)
        scrapers = [monitor] if monitor else []
        if monitoring_cluster.enabled(state):
            region = monitoring_cluster.scraped_by_region(state, node)
            scrapers = monitoring_cluster.regions(state)[region] if region else monitoring_cluster.centrals(state)
        for scraper in [*scrapers, *watchers]:
            need(scraper, node["name"], ports, group="monitoring" if scraper in members and node["name"] in members else "")
        for target in {monitor, log_host} - {None}:
            need(node["name"], str(target), tcp(TELEMETRY_PORT))
        for hub in hubs_for(state, node):
            need(node["name"], hub["name"], tcp(HUB_PORT))
    peer_ports = tcp(*(peer_cache.port(cell) for cell in range(1, 9)))
    for a, b in peer_cache.network_pairs(state):
        need(a, b, peer_ports, group="peer-cache")
        need(b, a, peer_ports, group="peer-cache")
    return {name: wants[name] for name in sorted(wants) if all(part in state["nodes"] for part in name.split("|"))}


def pending(state: dict[str, Any]) -> list[str]:
    """Why the recorded network no longer matches the inventory: a new pair, a pair that is gone, or a changed public address."""
    if not enabled(state):
        return []
    links, wants = section(state).get("links", {}), wanted(state)
    reasons = [f"{name} has no path yet" for name in wants if name not in links]
    reasons += [f"{name} no longer talks" for name in links if name not in wants]
    # A pair that already had a path gets the peer ports of a shared cache only when its path is applied again.
    reasons += [f"{name} shares a cache differently" for name, want in wants.items()
                if name in links and ("peer-cache" in want.groups) != ("peer-cache" in links[name].get("groups", []))]
    for name, entry in section(state).get("nodes", {}).items():
        node = state["nodes"].get(name)
        if node and entry.get("public") and entry["public"] != public_addresses(node):
            reasons.append(f"the public address of {name} changed")
    return reasons


# -- the address a node uses ---------------------------------------------------------------------------------
def reach(state: dict[str, Any], source: str, target: str) -> str | None:
    """The address `source` uses to reach `target`, or None when the network gives none."""
    if not enabled(state):
        return None
    link = section(state).get("links", {}).get(pair(source, target))
    return link["addresses"].get(target) if link else None


def group_address(state: dict[str, Any], name: str, group: str) -> str | None:
    """The one address every member of a cluster uses for this node."""
    if not enabled(state):
        return None
    for link_name, link in sorted(section(state).get("links", {}).items()):
        if group in link.get("groups", []) and name in link["addresses"]:
            return str(link["addresses"][name])
    return None


def store_address(state: dict[str, Any], node: dict[str, Any]) -> str:
    """The address an object-store node is known by. A cluster formed on the network uses it; every other keeps the public address."""
    if state["features"].get("object_store", {}).get("network"):
        return group_address(state, node["name"], "object-store") or str(node["public_ipv4"])
    return str(node["public_ipv4"])


def addresses_of(state: dict[str, Any], name: str) -> list[str]:
    """Every address other nodes use for this node on the network: certificates and allowlists name them."""
    if not enabled(state):
        return []
    return sorted({link["addresses"][name] for link in section(state).get("links", {}).values() if name in link["addresses"]})


def private_firewall(state: dict[str, Any], node: dict[str, Any]) -> list[tuple[int, str, str]]:
    """(port, protocol, source) a node admits over a private or entered path. The tunnel has its own rules."""
    if not enabled(state):
        return []
    links, wants, rules = section(state).get("links", {}), wanted(state), set()
    for name, want in wants.items():
        link = links.get(name)
        if not link or link["path"] == "tunnel" or node["name"] not in want.accepts:
            continue
        other = next(part for part in name.split("|") if part != node["name"])
        rules.update((port, proto, link["addresses"][other]) for port, proto in want.accepts[node["name"]])
    return sorted(rules)


# -- choosing paths ------------------------------------------------------------------------------------------
def is_private(value: str) -> bool:
    address = ipaddress.ip_address(value)
    return any(address.version == network.version and address in network for network in PRIVATE_NETWORKS)


def public_addresses(node: dict[str, Any]) -> list[str]:
    return [a for a in (node.get("public_ipv4"), node.get("public_ipv6")) if a]


def endpoint_family(listener: dict[str, Any], dialer: dict[str, Any]) -> list[int]:
    """The IP versions over which `dialer` can dial `listener`, IPv4 first."""
    families = []
    for version, key in ((4, "public_ipv4"), (6, "public_ipv6")):
        value = listener.get(key)
        if value and not is_private(value) and (version == 4 or dialer.get(key)):
            families.append(version)
    return families


def entered(state: dict[str, Any], name: str, other: str) -> str:
    """The address the administrator entered for `name` on the link to `other`, or ''. An address from the tunnel range was never entered."""
    node, peer = state["nodes"].get(name, {}), state["nodes"].get(other, {})
    value = ""
    # One side of a shared cache has an entered address and the other none: the path is proven over the entered one.
    shared = peer_cache.addresses(state, name) if peer_cache.needs_path(state, name, other) and not peer_cache.addresses(state, other) else []
    if shared:
        value = shared[0]
    elif node.get("role") == "control" and peer.get("role") == "control":
        value = ha.replication_address(state, name)
    elif {node.get("role"), peer.get("role")} & {"application", "database", "clickhouse", "clickhouse-keeper"} or {name, other} <= monitoring_peers(state):
        value = str(node.get("private_address") or "")
    if value and ipaddress.ip_address(value) in ipaddress.ip_network(settings(state)["range4"]):
        return ""
    return value


def candidates(facts: dict[str, Any]) -> list[tuple[str, bool]]:
    """(address, from a hand-made tunnel) of the private addresses a host holds itself. Container bridges and our tunnel are left out."""
    found: list[tuple[str, bool]] = []
    for item in facts.get("addresses", []):
        interface = item["interface"]
        if interface.startswith(("docker", "br-", "veth")) or item.get("ours") or not is_private(item["address"]):
            continue
        found.append((item["address"], item.get("kind") == "wireguard"))
    return sorted(set(found), key=lambda c: (ipaddress.ip_address(c[0]).version, int(ipaddress.ip_address(c[0]))))[:6]


def overlap(state: dict[str, Any], facts: dict[str, dict[str, Any]]) -> list[str]:
    """Where the tunnel ranges collide with an address or route a host already has."""
    ranges = [ipaddress.ip_network(settings(state)[key]) for key in ("range4", "range6")]
    found: list[str] = []
    for name, host in sorted(facts.items()):
        used = [f"{item['address']}/{item['prefix']}" for item in host.get("addresses", []) if not item.get("ours")] + host.get("routes", [])
        for value in used:
            network = ipaddress.ip_network(value, strict=False)
            if network.prefixlen and any(network.version == r.version and network.overlaps(r) for r in ranges):
                found.append(f"{name} already uses {network}")
    return sorted(set(found))


@dataclass
class Plan:
    links: dict[str, dict[str, Any]] = field(default_factory=dict)
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    next_index: int = 1
    refusals: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def describe(self) -> list[str]:
        if self.refusals:
            return ["Refused:", *(f"  {r}" for r in self.refusals)]
        if not self.links:
            return ["No two nodes need a path."]
        lines = ["Path of every pair of nodes that talk:"]
        for name, link in sorted(self.links.items()):
            a, b = name.split("|")
            lines.append(f"  {a} <-> {b}: {link['path']}" + (f" over IPv{link['family']}" if link["path"] == "tunnel" else "")
                         + f" ({a} {link['addresses'][a]}, {b} {link['addresses'][b]})"
                         + (", not encrypted" if link.get("encrypted") is False else ""))
        tunnelled = sorted({part for name, link in self.links.items() if link["path"] == "tunnel" for part in name.split("|")})
        if tunnelled:
            lines.append(f"WireGuard is installed or kept on: {', '.join(tunnelled)}.")
            lines += [f"  {n}: interface {self.nodes[n]['interface']}, UDP {self.nodes[n]['port']}, open to its peers only; MTU {self.nodes[n]['mtu']}" for n in tunnelled]
        return lines + self.notes


def tunnel_address(state: dict[str, Any], index: int, version: int = 4) -> str:
    network = ipaddress.ip_network(settings(state)["range4" if version == 4 else "range6"])
    return str(network.network_address + index)


def assign(state: dict[str, Any], names: Iterable[str], facts: dict[str, dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], int]:
    """An index (the tunnel address), an interface, and a port for every node. A node keeps them for life; a freed index is not used again."""
    current = section(state)
    nodes = {name: dict(entry) for name, entry in current.get("nodes", {}).items()}
    index = int(current.get("next_index", 1))
    size = min(ipaddress.ip_network(settings(state)[key]).num_addresses for key in ("range4", "range6"))
    for name in sorted(set(names)):
        host = facts.get(name, {})
        if name not in nodes:
            if index >= size - 1:
                raise ValidationError("The tunnel range is used up. Choose a larger range.")
            others = {n: w for n, w in host.get("wireguard", {}).items() if not w.get("ours")}
            interface = next(f"cdnf{n}" for n in itertools.count() if f"cdnf{n}" not in others)
            busy = set(host.get("udp_ports", [])) | {w.get("port") for w in others.values()}
            port = next(p for p in itertools.count(settings(state)["port"]) if p not in busy and p != settings(state)["port"] + 1)
            nodes[name] = {"index": index, "interface": interface, "port": port, "public_key": ""}
            index += 1
        nodes[name]["address4"] = tunnel_address(state, nodes[name]["index"])
        nodes[name]["address6"] = tunnel_address(state, nodes[name]["index"], 6)
        nodes[name]["public"] = public_addresses(state["nodes"][name])
    return {name: entry for name, entry in nodes.items() if name in state["nodes"]}, index


def _running_path(state: dict[str, Any], name: str, want: Want) -> str:
    """"tunnel" or "other" when a running service already depends on the address of this path, else "".

    The replicas of a standby and the members of a running database cluster know each other by address, so neither changes its
    path while it runs.
    """
    a, b = name.split("|")
    if state["nodes"][a]["role"] == state["nodes"][b]["role"] == "control" and ha.enabled(state):
        values = [ha.replication_address(state, node) for node in (a, b)]
        if all(values):
            inside = all(ipaddress.ip_address(v) in ipaddress.ip_network(settings(state)["range4"]) for v in values)
            return "tunnel" if inside else "other"
    if "database" in want.groups and database_cluster.active(state):
        links = [link for link in section(state).get("links", {}).values() if "database" in link.get("groups", [])]
        return "tunnel" if links and all(link["path"] == "tunnel" for link in links) else "other"
    return ""


def unencrypted(state: dict[str, Any]) -> dict[str, str]:
    """The pairs whose database, cache, or application traffic Fleet does not know to be encrypted, and the service that holds each path in place."""
    links = section(state).get("links", {}) if enabled(state) else {}
    found = {}
    for name, want in wanted(state).items():
        link = links.get(name, {})
        if want.plain and link.get("path") != "tunnel" and not link.get("encrypted"):
            held = _running_path(state, name, want)
            found[name] = ("database" if "database" in want.groups else "standby") if held == "other" else ""
    return found


def choose(state: dict[str, Any], facts: dict[str, dict[str, Any]], proofs: dict[str, tuple[str, str, bool]]) -> Plan:
    """The path of every wanted pair.

    `proofs` holds, per pair, the addresses of the two names in order over which each host answered the other, and
    whether they are on a hand-made tunnel. A pair without an entry has no proven private path.
    """
    plan = Plan()
    wants = wanted(state)
    plan.refusals += [f"{reason}. Choose another range with --range4 or --range6." for reason in overlap(state, facts)]
    hand_made = {(name, item["address"]) for name, host in facts.items() for item in host.get("addresses", [])
                 if item.get("kind") == "wireguard" and not item.get("ours")}
    for name, want in wants.items():
        a, b = name.split("|")
        running = _running_path(state, name, want)
        given = {node: entered(state, node, other) for node, other in ((a, b), (b, a))}
        if all(given.values()):
            link = {"path": "entered", "addresses": given}
        elif name in proofs:
            first, second, manual = proofs[name]
            link = {"path": "entered" if manual else "private", "addresses": {a: first, b: second}}
        else:
            link = {"path": "tunnel", "addresses": {}}
        safe = link["path"] == "tunnel" or all(item in hand_made for item in link["addresses"].items())
        if running == "tunnel" or (want.plain and not safe and encrypts(state) and not running):
            link, safe = {"path": "tunnel", "addresses": {}}, True
        if want.plain:
            link["encrypted"] = safe
        link["groups"] = sorted(want.groups)
        plan.links[name] = link
    _settle_groups(state, plan)
    if encrypts(state):
        held = {service: sorted(name.replace("|", " <-> ") for name, link in plan.links.items() if link.get("encrypted") is False
                                and ("database" in link["groups"]) == (service == "database")) for service in ("standby", "database")}
        plan.notes += [f"Not encrypted: {', '.join(held[service])}. {HELD_PATHS[service]}" for service in held if held[service]]
    plan.nodes, plan.next_index = assign(state, {part for name in wants for part in name.split("|")}, facts)
    for name, link in plan.links.items():
        if link["path"] != "tunnel":
            continue
        a, b = name.split("|")
        first, second = state["nodes"][a], state["nodes"][b]
        families = sorted(set(endpoint_family(first, second)) | set(endpoint_family(second, first)))
        if not families:
            plan.refusals.append(f"{a} and {b} have no private path, and neither has a public address the other can reach. "
                                 "Two hosts behind one NAT need a private network between them; otherwise give one of them a public address.")
            continue
        previous = section(state).get("links", {}).get(name, {}).get("family")
        link["family"] = previous if previous in families else families[0]
        link["families"] = families
        link["addresses"] = {a: plan.nodes[a]["address4"], b: plan.nodes[b]["address4"]}
    for name, entry in plan.nodes.items():
        peers = [other for key, link in plan.links.items() if link["path"] == "tunnel" and name in key.split("|") for other in key.split("|")]
        sizes = [facts[n]["mtu"] for n in {name, *peers} if facts.get(n, {}).get("mtu")]
        entry["mtu"] = max(MIN_MTU, min(MAX_MTU, min(sizes) - OVERHEAD)) if sizes else MAX_MTU
    return plan


def _settle_groups(state: dict[str, Any], plan: Plan) -> None:
    """A cluster member advertises one address. When the pairs of a cluster disagree, the whole cluster uses the tunnel."""
    for group in ("database", "object-store", "monitoring"):
        members = {name: link for name, link in plan.links.items() if group in link["groups"]}
        seen: dict[str, set[str]] = {}
        for name, link in members.items():
            for node, address in link["addresses"].items():
                seen.setdefault(node, set()).add(address)
        if not members or (all(link["path"] != "tunnel" for link in members.values()) and all(len(v) == 1 for v in seen.values())):
            continue
        if group == "database" and database_cluster.active(state):
            fixed = [n for n in sorted(seen) if state["nodes"][n].get("private_address")]
            if fixed:
                plan.refusals.append(f"The database cluster runs on the entered addresses of {', '.join(fixed)}, and not every member reaches every other over them. "
                                     "Give the new member a private address on that network.")
                continue
        for link in members.values():
            link["path"], link["addresses"] = "tunnel", {}
            if "encrypted" in link:
                link["encrypted"] = True


# -- the tunnel's firewall -----------------------------------------------------------------------------------
def peers_of(state: dict[str, Any], links: dict[str, dict[str, Any]], nodes: dict[str, dict[str, Any]], name: str) -> list[dict[str, Any]]:
    """The tunnel peers of one node: single addresses, where to dial each, and what each may reach here."""
    wants = wanted(state)
    peers = []
    for key, link in sorted(links.items()):
        parts = key.split("|")
        if link["path"] != "tunnel" or name not in parts:
            continue
        other = parts[1] if parts[0] == name else parts[0]
        if other not in state["nodes"] or other not in nodes:
            continue
        node, entry = state["nodes"][other], nodes[other]
        endpoint = None
        family = link.get("family", 4)
        value = node.get("public_ipv4" if family == 4 else "public_ipv6")
        if value and not is_private(value):
            endpoint = f"[{value}]:{entry['port']}" if family == 6 else f"{value}:{entry['port']}"
        peers.append({"name": other, "key": entry["public_key"], "address4": entry["address4"], "address6": entry["address6"],
                      "endpoint": endpoint, "sources": public_addresses(node), "accept": sorted(wants[key].accepts.get(name, set())) if key in wants else []})
    return peers


def rules_script(interface: str, port: int, probe_port: int, address4: str, address6: str, peers: list[dict[str, Any]], connection_limit: int = 0) -> str:
    """A default-deny filter for the tunnel interface: each peer reaches the ports its roles need, on this node's tunnel address only.

    It judges both the host input path and the path Docker forwards to published ports, keeps the UDP port for the peers'
    public addresses, and refuses the tunnel addresses on any other interface.
    """
    lines = []
    for version, tool, local, icmp in ((4, "iptables", address4, "icmp"), (6, "ip6tables", address6, "ipv6-icmp")):
        inbound, forward = [], []
        for chain in (inbound, forward):
            chain.append(f'-i {interface} -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT')
        inbound.append(f"-i {interface} -p {icmp} -j ACCEPT")
        for peer in peers:
            source = peer["address4" if version == 4 else "address6"]
            inbound.append(f"-i {interface} -s {source} -p tcp --dport {probe_port} -j ACCEPT")
            for number, proto in peer["accept"]:
                inbound.append(f"-i {interface} -s {source} -p {proto} --dport {number} -j ACCEPT")
                forward.append(f"-i {interface} -s {source} -p {proto} -m conntrack --ctorigdstport {number} --ctorigdst {local} --ctdir ORIGINAL -j ACCEPT")
        inbound.append(f"-i {interface} -j DROP")
        forward.append(f"-i {interface} -j DROP")
        for peer in peers:
            for value in peer["sources"]:
                if ipaddress.ip_address(value).version == version:
                    inbound.append(f"-p udp --dport {port} -s {value} -j ACCEPT")
        inbound.append(f"-p udp --dport {port} -j DROP")
        for chain in (inbound, forward):
            chain += ["-i lo -j RETURN", "-i docker0 -j RETURN", "-i br-+ -j RETURN"]
        inbound.append(f"-d {local} -j DROP")
        forward.append(f"-m conntrack --ctorigdst {local} --ctdir ORIGINAL -j DROP")
        lines.append(f"""apply {tool} INPUT CDNF-NET-INPUT <<'RULES'
{chr(10).join(inbound)}
RULES
parent=FORWARD
{tool} -w -L DOCKER-USER >/dev/null 2>&1 || {tool} -w -N DOCKER-USER 2>/dev/null || true
{tool} -w -L DOCKER-USER >/dev/null 2>&1 && parent=DOCKER-USER
apply {tool} "$parent" CDNF-NET-FORWARD <<'RULES'
{chr(10).join(forward)}
RULES
# Containers negotiate for their own link; clamp so their segments fit the tunnel.
for direction in -i -o; do
    {tool} -w -t mangle -C FORWARD "$direction" {interface} -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null \\
        || {tool} -w -t mangle -A FORWARD "$direction" {interface} -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null || true
done""")
    return """#!/bin/sh
# Generated by the Fleet tool. Do not edit.
set -eu
# Each chain has two slots. A run fills the idle one, points the parent at it, and then retires the other, so the
# filter is never empty and never half built.
apply() {
    tool="$1"; parent="$2"; base="$3"
    command -v "$tool" >/dev/null 2>&1 || return 0
    new="$base-A"; old="$base-B"
    if "$tool" -w -C "$parent" -j "$base-A" 2>/dev/null; then new="$base-B"; old="$base-A"; fi
    "$tool" -w -N "$new" 2>/dev/null || "$tool" -w -F "$new"
    while read -r rule; do "$tool" -w -A "$new" $rule; done
    "$tool" -w -A "$new" -j RETURN
    "$tool" -w -I "$parent" 1 -j "$new"
    while "$tool" -w -D "$parent" -j "$old" 2>/dev/null; do :; done
    "$tool" -w -F "$old" 2>/dev/null && "$tool" -w -X "$old" 2>/dev/null || true
}
""" + "\n".join(lines) + "\n"


def host_config(state: dict[str, Any], links: dict[str, dict[str, Any]], nodes: dict[str, dict[str, Any]], name: str,
                keep: Iterable[dict[str, Any]] = ()) -> dict[str, Any]:
    """Everything one host needs to bring its tunnel up. It holds public keys only.

    `keep` are peers of the earlier configuration that stay until the change is finished.
    """
    entry = nodes[name]
    peers = peers_of(state, links, nodes, name)
    peers += [peer for peer in keep if peer["name"] not in {p["name"] for p in peers}]
    rules = rules_script(entry["interface"], entry["port"], settings(state)["port"] + 1, entry["address4"], entry["address6"], peers)
    return {"interface": entry["interface"], "port": entry["port"], "mtu": entry["mtu"], "address4": entry["address4"], "address6": entry["address6"],
            "peers": peers, "rules": rules}
