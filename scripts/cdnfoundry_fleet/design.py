"""Designs: the places of a chosen template, which node fills each one, and where a new server fits best.

Pure functions over the templates, the answers to a few questions, and the Fleet state. Nothing here reads a host, calls the
control plane, or changes anything. A finished design is checked with the same rules as `topology review`, and a server is
only ever installed with the commands Fleet already has.
"""
from __future__ import annotations

import copy
import importlib.util
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import design_templates, topology
from .common import ValidationError, validate_region
from .node_lifecycle import DNS_ROLES, EDGE_ROLES

SURVIVE = ("host", "location", "provider")
DEFAULT_ANSWERS: dict[str, Any] = {
    "goal": "small", "regions": "eu:frankfurt,amsterdam", "survive": "location", "domains": 100, "peak_rps": 500, "waf_share": 0.5,
    "dns_qps": 1000, "servers_total": 0, "add_hosts": 0,
}
MAX_CITIES = 150
MAX_COMPARED = 3
ROLE_WORDS = {"dns-edge": "DNS and edge", "dns": "DNS", "edge": "Edge", "control": "Control", "monitoring": "Monitoring", "hub": "Regional hub",
              "object-store": "Object store", "application": "Application", "database": "Database", "clickhouse": "ClickHouse", "clickhouse-keeper": "ClickHouse Keeper",
              "observability": "Monitoring member", "usage": "Usage database"}
STATE_WORDS = {"free": "Free", "assigned": "Assigned", "installing": "Installing", "in-service": "In service", "skipped": "Skipped"}


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def place_title(place: dict[str, Any]) -> str:
    word = ROLE_WORDS.get(place["role"], place["role"])
    if place.get("purpose"):
        word = f"{word} {place['purpose']}"
    return word


# -- questions ---------------------------------------------------------------------------------------------
def parse_regions(text: str) -> list[tuple[str, list[str]]]:
    """`eu:frankfurt,amsterdam;asia:singapore` -> [("eu", [...]), ...]. A part without a colon is a city of the region `global`."""
    regions: dict[str, list[str]] = {}
    for part in re.split(r"[;\n]", str(text)):
        if not part.strip():
            continue
        region, _, cities = part.partition(":") if ":" in part else ("global", "", part)
        for city in cities.split(","):
            city = slug(city.strip())
            if not city:
                continue
            validate_region(city, "location")
            names = regions.setdefault(validate_region(slug(region.strip()) or "global"), [])
            if city not in names:
                names.append(city)
    total = sum(len(v) for v in regions.values())
    if not total:
        raise ValidationError("Name at least one city, for example eu:frankfurt,amsterdam")
    if total > MAX_CITIES:
        raise ValidationError(f"A design holds at most {MAX_CITIES} cities")
    return list(regions.items())


def normalize_answers(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = {k: v for k, v in (raw or {}).items() if v not in (None, "")}
    unknown = sorted(set(raw) - set(DEFAULT_ANSWERS))
    if unknown:
        raise ValidationError(f"Unknown answer: {', '.join(unknown)}")
    answers = {**DEFAULT_ANSWERS, **raw}
    design_templates.template(str(answers["goal"]))
    if answers["survive"] not in SURVIVE:
        raise ValidationError(f"survive must be one of {', '.join(SURVIVE)}")
    for key, kind, low, high in (("domains", int, 0, 1_000_000), ("peak_rps", float, 0, 100_000_000), ("waf_share", float, 0, 1),
                                 ("dns_qps", float, 0, 100_000_000), ("servers_total", int, 0, 10_000), ("add_hosts", int, 0, 200)):
        try:
            value = kind(answers[key])
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"{key.replace('_', ' ')} must be a number") from exc
        if not low <= value <= high:
            raise ValidationError(f"{key.replace('_', ' ')} must be between {low} and {high}")
        answers[key] = value
    parse_regions(answers["regions"])
    return answers


# -- capacity ----------------------------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _calculator() -> Any:
    path = Path(__file__).resolve().parents[1] / "sizing-calculator.py"
    spec = importlib.util.spec_from_file_location("cdnf_sizing_calculator", path)
    if spec is None or spec.loader is None:
        raise ValidationError("The sizing calculator is missing from this checkout")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capacity(answers: dict[str, Any]) -> dict[str, Any]:
    """The documented sizing calculator. Its result is an estimate, and every place it adds says so."""
    return _calculator().calculate(answers["peak_rps"], answers["waf_share"], answers["domains"], 50, answers["dns_qps"])


