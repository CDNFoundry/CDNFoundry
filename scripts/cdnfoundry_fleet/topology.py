"""Review of the fleet design: which rules the inventory breaks, and the change that fixes each one.

Pure functions. They take the Fleet state, the hardware Fleet last read, and the nameserver addresses the control plane
lists, and return findings. They read nothing from a host, change nothing, and never call the control plane. The CLI
(`topology review`) and the Fleet web Topology page show the same result.

Every threshold below comes from a page of the documentation or from the code that enforces it:

- two DNS nodes, and ns1 and ns2 in different locations: Plan nameservers and DNS nodes (`MINIMUM_DNS_NODES` in `node_lifecycle`);
- two hubs per region that has PoPs: Run a regional hub;
- three object-store nodes: The object store (`MINIMUM_NODES` in `object_store`);
- two PoPs, each in its own location, and the monitoring host off the edge: Production reference architectures, "Place each role";
- a control standby in another failure domain: Control-plane high availability;
- CPU and memory per role: the "Minimum to start" column of Hardware requirements.

A rule that needs a number none of those define is not in this module.
"""
from __future__ import annotations

import re
import shlex
from typing import Any

from . import clickhouse_cluster, database_cluster, ha, host_network, monitoring_cluster, network, octane, packet_filter, peer_cache
from .management import nameserver_holders, shared_addresses
from .node_lifecycle import DNS_ROLES, EDGE_ROLES, MINIMUM_DNS_NODES
from .object_store import MINIMUM_NODES as MINIMUM_OBJECT_STORE_NODES, kind as object_store_kind, store_nodes

# The minimum to start (lab or test), from docs/operations/hardware-requirements.md: role -> (vCPU, GB of RAM).
# The hub, object-store, and usage rows are estimates from their container limits; every role has a row.
HARDWARE_MINIMUMS = {
    "control": (4, 8), "monitoring": (4, 8), "dns": (2, 2), "edge": (4, 8), "dns-edge": (4, 8),
    "hub": (2, 2), "object-store": (2, 4), "usage": (2, 4), "application": (2, 4), "database": (2, 4), "observability": (4, 8),
    "clickhouse": (4, 8), "clickhouse-keeper": (2, 2),
}
# The optional Octane mode adds one container of at most 1 GiB (hardware requirements).
OCTANE_EXTRA_MEMORY_GB = 1
MINIMUM_HUBS_PER_REGION = 2
MINIMUM_POPS = 2
MINIMUM_SHARED_LOCATIONS = 2

ERROR, WARNING = "error", "warning"
CLI = "scripts/cdnfoundry-fleet"

# Rule ids in the order the review lists them when severity is equal.
RULES = (
    "dns-node-count", "nameservers-locations", "customer-pair-locations", "shared-address-locations", "edge-pops", "hub-per-region",
    "hub-not-on-pop", "monitoring-off-edge", "monitoring-pair", "clickhouse-spare", "control-standby-location", "database-member-location", "object-store-nodes", "hardware-minimum",
    "host-network-store", "peer-cache", "private-link-down", "unencrypted-data-path", "http3-packet-filter",
)

# What each rule is called on screen. The id stays the stable name in scripts and documentation.
RULE_TITLES = {
    "dns-node-count": "Too few DNS nodes",
    "nameservers-locations": "ns1 and ns2 share a location",
    "customer-pair-locations": "A customer pair shares a location",
    "shared-address-locations": "An anycast address is announced from one location",
    "edge-pops": "Too few PoP locations",
    "hub-per-region": "Too few hubs in a region",
    "hub-not-on-pop": "A hub sits on a PoP host",
    "monitoring-off-edge": "Monitoring runs on an edge host",
    "monitoring-pair": "A monitoring pair or cluster has no spare",
    "clickhouse-spare": "The ClickHouse cluster has no spare",
    "control-standby-location": "The control standby shares a location",
    "database-member-location": "Database cluster members share a location",
    "object-store-nodes": "The object store is too small or in one place",
    "hardware-minimum": "A host is below the minimum hardware",
    "peer-cache": "A PoP cannot share its cache",
    "host-network-store": "A host network host has no runtime store",
    "http3-packet-filter": "The packet filter may limit HTTP/3",
    "private-link-down": "A link between two nodes is down",
    "unencrypted-data-path": "Data travels between hosts without encryption",
}

# The subject of a rule that did not run, shown under "Not checked".
RULE_TOPICS = {"customer-pair-locations": "Customer nameserver pairs", "hardware-minimum": "Hardware of the hosts",
               "unencrypted-data-path": "Encryption of data between hosts"}

# How each role is installed. `node add` is the command that installs a node already in the plan; the two roles it does not
# install have their own path, because the first control node starts the control plane and a usage node holds a database.
INSTALL_PATHS: tuple[dict[str, Any], ...] = (
    {"role": "control", "via_node_add": False, "steps": ["setup", "deploy"], "then": "control add-standby <address>",
     "why": "The first control node is installed by setup and deploy. A second control node is a warm standby, which `control add-standby` copies and switches over without a gap, so `node add` refuses it."},
    {"role": "edge", "via_node_add": True, "steps": ["add-node", "node add --country CC --continent XX"], "then": "",
     "why": "The PoP needs its country and continent codes, which place it in Geo-DNS."},
    {"role": "dns-edge", "via_node_add": True, "steps": ["add-node", "node add --country CC --continent XX"], "then": "",
     "why": "DNS and edge on one host; the PoP needs its country and continent codes."},
    {"role": "dns", "via_node_add": True, "steps": ["add-node", "node add"], "then": "",
     "why": "Fleet waits until the node answers the platform zone and leaves ns1 and ns2 where they are."},
    {"role": "hub", "via_node_add": True, "steps": ["add-node --draining", "node add"], "then": "",
     "why": "Draining keeps the hub out of the edges' lists until it holds the change log."},
    {"role": "object-store", "via_node_add": True, "steps": ["add-node", "node add"], "then": "",
     "why": "`node add` hands an object-store node to `object-store add`, which keeps the cluster's copies and masters."},
    {"role": "application", "via_node_add": True, "steps": ["update-node --node <control> --private-address <address>", "add-node --private-address <address>", "node add"], "then": "",
     "why": "A new application node is held out of the gateway until it answers its health check. The control node's private address is set once. With the private network on, no private address is entered."},
    {"role": "monitoring", "via_node_add": True, "steps": ["add-node", "node add"], "then": "monitoring move --member <node>",
     "why": "`monitoring move` points the stack at the host. While monitoring runs on the control node, skip `node add`: save the login with `node-ssh`, and `monitoring move` installs the host."},
    {"role": "observability", "via_node_add": True, "steps": ["add-node --private-address <address>", "node add"], "then": "monitoring add --service prometheus|alertmanager|loki|grafana|central --member <node>",
     "why": "The host runs nothing until `monitoring add` gives it a member of the monitoring cluster."},
    {"role": "clickhouse", "via_node_add": True, "steps": ["add-node --private-address <address>", "node add"], "then": "clickhouse add --member <node>",
     "why": "The host runs nothing until `clickhouse add` gives it a copy of a shard."},
    {"role": "clickhouse-keeper", "via_node_add": True, "steps": ["add-node --private-address <address>", "node add"], "then": "clickhouse enable --keeper <node> (three times)",
     "why": "The host runs nothing until the ClickHouse cluster names it as one of its three Keeper members."},
    {"role": "database", "via_node_add": False, "steps": ["add-node --database-member standby|witness|replica --private-address <address>"], "then": "database enable",
     "why": "Database nodes hold nothing until `database enable` installs them; `node add` refuses them. A later replica joins with `database add-replica`."},
    {"role": "usage", "via_node_add": False, "steps": ["add-node", "bootstrap --node <node>"], "then": "configure-database --target usage ...",
     "why": "A usage node holds the usage database, so `node add` refuses it. Install it with `bootstrap`, then point usage at it."},
)


def _quote(value: str) -> str:
    return shlex.quote(value)


def _enabled(state: dict[str, Any], roles: frozenset[str] | set[str]) -> list[dict[str, Any]]:
    return [node for _, node in sorted(state["nodes"].items()) if node["role"] in roles and node.get("enabled", True)]


def _addresses(node: dict[str, Any]) -> list[str]:
    return [a for a in (node.get("public_ipv4"), node.get("public_ipv6")) if a]


def _place(state: dict[str, Any], avoid: set[str]) -> tuple[str, str | None]:
    """A region and location for a new node: a place the fleet already uses that is not in `avoid`, else the region with a location to name."""
    seen = sorted({(n["region"], n["location"]) for n in state["nodes"].values() if n.get("enabled", True) and n["location"] not in avoid})
    if seen:
        return seen[0]
    regions = sorted({n["region"] for n in state["nodes"].values()})
    return (regions[0] if regions else "global"), None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _free_name(state: dict[str, Any], role: str, location: str | None) -> str:
    base = "-".join(part for part in (role, _slug(location or "")) if part)
    number = 1
    while f"{base}-{number}" in state["nodes"]:
        number += 1
    return f"{base}-{number}"


def _suggestion(state: dict[str, Any], role: str, region: str, location: str | None, reason: str) -> dict[str, Any]:
    """A node to add: its role, region, location, and the two commands that install it."""
    name = _free_name(state, role, location)
    where = f"--region {_quote(region)} --location {_quote(location) if location else '<location>'}"
    if role == "control":
        add = f"{CLI} control add-standby <address> --name {name} --region {_quote(region)}"
        then = ""
    else:
        add = f"{CLI} add-node --node {name} --role {role} {where} --public-ipv4 <address>" + (" --draining" if role == "hub" else "")
        then = f"{CLI} node add --node {name}" + (" --country <CC> --continent <XX>" if role in EDGE_ROLES else "")
    return {"role": role, "region": region, "location": location, "name": name, "reason": reason, "command": add, "then": then}


def _finding(rule: str, severity: str, nodes: list[str], message: str, fix: str, *, command: str = "", gap: int = 1,
             suggest: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"rule": rule, "title": RULE_TITLES[rule], "severity": severity, "nodes": nodes, "message": message, "fix": fix, "command": command, "gap": gap, "suggest": suggest}


def _join(names: list[str]) -> str:
    return ", ".join(names)