# -- places ------------------------------------------------------------------------------------------------
def _interleaved(regions: list[tuple[str, list[str]]]) -> list[tuple[str, str]]:
    """(region, city): the first city of every region, then the second of every region. Early stages span the regions."""
    out = []
    for index in range(max(len(cities) for _, cities in regions)):
        out += [(region, cities[index]) for region, cities in regions if index < len(cities)]
    return out


def _hardware(role: str) -> dict[str, int]:
    data = design_templates.load()["hardware"][role]
    minimum = topology.HARDWARE_MINIMUMS[role]
    return {**data, "minimum_vcpu": minimum[0], "minimum_memory_gb": minimum[1]}


def _place(group: dict[str, Any], region: str, city: str, number: int, *, need: str, stage: int, source: str) -> dict[str, Any]:
    purpose = group.get("purpose", "")
    label = "-".join(part for part in (group["role"], purpose, city) if part)
    return {"id": f"{label}-{number}", "role": group["role"], "purpose": purpose, "region": region, "location": city, "need": need, "stage": stage,
            "hardware": _hardware(group["role"]), "source": source, "node": None, "skipped": False}


def _group_places(group: dict[str, Any], regions: list[tuple[str, list[str]]], counts: dict[str, int]) -> list[dict[str, Any]]:
    cities = _interleaved(regions)
    out: list[dict[str, Any]] = []

    def add(region: str, city: str, index: int, stage: int) -> None:
        key = "-".join(part for part in (group["role"], group.get("purpose", ""), city) if part)
        counts[key] = counts.get(key, 0) + 1
        out.append(_place(group, region, city, counts[key], need="needed" if index < group["min"] else "optional", stage=stage, source=group["source"]))

    if group["per"] == "fleet":
        start = group.get("start", 0)
        for index in range(group["rec"]):
            region, city = cities[(start + index) % len(cities)]
            add(region, city, index, group["stage"] if index < max(group["min"], 1) else max(group["stage"], 2))
    elif group["per"] == "region":
        for region, names in regions:
            for index in range(group["rec"]):
                add(region, names[index % len(names)], index, group["stage"])
    else:
        for position, (region, city) in enumerate(cities):
            for index in range(group["rec"]):
                if position >= 2:
                    stage = 3
                elif index == 0:
                    stage = group["stage"]
                else:
                    stage = group.get("spare_stage", 2)
                add(region, city, index, stage)
    return out


def _capacity_places(places: list[dict[str, Any]], answers: dict[str, Any], regions: list[tuple[str, list[str]]], counts: dict[str, int]) -> None:
    """Add edge hosts when the calculator says the stated traffic needs more than the template recommends."""
    edges = [p for p in places if p["role"] in EDGE_ROLES]
    if not edges or not answers["peak_rps"]:
        return
    needed = capacity(answers)["edge_hosts"]
    source = f"Estimate from the sizing calculator: {needed} edge hosts for {answers['peak_rps']:g} requests per second with one spare."
    group = {"role": edges[0]["role"], "source": source}
    cities = _interleaved(regions)
    for extra in range(max(0, needed - len(edges))):
        region, city = cities[extra % len(cities)]
        key = f"{group['role']}-{city}"
        counts[key] = counts.get(key, 0) + 1
        places.append(_place(group, region, city, counts[key], need="needed", stage=3, source=source))


def _combine(places: list[dict[str, Any]], total: int) -> list[str]:
    """With fewer servers than the design needs, let one host serve DNS and sites, and share the control host with monitoring."""
    notes: list[str] = []
    needed = lambda: sum(1 for p in places if p["need"] == "needed")  # noqa: E731
    if not total or needed() <= total:
        return notes
    merged = 0
    for dns in [p for p in places if p["role"] == "dns" and p["need"] == "needed"]:
        if needed() <= total:
            break
        edge = next((p for p in places if p["role"] == "edge" and p["location"] == dns["location"] and p["need"] == "needed"), None)
        if edge is None:
            continue
        edge.update(role="dns-edge", hardware=_hardware("dns-edge"), stage=min(edge["stage"], dns["stage"]), id=f"dns-edge-{edge['location']}-{edge['id'].rsplit('-', 1)[-1]}")
        places.remove(dns)
        merged += 1
    if merged:
        notes.append(f"{merged} host(s) run DNS and sites together because you have {total} server(s). Split them when you add servers: choose the design again.")
    if needed() > total:
        monitoring = next((p for p in places if p["role"] == "monitoring" and p["need"] == "needed"), None)
        if monitoring is not None:
            monitoring["need"] = "optional"
            notes.append("Monitoring shares the control host until you have a server for it (configure-monitoring --mode colocated).")
    if needed() > total:
        notes.append(f"The design needs {needed()} servers at least and you named {total}. Fleet shows the places anyway.")
    return notes