# -- address to node ---------------------------------------------------------------------------------------
def _nodes_by_address(state: dict[str, Any]) -> dict[str, list[str]]:
    """The enabled DNS nodes behind each address: its own node, or the nodes Fleet records for an anycast address."""
    out: dict[str, list[str]] = {}
    for node in _enabled(state, DNS_ROLES):
        for address in _addresses(node):
            out.setdefault(address, []).append(node["name"])
    for address, names in shared_addresses(state).items():
        out[address] = sorted(set(out.get(address, [])) | {n for n in names if n in state["nodes"]})
    return out


def _marks(state: dict[str, Any], names: list[str], field: str) -> set[str]:
    return {state["nodes"][n].get(field) or "" for n in names if n in state["nodes"]} - {""}


def _name_sets(state: dict[str, Any], names: list[str]) -> tuple[set[str], set[str], bool]:
    """Locations and providers of a name's nodes, and whether every node has a provider."""
    providers = [state["nodes"][n].get("provider") for n in names if n in state["nodes"]]
    return _marks(state, names, "location"), _marks(state, names, "provider"), bool(providers) and all(providers)


def _collide(state: dict[str, Any], first: list[str], second: list[str]) -> tuple[str | None, str | None]:
    """The single location, and the single provider, that both names depend on. None where they do not share one."""
    locations_a, providers_a, labelled_a = _name_sets(state, first)
    locations_b, providers_b, labelled_b = _name_sets(state, second)
    location = next(iter(locations_a)) if len(locations_a) == 1 and locations_a == locations_b else None
    provider = next(iter(providers_a)) if labelled_a and labelled_b and len(providers_a) == 1 and providers_a == providers_b else None
    return location, provider


def _closest_other(state: dict[str, Any], keep: str, avoid_locations: set[str], avoid_providers: set[str]) -> dict[str, Any] | None:
    """An enabled DNS node, other than `keep`, in none of the avoided locations (and providers when it has one)."""
    for node in _enabled(state, DNS_ROLES):
        if node["name"] == keep or node["location"] in avoid_locations or (node.get("provider") and node["provider"] in avoid_providers):
            continue
        return node
    return None


# -- the rules ---------------------------------------------------------------------------------------------
def _dns_node_count(state: dict[str, Any]) -> list[dict[str, Any]]:
    dns = _enabled(state, DNS_ROLES)
    if len(dns) >= MINIMUM_DNS_NODES:
        return []
    region, location = _place(state, {n["location"] for n in dns})
    missing = MINIMUM_DNS_NODES - len(dns)
    suggestion = _suggestion(state, "dns", region, location, f"The fleet has {len(dns)} DNS node(s); ns1 and ns2 need {MINIMUM_DNS_NODES} to answer from different hosts.")
    return [_finding("dns-node-count", ERROR, [n["name"] for n in dns],
                     f"The fleet has {len(dns)} enabled DNS node(s) (dns or dns-edge). ns1 and ns2 need {MINIMUM_DNS_NODES}, so that one host can fail.",
                     f"Add {missing} DNS node(s), then record where ns1 and ns2 are.", command=suggestion["command"], gap=missing, suggest=suggestion)]


def _nameserver_locations(state: dict[str, Any]) -> list[dict[str, Any]]:
    holders = nameserver_holders(state)
    if set(holders) != {"ns1", "ns2"}:
        return []
    by_address = _nodes_by_address(state)

    def behind(label: str) -> list[str]:
        node = state["nodes"][holders[label]]
        return sorted({name for address in _addresses(node) for name in by_address.get(address, [node["name"]])} | {node["name"]})

    first, second = behind("ns1"), behind("ns2")
    location, provider = _collide(state, first, second)
    if location is None and provider is None:
        return []
    held = sorted({holders["ns1"], holders["ns2"]})
    shared_note = "" if holders["ns1"] != holders["ns2"] else " on the same node"
    avoid_locations = {location} if location else set()
    avoid_providers = {provider} if provider else set()
    other = _closest_other(state, holders["ns2"], avoid_locations, avoid_providers)
    what = (f"ns1 and ns2 depend on {location}{shared_note}" if location else f"ns1 and ns2 depend on the provider {provider}")
    severity = ERROR if location else WARNING
    if other is not None:
        ns1_address = state["nodes"][holders["ns1"]]["public_ipv4"]
        command = f"{CLI} node nameservers --ns1 {ns1_address} --ns2 {other['public_ipv4']}"
        fix = (f"Point ns2 at {other['name']} ({other['public_ipv4']}), which is in {other['location']}: change it under System DNS identity and at your registrar, "
               "wait for the glue TTL, then record it with the command.")
        return [_finding("nameservers-locations", severity, held, f"{what}. One failure there takes both names, so every domain stops resolving.", fix, command=command)]
    region, place = _place(state, avoid_locations or {state["nodes"][holders["ns2"]]["location"]})
    suggestion = _suggestion(state, "dns", region, place, "ns1 and ns2 need two different locations (and providers when labelled).")
    return [_finding("nameservers-locations", severity, held, f"{what}. One failure there takes both names, so every domain stops resolving.",
                     f"Add a DNS node in another location{' and provider' if provider else ''}, then point ns2 at it under System DNS identity and at your registrar and record it with `node nameservers`.",
                     command=suggestion["command"], suggest=suggestion)]