def _existing_places(state: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    standby = (state.get("ha") or {}).get("standby")
    for name, node in sorted(state["nodes"].items()):
        if not node.get("enabled", True):
            continue
        purpose = node.get("database_member") or ("standby" if name == standby else "")
        role = node["role"]
        hardware = _hardware(role) if role in design_templates.load()["hardware"] else {}
        out.append({"id": name, "role": role, "purpose": purpose, "region": node["region"], "location": node["location"], "need": "needed", "stage": 1,
                    "hardware": hardware, "source": "Running in your fleet.", "node": name, "skipped": False})
    return out


def _expansion(state: dict[str, Any], answers: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """The running fleet as places, then the new places: new cities, more hosts, and a spare for what has none."""
    if not state["nodes"]:
        raise ValidationError("There is no fleet to expand yet. Choose another design, or add your first node.")
    places = _existing_places(state)
    notes: list[str] = []
    edge_role = "dns-edge" if any(n["role"] == "dns-edge" for n in state["nodes"].values()) else "edge"
    present = {n["location"] for n in state["nodes"].values()}
    hubs = any(n["role"] == "hub" for n in state["nodes"].values())
    counts: dict[str, int] = {}

    def add(role: str, region: str, location: str, need: str, stage: int, source: str, purpose: str = "") -> None:
        group = {"role": role, "purpose": purpose}
        key = "-".join(part for part in (role, purpose, location or "new") if part)
        counts[key] = counts.get(key, 0) + 1
        place = _place(group, region, location or "new", counts[key], need=need, stage=stage, source=source)
        place["location"] = location
        taken = {p["id"] for p in places} | set(state["nodes"])
        while place["id"] in taken:
            counts[key] += 1
            place["id"] = f"{key}-{counts[key]}"
        places.append(place)

    regions = parse_regions(answers["regions"]) if answers["regions"] != DEFAULT_ANSWERS["regions"] else []
    known_regions = {n["region"] for n in state["nodes"].values()}
    for region, cities in regions:
        for city in cities:
            if city in present:
                continue
            add(edge_role, region, city, "needed", 2, "Another city: a PoP with one host.")
            add(edge_role, region, city, "optional", 3, "Capacity formulas: N+1 hosts in a PoP.")
            present.add(city)
        if hubs and region not in known_regions:
            for index in range(topology.MINIMUM_HUBS_PER_REGION):
                add("hub", region, cities[index % len(cities)], "needed", 2, "Review rule hub-per-region.")
            known_regions.add(region)
    edges = sorted({(n["region"], n["location"]) for n in state["nodes"].values() if n["role"] in EDGE_ROLES})
    for index in range(answers["add_hosts"]):
        if not edges:
            break
        region, city = edges[index % len(edges)]
        add(edge_role, region, city, "needed", 3, "More capacity, as you asked.")
    # Spares: what the review would ask for, and a control standby, which no rule demands.
    for finding in topology.review(state)["findings"]:
        suggestion = finding["suggest"]
        if not suggestion or finding["rule"] in {"control-standby-location", "monitoring-off-edge"}:
            continue
        for _ in range(finding["gap"]):
            add(suggestion["role"], suggestion["region"], suggestion["location"] or "", "needed", 2, f"Review rule {finding['rule']}: {finding['title']}.")
    controls = [n for n in state["nodes"].values() if n["role"] == "control" and n.get("enabled", True)]
    database = any(n["role"] == "database" for n in state["nodes"].values())
    if len(controls) == 1 and not database:
        other = next((n for n in sorted(state["nodes"].values(), key=lambda n: n["name"]) if n["location"] != controls[0]["location"]), None)
        add("control", other["region"] if other else controls[0]["region"], other["location"] if other else "", "optional", 2,
            "A spare for the control node (Place each role).", purpose="standby")
    if len(places) == len(_existing_places(state)):
        notes.append("Nothing is missing: name a new city, or a number of hosts to add.")
    return places, notes


def build(template_id: str, answers: dict[str, Any], state: dict[str, Any] | None = None) -> dict[str, Any]:
    """The design a template gives for these answers. Deterministic: the same input gives the same places in the same order."""
    template = design_templates.template(template_id)
    answers = normalize_answers({**answers, "goal": template_id})
    notes: list[str] = []
    if template_id == "expand":
        places, notes = _expansion(state or {"nodes": {}}, answers)
    else:
        regions = parse_regions(answers["regions"])
        cities = _interleaved(regions)
        if len(cities) < template["min_locations"]:
            raise ValidationError(f"{template['title']} needs at least {template['min_locations']} cities; you named {len(cities)}")
        places, counts = [], {}
        for group in template["groups"]:
            places += _group_places(group, regions, counts)
        _capacity_places(places, answers, regions, counts)
        notes = _combine(places, answers["servers_total"])
    order = {key: index for index, key in enumerate(("control", "dns-edge", "dns", "edge", "database", "application", "object-store", "clickhouse-keeper", "clickhouse", "hub", "monitoring"))}
    places.sort(key=lambda p: (p["stage"], p["need"] != "needed", order.get(p["role"], len(order)), p["purpose"] != ""))
    limit = design_templates.load()["place_limit"]
    if len(places) > limit:
        raise ValidationError(f"This design has {len(places)} places; Fleet supports {limit}. Name fewer cities.")
    if answers["survive"] == "provider":
        notes.append("Surviving the loss of a provider needs hosts from at least two providers. Label each server with its provider.")
    return {"template": template_id, "title": template["title"], "answers": answers, "places": places, "notes": notes}


# -- filling places with the nodes of the fleet -------------------------------------------------------------
def _fits(place: dict[str, Any], name: str, node: dict[str, Any], standby: str | None) -> bool:
    if node["role"] != place["role"] or not node.get("enabled", True):
        return False
    if place["role"] == "database":
        return node.get("database_member", "") == place["purpose"]
    if place["role"] == "control":
        return (name == standby) == (place["purpose"] == "standby")
    return True


def fill(places: list[dict[str, Any]], state: dict[str, Any]) -> list[dict[str, Any]]:
    """The places with their nodes: the assignments kept, then every other node placed where it fits best (exact location first)."""
    out = copy.deepcopy(places)
    standby = (state.get("ha") or {}).get("standby")
    claimed: set[str] = set()
    for place in out:
        node = state["nodes"].get(place["node"]) if place["node"] else None
        if node is None or node["role"] != place["role"] or place["node"] in claimed:
            place["node"] = None
        else:
            claimed.add(place["node"])
            place["skipped"] = False
    for match in (lambda p, n: p["location"] == n["location"], lambda p, n: p["region"] == n["region"], lambda p, n: True):
        for name, node in sorted(state["nodes"].items()):
            if name in claimed:
                continue
            place = next((p for p in out if p["node"] is None and not p["skipped"] and _fits(p, name, node, standby) and match(p, node)), None)
            if place is not None:
                place["node"] = name
                claimed.add(name)
    return out


def outside(places: list[dict[str, Any]], state: dict[str, Any]) -> list[str]:
    """Nodes of the fleet that the design has no place for. Fleet leaves them as they are."""
    used = {p["node"] for p in places if p["node"]}
    return sorted(name for name in state["nodes"] if name not in used)


def states(places: list[dict[str, Any]], installed: set[str], journal: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Each place with its state, from what Fleet knows: the inventory, the installed hosts, and an unfinished node change."""
    busy = journal["node"] if journal and journal.get("status") in {"running", "failed"} and journal.get("action") == "add" else None
    for place in places:
        if place["node"] is None:
            place["state"] = "skipped" if place["skipped"] else "free"
        elif place["node"] == busy:
            place["state"] = "installing"
        else:
            place["state"] = "in-service" if place["node"] in installed else "assigned"
    return places


def current_stage(places: list[dict[str, Any]]) -> int | None:
    """The first stage with a needed place that is not in service and not skipped; None when the design is complete."""
    open_stages = [p["stage"] for p in places if p["need"] == "needed" and p["state"] not in {"in-service", "skipped"}]
    return min(open_stages) if open_stages else None


def install_commands(place: dict[str, Any], node: str, *, control_installed: bool) -> list[str]:
    """The existing commands that install this node. `topology` itself installs nothing."""
    cli = topology.CLI
    if place["role"] == "control":
        return [f"{cli} control add-standby <address> --name {node}"] if place["purpose"] == "standby" else [f"{cli} setup", f"{cli} deploy"]
    if place["role"] == "database":
        return [f"{cli} database plan --change enable", f"{cli} database enable"]
    steps = []
    if not control_installed:
        steps.append(f"{cli} deploy")
    else:
        extra = " --country <CC> --continent <XX>" if place["role"] in EDGE_ROLES else ""
        steps.append(f"{cli} node add --node {node}{extra}")
    path = next((p for p in topology.INSTALL_PATHS if p["role"] == place["role"]), None)
    if path and path["then"]:
        steps.append(f"{cli} {path['then'].replace('<node>', node)}")
    return steps


# -- the finished design and the review -------------------------------------------------------------------------
def simulate(places: list[dict[str, Any]], state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The fleet as it would be with every place filled: real nodes where a place has one, stand-ins elsewhere."""
    nodes: dict[str, dict[str, Any]] = {}
    hardware: dict[str, dict[str, Any]] = {}
    standby = active = None
    number = 0
    for place in places:
        if place["skipped"] and not place["node"]:
            continue
        real = state["nodes"].get(place["node"]) if place["node"] else None
        if real is not None:
            name, node = place["node"], copy.deepcopy(real)
        else:
            number += 1
            name = place["id"] if place["id"] not in state["nodes"] else f"{place['id']}-planned"
            node = {"name": name, "role": place["role"], "region": place["region"], "location": place["location"] or f"new-{number}",
                    "pop": name, "hostname": f"{name}.example.invalid", "public_ipv4": f"198.18.{number // 250}.{number % 250 + 1}", "public_ipv6": None,
                    "enabled": True, "draining": False, "private_address": f"10.200.{number // 250}.{number % 250 + 1}"}
            if place["role"] == "database":
                node["database_member"] = place["purpose"]
            hardware[name] = {"cpu_cores": place["hardware"].get("vcpu"), "mem_total_mb": place["hardware"].get("memory_gb", 0) * 1024}
        nodes[name] = node
        if place["role"] == "control":
            if place["purpose"] == "standby":
                standby = name
            elif active is None:
                active = name
    features = copy.deepcopy(state.get("features", {}))
    monitor = next((n for n, v in sorted(nodes.items()) if v["role"] == "monitoring"), None)
    if monitor:
        features["monitoring"] = {"mode": "dedicated", "host": monitor}
    features.setdefault("monitoring", {"mode": "disabled", "host": None})
    features.setdefault("logs", {"mode": "disabled", "host": None})
    if any(v["role"] == "object-store" for v in nodes.values()):
        features["object_store"] = {**features.get("object_store", {}), "mode": "distributed"}
    servers = sorted(n for n, v in nodes.items() if v["role"] == "clickhouse")
    keepers = sorted(n for n, v in nodes.items() if v["role"] == "clickhouse-keeper")
    if servers and keepers:
        features["clickhouse_cluster"] = {"replicas": {n: index // 2 + 1 for index, n in enumerate(servers)}, "keepers": {n: i + 1 for i, n in enumerate(keepers)}, "seed": servers[0]}
    simulated = {**state, "global": {"operator_domain": "ops.example.invalid", "platform_domain": "cdn.example.invalid", **state.get("global", {})},
                 "features": features, "nodes": nodes}
    if standby and active:
        simulated["ha"] = {"mode": "two-node", "active": active, "standby": standby}
    dns = [n for n, p in ((p["node"] or p["id"], p) for p in places if not (p["skipped"] and not p["node"])) if n in nodes and p["role"] in DNS_ROLES]
    if not simulated["global"].get("nameservers") and dns:
        second = next((n for n in dns[1:] if nodes[n]["location"] != nodes[dns[0]]["location"]), dns[-1])
        simulated["global"] = {**simulated["global"], "nameservers": {"ns1": dns[0], "ns2": second}}
    return simulated, hardware


def review_design(design: dict[str, Any], places: list[dict[str, Any]], state: dict[str, Any], hardware: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """The topology review of the finished design."""
    simulated, assumed = simulate(places, state)
    # Which path two hosts get is known once they exist, so a design on paper says nothing about encryption between them.
    later = {"unencrypted-data-path": "Hosts that do not exist yet have no path. `network plan` shows the path of every pair."}
    return topology.review(simulated, {**assumed, **(hardware or {})}, None, not_wanted={**not_wanted(design, simulated), **later})


def not_wanted(design: dict[str, Any], state: dict[str, Any]) -> dict[str, str]:
    """Review rules this design does not apply to, as long as the fleet has nothing they would check."""
    template = design_templates.template(design["template"])
    rules = template.get("not_applicable", {})
    return {rule: reason for rule, reason in rules.items() if not (rule == "edge-pops" and any(n["role"] in EDGE_ROLES for n in state["nodes"].values()))}


# -- what survives, and what a partial build can do -------------------------------------------------------------
def survival(places: list[dict[str, Any]], unit: str) -> list[dict[str, Any]]:
    """What still works when one part is lost. `unit` is `id` (one host) or `location`. The worst case over every part."""
    parts = sorted({p[unit] for p in places if p[unit]})

    def left(lost: str) -> list[dict[str, Any]]:
        return [p for p in places if p[unit] != lost]

    def always(check: Any) -> bool:
        return bool(parts) and all(check(left(part)) for part in parts)

    dns = any(p["role"] in DNS_ROLES for p in places)
    edges = any(p["role"] in EDGE_ROLES for p in places)
    out = []
    if dns:
        ok = always(lambda rest: any(p["role"] in DNS_ROLES for p in rest))
        out.append({"what": "DNS answers", "ok": ok, "detail": "Another DNS host answers." if ok else "Domains stop resolving."})
    if edges:
        ok = always(lambda rest: any(p["role"] in EDGE_ROLES for p in rest))
        out.append({"what": "Websites are served", "ok": ok, "detail": "Another PoP serves, after DNS caches expire." if ok else "Sites stop."})
    standby = any(p["role"] == "control" and p["purpose"] == "standby" for p in places)
    cluster = any(p["role"] == "database" and p["purpose"] == "witness" for p in places)
    ok = (standby or cluster) and always(lambda rest: any(p["role"] in {"control", "database"} and p["purpose"] in {"standby", ""} for p in rest))
    detail = ("The standby is promoted by you." if standby else "The database fails over on its own.") if ok else "Changes stop until you restore. DNS and sites keep serving."
    out.append({"what": "Configuration changes", "ok": ok, "detail": detail})
    return out


def describe(design: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """One column of the comparison: servers per role, locations, hardware, what survives, and what is not covered."""
    template = design_templates.template(design["template"])
    places = fill(design["places"], state)
    roles: dict[str, dict[str, Any]] = {}
    for place in places:
        key = f"{place['role']}|{place['purpose']}"
        row = roles.setdefault(key, {"role": place["role"], "purpose": place["purpose"], "title": place_title(place), "needed": 0, "total": 0,
                                     "hardware": place["hardware"], "source": place["source"]})
        row["total"] += 1
        row["needed"] += place["need"] == "needed"
        if place["source"].startswith("Estimate"):
            row["source"] = place["source"]
    needed = sum(1 for p in places if p["need"] == "needed")
    gaps = [f["message"] for f in review_design(design, places, state)["findings"]]
    accepted = template.get("accepts", {})
    notes = [*template["not_covered"], *design["notes"], *gaps, *[v for k, v in accepted.items() if not any(v in g for g in gaps)]]
    return {"template": design["template"], "title": design["title"], "for": template["for"], "production": template["production"], "needed": needed, "total": len(places),
            "locations": sorted({p["location"] for p in places if p["location"]}), "roles": list(roles.values()),
            "host": survival(places, "id"), "location": survival(places, "location"), "not_covered": notes,
            "stages": template.get("stages", design_templates.load()["stages"])}


def candidates(answers: dict[str, Any], state: dict[str, Any]) -> list[str]:
    """The goal the owner picked, then the designs its template compares it with."""
    goal = normalize_answers(answers)["goal"]
    template = design_templates.template(goal)
    names = [goal, *template["compare"]]
    if state["nodes"] and goal != "expand":
        names.append("expand")
    return names[:MAX_COMPARED]


def suggest(answers: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Up to three designs side by side. A template the answers cannot build is named with the reason."""
    answers = normalize_answers(answers)
    designs, refused = [], []
    for name in candidates(answers, state):
        try:
            design = build(name, {**answers, "goal": name}, state)
        except ValidationError as exc:
            refused.append({"template": name, "title": design_templates.template(name)["title"], "reason": str(exc)})
            continue
        designs.append(describe(design, state))
    return {"answers": answers, "designs": designs, "refused": refused, "proposed_counts": design_templates.load()["status"] == "proposed"}


def changes(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> dict[str, list[str]]:
    """What a changed design differs in. Nodes that lose their place keep running."""
    before, after = {p["id"]: p for p in old}, {p["id"]: p for p in new}
    return {"added": [i for i in after if i not in before], "removed": [i for i in before if i not in after],
            "unplaced_nodes": sorted({p["node"] for p in old if p["node"]} - {p["node"] for p in new if p["node"]})}


def carry_over(old: list[dict[str, Any]], new: list[dict[str, Any]], state: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep every assignment and skip of the old design where the new one still has a place for it."""
    kept = {p["id"]: p for p in old}
    taken: set[str] = set()
    for place in new:
        before = kept.get(place["id"])
        if before is None:
            continue
        place["skipped"] = before["skipped"]
        if before["node"] and before["node"] in state["nodes"] and state["nodes"][before["node"]]["role"] == place["role"] and before["node"] not in taken:
            place["node"] = before["node"]
            taken.add(before["node"])
    for place in new:
        if place["node"] in taken and kept.get(place["id"]) is None:
            place["node"] = None
    return fill(new, state)


# -- the best place for one server ------------------------------------------------------------------------------
def propose(design: dict[str, Any], places: list[dict[str, Any]], state: dict[str, Any], server: dict[str, Any]) -> dict[str, Any]:
    """Which free place a server fits best, why, and what choosing each place would break.

    `server` has `location`, `region`, `provider`, and, when Fleet read its hardware, `cpu_cores` and `memory_gb`.
    The order is the same for the same input: a host that is too small last, then the server's location, needed places
    before optional ones, the earliest stage, another provider than the partner when the design must survive one, the
    least unused memory, and the order of the design.
    """
    free = [p for p in places if p["node"] is None and not p["skipped"]]
    if not free:
        return {"place": None, "reason": "Every place of the design is filled or skipped.", "warnings": [], "ranked": []}
    cores, memory = server.get("cpu_cores"), server.get("memory_gb")
    location, region, provider = slug(server.get("location") or ""), slug(server.get("region") or ""), server.get("provider") or ""

    def short(p: dict[str, Any]) -> bool:
        return bool((cores and cores < p["hardware"].get("minimum_vcpu", 0)) or (memory and memory < p["hardware"].get("minimum_memory_gb", 0)))

    def distance(p: dict[str, Any]) -> int:
        if not p["location"] or p["location"] == location or not location:
            return 0
        return 1 if region and p["region"] == region else 2

    def shares_provider(p: dict[str, Any]) -> bool:
        if not provider or design["answers"]["survive"] != "provider":
            return False
        partners = [q["node"] for q in places if q["node"] and q["role"] == p["role"]]
        return any(state["nodes"].get(n, {}).get("provider") == provider for n in partners)

    order = {p["id"]: index for index, p in enumerate(places)}
    ranked = sorted(free, key=lambda p: (short(p), distance(p), p["need"] != "needed", p["stage"], shares_provider(p),
                                         max(0, (memory or 0) - p["hardware"].get("minimum_memory_gb", 0)), order[p["id"]]))
    best = ranked[0]
    return {"place": best["id"], "reason": _reason(best, places, server, short(best), distance(best)),
            "warnings": warnings_for(design, places, state, best["id"], server),
            "ranked": [{"id": p["id"], "title": place_title(p), "location": p["location"], "stage": p["stage"], "need": p["need"], "too_small": short(p)} for p in ranked[:12]]}


def _reason(place: dict[str, Any], places: list[dict[str, Any]], server: dict[str, Any], short: bool, distance: int) -> str:
    where = f" in {place['location']}" if place["location"] else ""
    text = [f"{place_title(place)}{where} is the first open place in stage {place['stage']}" if place["need"] == "needed" else f"{place_title(place)}{where} is a free optional place"]
    if server.get("location") and distance == 0 and place["location"]:
        text.append(f"the server is in {slug(server['location'])}")
    elif server.get("location") and distance:
        text.append(f"the design has no free place in {slug(server['location'])}")
    if server.get("memory_gb") and server.get("cpu_cores"):
        text.append(f"its {server['cpu_cores']} CPU cores and {server['memory_gb']} GB of memory "
                    + ("are below the minimum for this role" if short else f"meet the minimum of {place['hardware']['minimum_vcpu']} and {place['hardware']['minimum_memory_gb']} GB"))
    else:
        text.append("Fleet has not read its hardware")
    waiting = [p for p in places if p["node"] is None and not p["skipped"] and p["need"] == "needed" and p["stage"] < place["stage"]]
    if waiting:
        where_else = sorted({p["location"] for p in waiting if p["location"]})
        text.append(f"{len(waiting)} earlier place(s) still wait for a server" + (f" in {', '.join(where_else)}" if where_else else ""))
    return "; ".join(text) + "."


def warnings_for(design: dict[str, Any], places: list[dict[str, Any]], state: dict[str, Any], place_id: str, server: dict[str, Any]) -> list[str]:
    """The review findings that placing this server there would add to the finished design."""
    index = next((i for i, p in enumerate(places) if p["id"] == place_id), None)
    if index is None:
        raise ValidationError(f"The design has no place {place_id}")
    place = places[index]
    baseline = {f["rule"] for f in review_design(design, places, state)["findings"]}
    name = slug(server.get("name") or "") or "new-server"
    name = name if name not in state["nodes"] else f"{name}-candidate"
    node = {"name": name, "role": place["role"], "region": slug(server.get("region") or "") or place["region"],
            "location": slug(server.get("location") or "") or place["location"] or "new-server", "pop": name, "hostname": f"{name}.example.invalid",
            "public_ipv4": "198.19.0.1", "public_ipv6": None, "enabled": True, "draining": False, "database_member": place["purpose"] if place["role"] == "database" else None}
    if server.get("provider"):
        node["provider"] = server["provider"]
    trial = copy.deepcopy(places)
    trial[index]["node"] = name
    with_server = {**state, "nodes": {**state["nodes"], name: node}}
    hardware = {name: {"cpu_cores": server.get("cpu_cores"), "mem_total_mb": int((server.get("memory_gb") or 0) * 1024) or None}}
    after = review_design(design, trial, with_server, hardware)["findings"]
    return [f"{f['title']}: {f['message']}" for f in after if f["rule"] not in baseline]


def progress(places: list[dict[str, Any]], stages: dict[str, str]) -> list[dict[str, Any]]:
    """For each stage: how many places are in service, what the platform can do then, and what is still missing."""
    out = []
    for key, title in sorted(stages.items()):
        mine = [p for p in places if str(p["stage"]) == key]
        if not mine:
            continue
        done = [p for p in places if p["state"] == "in-service" and p["stage"] <= int(key)]
        missing = [f"{place_title(p)} in {p['location'] or 'a new location'}" for p in mine if p["need"] == "needed" and p["state"] not in {"in-service", "skipped"}]
        out.append({"stage": int(key), "title": title, "in_service": sum(p["state"] == "in-service" for p in mine), "places": len(mine), "missing": missing,
                    "can": _can(done)})
    return out


def _can(places: list[dict[str, Any]]) -> list[str]:
    roles = {p["role"] for p in places}
    dns = [p for p in places if p["role"] in DNS_ROLES]
    edges = [p for p in places if p["role"] in EDGE_ROLES]
    out = []
    if "control" in roles:
        out.append("Manage domains in the panels and API.")
    if dns:
        out.append(f"Answer DNS from {len(dns)} host(s)" + (" in one location." if len({p['location'] for p in dns}) == 1 else "."))
    if edges and "control" in roles:
        cities = sorted({p["location"] for p in edges})
        out.append(f"Serve websites from {', '.join(cities)}.")
    if any(p["purpose"] == "standby" for p in places if p["role"] == "control"):
        out.append("Survive the loss of the control host with a manual promotion.")
    return out