def _customer_pairs(state: dict[str, Any], nameservers: dict[str, Any]) -> list[dict[str, Any]]:
    by_address = _nodes_by_address(state)
    pairs: dict[str, list[dict[str, Any]]] = {}
    for entry in nameservers.get("nameservers", []):
        if str(entry.get("use", "")).startswith("pair "):
            pairs.setdefault(entry["use"], []).append(entry)
    out: list[dict[str, Any]] = []
    for use, entries in pairs.items():
        if len(entries) != 2:
            continue
        sets = [sorted({n for address in e.get("addresses", []) for n in by_address.get(address, [])}) for e in entries]
        if not all(sets):
            continue  # an address that is not a DNS node of this fleet (a load balancer, an anycast range): the review cannot place it
        location, provider = _collide(state, sets[0], sets[1])
        if location is None and provider is None:
            continue
        names = f"{entries[0]['hostname']} and {entries[1]['hostname']}"
        what = f"the two names of customer {use} ({names}) are both in {location}" if location else f"the two names of customer {use} ({names}) are both with the provider {provider}"
        avoid_locations = {location} if location else set()
        avoid_providers = {provider} if provider else set()
        other = _closest_other(state, sets[1][0], avoid_locations, avoid_providers)
        if other is not None:
            out.append(_finding("customer-pair-locations", ERROR if location else WARNING, sorted(set(sets[0]) | set(sets[1])),
                                f"{what[0].upper()}{what[1:]}. One failure there stops every domain delegated to this pair.",
                                f"Point {entries[1]['hostname']} at {other['name']} ({other['public_ipv4']}), which is in {other['location']}: change the pair under System DNS identity in the Admin panel and the glue at your registrar. Fleet does not edit the pair."))
            continue
        region, place = _place(state, avoid_locations or {state["nodes"][sets[1][0]]["location"]})
        suggestion = _suggestion(state, "dns", region, place, f"The two names of customer {use} need different locations.")
        out.append(_finding("customer-pair-locations", ERROR if location else WARNING, sorted(set(sets[0]) | set(sets[1])),
                            f"{what[0].upper()}{what[1:]}. One failure there stops every domain delegated to this pair.",
                            f"Add a DNS node in another location, then point {entries[1]['hostname']} at it under System DNS identity in the Admin panel and at your registrar.",
                            command=suggestion["command"], suggest=suggestion))
    return out


def _shared_address_locations(state: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for address, names in shared_addresses(state).items():
        locations = _marks(state, names, "location")
        if len(locations) >= MINIMUM_SHARED_LOCATIONS:
            continue
        region, place = _place(state, locations)
        suggestion = _suggestion(state, "dns", region, place, f"The anycast address {address} is announced from {len(locations)} location(s).")
        out.append(_finding("shared-address-locations", WARNING, list(names),
                            f"The anycast address {address} is announced from {len(locations)} location (the nodes {_join(names)}). One location lost withdraws the whole address.",
                            f"Announce {address} from a DNS node in another location, then record the nodes with `node nameservers --address {address} --nodes ...`.",
                            command=suggestion["command"], suggest=suggestion))
    return out


def _edge_pops(state: dict[str, Any]) -> list[dict[str, Any]]:
    edges = _enabled(state, EDGE_ROLES)
    pops = {n.get("pop") or n["name"] for n in edges}
    locations = {n["location"] for n in edges}
    if len(pops) >= MINIMUM_POPS and len(locations) >= MINIMUM_POPS:
        return []
    region, place = _place(state, locations)
    missing = max(MINIMUM_POPS - len(pops), 1)
    names = [n["name"] for n in edges]
    if len(pops) < MINIMUM_POPS:
        message = f"The fleet has {len(pops)} PoP(s) with an edge or dns-edge host. Two PoPs keep serving when one fails."
        reason = "Two PoPs, each in its own location, keep serving when one fails."
    else:
        message = f"All {len(pops)} PoPs are in one location ({_join(sorted(locations))}). One failure there stops all serving."
        reason = "Each PoP should be in its own location."
    suggestion = _suggestion(state, "edge", region, place, reason)
    return [_finding("edge-pops", WARNING, names, message, "Add an edge PoP in another location.", command=suggestion["command"], gap=missing, suggest=suggestion)]


def _hub_per_region(state: dict[str, Any]) -> list[dict[str, Any]]:
    hubs = [n for n in _enabled(state, {"hub"})]
    if not hubs:
        return []  # hubs are optional: a fleet without one reads the change log from the control region
    out: list[dict[str, Any]] = []
    for region in sorted({n["region"] for n in _enabled(state, EDGE_ROLES)}):
        serving = [n for n in hubs if n["region"] == region and not n.get("draining")]
        if len(serving) >= MINIMUM_HUBS_PER_REGION:
            continue
        missing = MINIMUM_HUBS_PER_REGION - len(serving)
        edges = [n for n in _enabled(state, EDGE_ROLES) if n["region"] == region]
        used = {n["location"] for n in serving}
        place = next((loc for loc in sorted({n["location"] for n in edges}) if loc not in used), None) or next(iter(sorted({n["location"] for n in edges})), None)
        suggestion = _suggestion(state, "hub", region, place, f"The region {region} has {len(edges)} PoP host(s) and {len(serving)} hub(s) in service.")
        out.append(_finding("hub-per-region", WARNING, [n["name"] for n in serving],
                            f"The region {region} has PoPs and {len(serving)} hub(s) in service. A second hub keeps change-log delivery close when one fails; with none, every agent falls back to the control region.",
                            f"Add {missing} hub(s) in {region}, not on a PoP host.", command=suggestion["command"], gap=missing, suggest=suggestion))
    return out


def _hub_not_on_pop(state: dict[str, Any]) -> list[dict[str, Any]]:
    pops = {n.get("pop") or n["name"] for n in _enabled(state, EDGE_ROLES)}
    out: list[dict[str, Any]] = []
    for hub in _enabled(state, {"hub"}):
        pop = hub.get("pop") or hub["name"]
        if pop in pops:
            out.append(_finding("hub-not-on-pop", WARNING, [hub["name"]],
                                f"The hub {hub['name']} is in the PoP {pop}, which also holds an edge host. A PoP that fails takes the hub that serves its region.",
                                "Give the hub its own PoP label, or move it to another host.",
                                command=f"{CLI} update-node --node {hub['name']} --pop {_quote(_slug(hub['name']))}"))
    return out


def _monitoring_off_edge(state: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    features = state.get("features", {})
    monitors = _enabled(state, {"monitoring"})
    for feature, label in (("monitoring", "monitoring"), ("logs", "central log")):
        host = (features.get(feature) or {}).get("host")
        node = state["nodes"].get(host) if host else None
        if node is None or node["role"] not in EDGE_ROLES:
            continue
        if monitors:
            command = f"{CLI} configure-monitoring --mode dedicated --host {monitors[0]['name']}" if feature == "monitoring" else f"{CLI} configure-logs --mode centralized --host {monitors[0]['name']}"
            fix = f"Move {label} to {monitors[0]['name']}."
            out.append(_finding("monitoring-off-edge", WARNING, [node["name"]], f"The {label} host {node['name']} is an edge host. A busy PoP would hide its own alerts and a failed PoP would take them away.", fix, command=command))
        else:
            region, place = _place(state, {node["location"]})
            suggestion = _suggestion(state, "monitoring", region, place, f"The {label} host is an edge host.")
            out.append(_finding("monitoring-off-edge", WARNING, [node["name"]], f"The {label} host {node['name']} is an edge host. A busy PoP would hide its own alerts and a failed PoP would take them away.",
                                f"Add a monitoring node, then move {label} to it.", command=suggestion["command"], suggest=suggestion))
    return out


def _monitoring_pairs(state: dict[str, Any]) -> list[dict[str, Any]]:
    """An optional monitoring cluster that cannot lose a host: a single regional Prometheus, two Alertmanagers, or a shared location."""
    if not monitoring_cluster.enabled(state):
        return []
    out: list[dict[str, Any]] = []

    def check(label: str, names: list[str], needed: int, fix: str, command: str) -> None:
        present = [n for n in names if n in state["nodes"]]
        if len(present) < needed:
            out.append(_finding("monitoring-pair", WARNING, present, f"{label} has {len(present)} member(s). It needs {needed} to lose one host and keep working.", fix, command=command, gap=needed - len(present)))
        elif len({state["nodes"][n]["location"] for n in present}) == 1:
            out.append(_finding("monitoring-pair", WARNING, present, f"The members of {label} are all in {state['nodes'][present[0]]['location']}. One failure there stops all of them.", "Move one member to another location.",
                                command=f"{CLI} monitoring replace --service <service> --member {present[-1]} --with-node <node>"))

    for region, names in sorted(monitoring_cluster.regions(state).items()):
        check(f"the Prometheus pair of the region {region}", names, 2, "Add a second Prometheus in the region.", f"{CLI} monitoring add --service prometheus --region {_quote(region)} --member <node>")
    if monitoring_cluster.section(state).get("alertmanager"):
        check("the Alertmanager cluster", monitoring_cluster.alertmanagers(state), 3, "Add a third Alertmanager.", f"{CLI} monitoring add --service alertmanager --member <node>")
    return out


def _clickhouse(state: dict[str, Any]) -> list[dict[str, Any]]:
    """A shard with one copy, or copies and Keeper members that fail together."""
    if not clickhouse_cluster.enabled(state):
        return []
    out: list[dict[str, Any]] = []
    for shard, names in sorted(clickhouse_cluster.shards(state).items()):
        present = [n for n in names if n in state["nodes"]]
        if len(present) < 2:
            out.append(_finding("clickhouse-spare", WARNING, present, f"ClickHouse shard {shard} has one replica. Losing it loses that shard's rows, and analytics stop until it returns.",
                                "Add a second replica in another location.", command=f"{CLI} clickhouse add --member <node> --shard {shard}"))
        elif len({state["nodes"][n]["location"] for n in present}) == 1:
            out.append(_finding("clickhouse-spare", WARNING, present, f"Both replicas of ClickHouse shard {shard} are in {state['nodes'][present[0]]['location']}. One failure there loses both.",
                                "Move one replica to another location.", command=f"{CLI} clickhouse replace --member {present[-1]} --with-node <node>"))
    members = [n for n in clickhouse_cluster.keeper_nodes(state) if n in state["nodes"]]
    places = [state["nodes"][n]["location"] for n in members]
    if places and max(places.count(place) for place in places) > 1:
        out.append(_finding("clickhouse-spare", WARNING, members, "Two of the three Keeper members share a location. Losing it stops new telemetry from being stored.",
                            "Put each Keeper member in its own location, close enough to the servers for quick answers.",
                            command=f"{CLI} clickhouse replace --member <keeper> --with-node <node>"))
    return out


def _control_standby(state: dict[str, Any]) -> list[dict[str, Any]]:
    if not ha.enabled(state):
        return []
    section = ha.section(state)
    active, standby = state["nodes"].get(section.get("active")), state["nodes"].get(section.get("standby"))
    if not active or not standby:
        return []
    names = [active["name"], standby["name"]]
    if active["location"] == standby["location"]:
        region, place = _place(state, {active["location"]})
        suggestion = _suggestion(state, "control", region, place, f"The standby {standby['name']} is in the location of the active control node.")
        return [_finding("control-standby-location", ERROR, names, f"The control standby {standby['name']} is in {standby['location']}, the location of the active node {active['name']}. One failure there loses both copies of the control plane.",
                         f"Remove the standby with `control remove-standby`, then add one in another location with `control add-standby`.",
                         command=f"{CLI} control remove-standby", suggest=suggestion)]
    if active.get("provider") and active.get("provider") == standby.get("provider"):
        return [_finding("control-standby-location", WARNING, names, f"The control standby {standby['name']} has the same provider ({standby['provider']}) as the active node {active['name']}. One provider failure loses both.",
                         "Move the standby to a host of another provider with `control remove-standby` and `control add-standby`.", command=f"{CLI} control remove-standby")]
    return []


def _database_members(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The standby and the witness must not fail together with the control node: they are two of the three votes."""
    control = next((n for n in _enabled(state, {"control"})), None)
    standby, witness = database_cluster.member(state, "standby"), database_cluster.member(state, "witness")
    if not control or not standby:
        return []
    command = f"{CLI} database status"
    if standby["location"] == control["location"]:
        return [_finding("database-member-location", ERROR, [control["name"], standby["name"]], f"The database standby {standby['name']} is in {standby['location']}, the location of the control node {control['name']}. One failure there loses both copies of the database.",
                         "Put the standby in another location: add a new standby node there and run `database replace`.", command=command)]
    if witness and witness["location"] in {control["location"], standby["location"]}:
        return [_finding("database-member-location", WARNING, [witness["name"]], f"The database witness {witness['name']} is in {witness['location']}, with another voting member. Losing that location loses two of the three votes, and writes stop.",
                         "Put the witness in a third location: add a new witness node there and run `database replace`.", command=command)]
    if control.get("provider") and control.get("provider") == standby.get("provider"):
        return [_finding("database-member-location", WARNING, [control["name"], standby["name"]], f"The database standby {standby['name']} has the same provider ({standby['provider']}) as the control node. One provider failure loses both copies.",
                         "Move the standby to a host of another provider with `database replace`.", command=command)]
    return []


def _object_store(state: dict[str, Any]) -> list[dict[str, Any]]:
    if object_store_kind(state) != "distributed":
        return []
    nodes = [n for n in store_nodes(state) if n.get("enabled", True)]
    names = [n["name"] for n in nodes]
    locations = {n["location"] for n in nodes}
    if len(nodes) < MINIMUM_OBJECT_STORE_NODES:
        missing = MINIMUM_OBJECT_STORE_NODES - len(nodes)
        region, place = _place(state, locations)
        suggestion = _suggestion(state, "object-store", region, place, f"A distributed store keeps two copies and needs {MINIMUM_OBJECT_STORE_NODES} nodes.")
        return [_finding("object-store-nodes", ERROR, names, f"The distributed object store has {len(nodes)} enabled node(s). It needs {MINIMUM_OBJECT_STORE_NODES} to keep two copies of every volume while one node is down.",
                         f"Add {missing} object-store node(s) in different locations.", command=suggestion["command"], gap=missing, suggest=suggestion)]
    if len(locations) < 2:
        region, place = _place(state, locations)
        suggestion = _suggestion(state, "object-store", region, place, "The store's nodes are all in one location.")
        return [_finding("object-store-nodes", WARNING, names, f"All {len(nodes)} object-store nodes are in {_join(sorted(locations))}. One location lost loses the change log's store.",
                         "Add or move object-store nodes so that they are in different racks or locations.", command=suggestion["command"], suggest=suggestion)]
    return []


def _memory_gb(inventory: dict[str, Any]) -> int | None:
    """The memory in whole GB. A host reports a little less than its installed size, so 7.8 GB reads as 8."""
    return round(inventory["mem_total_mb"] / 1024) if inventory.get("mem_total_mb") else None


def _hardware(state: dict[str, Any], hardware: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name, node in sorted(state["nodes"].items()):
        minimum = HARDWARE_MINIMUMS.get(node["role"])
        if minimum and octane.enabled(node):
            minimum = (minimum[0], minimum[1] + OCTANE_EXTRA_MEMORY_GB)
        inventory = hardware.get(name) or {}
        if not minimum or not inventory or not node.get("enabled", True):
            continue
        cores, memory = inventory.get("cpu_cores"), _memory_gb(inventory)
        short = []
        if cores is not None and cores < minimum[0]:
            short.append(f"{cores} CPU core(s), not {minimum[0]}")
        if memory is not None and memory < minimum[1]:
            short.append(f"{memory} GB of memory, not {minimum[1]}")
        if short:
            out.append(_finding("hardware-minimum", WARNING, [name], f"{name} ({node['role']}) has {' and '.join(short)}. That is below the documented minimum to start for this role ({minimum[0]} vCPU, {minimum[1]} GB RAM).",
                                f"Resize the host, or replace it, then read its hardware again.", command=f"{CLI} inventory --refresh --node {name}"))
    return out


def _host_network_store(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [_finding("host-network-store", ERROR, [name], f"{name} is set to host network mode without the runtime store, which the mode needs. Its configuration cannot be rendered.",
                     "Turn the runtime store on again, or turn host network mode off.", command=f"{CLI} update-node --node {name} --extra-env EDGE_RUNTIME_STORE=true")
            for name in sorted(host_network.hosts(state)) if name in state["nodes"] and not host_network.has_runtime_store(state["nodes"][name])]


def _http3_packet_filter(state: dict[str, Any]) -> list[dict[str, Any]]:
    default = packet_filter.DEFAULTS["udp_per_second"]
    out = []
    for name in sorted(host_network.hosts(state)):
        node = state["nodes"].get(name)
        if not node or not host_network.serves_http3(state, {**node, "name": name}):
            continue
        settings = packet_filter.settings_for(state, {**node, "name": name})
        if settings and settings["udp_per_second"] < default:
            out.append(_finding("http3-packet-filter", WARNING, [name], f"{name} serves HTTP/3, and its packet filter allows {settings['udp_per_second']} UDP packets per second from one source. "
                                "Every QUIC packet counts, so uploads and many visitors behind one address lose packets.",
                                f"Raise the filter's UDP rate to at least {default}.", command=f"{CLI} packet-filter enable {name} --udp-per-second {default}"))
    return out


def _links_down(links: dict[str, Any] | None) -> list[dict[str, Any]]:
    """From the last `network status`, which read the hosts. The review itself reads none."""
    out = []
    for link in (links or {}).get("links", []):
        if link["problem"]:
            out.append(_finding("private-link-down", ERROR, link["nodes"], f"{_join(link['nodes'])}: {link['problem']} (checked {links['checked_at']}).",
                                "Fix the cause, then check the links again.", command=f"{CLI} network status"))
    return out


def _unencrypted_data(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Databases, caches, queues, and application servers on two hosts without a WireGuard path Fleet knows of."""
    pairs = network.unencrypted(state)
    fixes = {"": ("Accept a network plan with encryption. The services move to a WireGuard tunnel and reconnect once.", f"{CLI} network apply --encrypt on"),
             "standby": (network.HELD_PATHS["standby"], f"{CLI} control remove-standby"),
             "database": (network.HELD_PATHS["database"], f"{CLI} database status")}
    out = []
    for held, (fix, command) in fixes.items():
        names = [name.split("|") for name, service in pairs.items() if service == held]
        # A running service that already chose a tunnel is not listed; without encryption turned on, one plan covers the rest.
        if names:
            out.append(_finding("unencrypted-data-path", WARNING, sorted({node for pair in names for node in pair}),
                                f"Database, cache, or application data between {_join([' and '.join(pair) for pair in names[:6]])}{' and more' if len(names) > 6 else ''} "
                                "is not encrypted by CDNFoundry. Anyone who can read that network can read it.", fix, command=command))
    return out


# -- the review --------------------------------------------------------------------------------------------
def _peer_cache(state: dict[str, Any]) -> list[dict[str, Any]]:
    """A PoP with the shared cache on whose hosts no longer qualify: its bundles render without it."""
    findings = []
    for pop in peer_cache.section(state)["pops"]:
        for problem in peer_cache.problems(state, pop):
            findings.append(_finding("peer-cache", WARNING, [n["name"] for n in peer_cache.members(state, pop)], problem + ".",
                                     "Fix the hosts, or turn the shared cache off for the PoP.", command=f"{CLI} peer-cache disable {shlex.quote(pop)}"))
    return findings


def review(state: dict[str, Any], hardware: dict[str, dict[str, Any]] | None = None, nameservers: dict[str, Any] | None = None, *, nameservers_error: str = "",
           links: dict[str, Any] | None = None, not_wanted: dict[str, str] | None = None) -> dict[str, Any]:
    """The findings, the skipped rules, the next node, and the anycast addresses of a design.

    `nameservers` is the answer of the control plane (`cdnf:dns:nameserver-addresses`), or None when it could not be read.
    Without it the customer pair rule is skipped and the rest of the review runs. `not_wanted` names rules the chosen design does
    not apply to (a DNS-only design has no PoPs), with the reason shown in their place.
    """
    hardware = hardware or {}
    findings: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    findings += _dns_node_count(state)
    findings += _nameserver_locations(state)
    if nameservers is None:
        skipped.append({"rule": "customer-pair-locations", "topic": RULE_TOPICS["customer-pair-locations"], "reason": "The nameserver pairs of the control plane were not read" + (f" ({nameservers_error})" if nameservers_error else "") + ", so the customer pairs are not checked."})
    elif not nameservers.get("configured", True) and not nameservers.get("nameservers"):
        skipped.append({"rule": "customer-pair-locations", "topic": RULE_TOPICS["customer-pair-locations"], "reason": "System DNS identity has no customer nameserver pairs yet."})
    else:
        findings += _customer_pairs(state, nameservers)
    findings += _shared_address_locations(state)
    findings += _edge_pops(state)
    findings += _hub_per_region(state)
    findings += _hub_not_on_pop(state)
    findings += _monitoring_off_edge(state)
    findings += _monitoring_pairs(state)
    findings += _clickhouse(state)
    findings += _control_standby(state)
    findings += _database_members(state)
    findings += _object_store(state)
    findings += _hardware(state, hardware)
    findings += _peer_cache(state)
    findings += _host_network_store(state)
    findings += _links_down(links)
    if network.encryption_choice(state).get("encrypt") is False:
        skipped.append({"rule": "unencrypted-data-path", "topic": RULE_TOPICS["unencrypted-data-path"], "reason": "Encryption between hosts was turned off for this fleet."})
    else:
        findings += _unencrypted_data(state)
    findings += _http3_packet_filter(state)
    unread = sorted(n for n, v in state["nodes"].items() if v["role"] in HARDWARE_MINIMUMS and v.get("enabled", True) and not hardware.get(n))
    if unread:
        skipped.append({"rule": "hardware-minimum", "topic": RULE_TOPICS["hardware-minimum"], "reason": f"Fleet has not read the hardware of {_join(unread[:6])}{' and more' if len(unread) > 6 else ''}. Run `inventory --refresh`."})
    for rule, reason in (not_wanted or {}).items():
        findings = [f for f in findings if f["rule"] != rule]
        skipped.append({"rule": rule, "topic": RULE_TITLES[rule], "reason": reason})
    findings.sort(key=lambda f: (f["severity"] != ERROR, RULES.index(f["rule"])))
    return {"ok": not findings, "findings": findings, "skipped": skipped, "next_node": _next_node(findings), "addresses": _address_report(state), "install_paths": list(INSTALL_PATHS)}


def _next_node(findings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The node that closes the most open gaps: findings that ask for the same role, region, and location add their gaps."""
    scores: dict[tuple[str, str, str | None], list[Any]] = {}
    for position, finding in enumerate(findings):
        suggestion = finding["suggest"]
        if not suggestion:
            continue
        key = (suggestion["role"], suggestion["region"], suggestion["location"])
        entry = scores.setdefault(key, [0, position, suggestion, []])
        entry[0] += finding["gap"]
        entry[3].append(finding["rule"])
    if not scores:
        return None
    best = max(scores.values(), key=lambda e: (e[0], -e[1]))
    return {**best[2], "closes": best[3], "gap": best[0]}


def _address_report(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"address": address, "nodes": names, "locations": sorted(_marks(state, names, "location"))} for address, names in shared_addresses(state).items()]


def render_text(result: dict[str, Any]) -> list[str]:
    """The review as plain lines for a terminal."""
    findings = result["findings"]
    errors = sum(1 for f in findings if f["severity"] == ERROR)
    lines = [f"Topology review: {len(findings)} finding(s), {errors} error(s) and {len(findings) - errors} warning(s)." if findings else "Topology review: the design passes every rule that ran."]
    for f in findings:
        lines += ["", f"[{f['severity']}] {f['rule']}: {f['title']}  ({_join(f['nodes']) or 'no node'})", f"  {f['message']}", f"  Fix: {f['fix']}"]
        if f["command"]:
            lines.append(f"  Run: {f['command']}")
    if result["skipped"]:
        lines += ["", "Not checked:"] + [f"  {s['rule']}: {s['reason']}" for s in result["skipped"]]
    nxt = result["next_node"]
    if nxt:
        place = f"region {nxt['region']}" + (f", location {nxt['location']}" if nxt["location"] else "")
        lines += ["", f"Next node: a {nxt['role']} node in {place} (it closes {_join(nxt['closes'])}).", f"  Run: {nxt['command']}"]
        if nxt["then"]:
            lines.append(f"  Then: {nxt['then']}")
    if result["addresses"]:
        lines += ["", "Anycast nameserver addresses:"] + [f"  {a['address']}: {_join(a['nodes'])} in {_join(a['locations']) or 'no location'}" for a in result["addresses"]]
    lines += ["", "How each role is installed:"]
    for path in result["install_paths"]:
        lines.append(f"  {path['role']:<13} {'node add' if path['via_node_add'] else 'not node add'}: {', '.join(path['steps'])}" + (f"; then {path['then']}" if path["then"] else ""))
        if not path["via_node_add"]:
            lines.append(f"                {path['why']}")
    return lines


def exit_code(result: dict[str, Any]) -> int:
    """0 when the design passes every rule that ran, 7 when any rule found something."""
    return 0 if result["ok"] else 7
