"""The fleet map of Fleet web: every host by region and role, and the relations Fleet already knows between them.

Pure functions. The model comes from the sealed state, the live probe, the hardware Fleet last read, and the running
actions. A relation is drawn only when the configuration defines it (a heartbeat to the active control node, a hub of
the same region, a zone transfer from the primary, replication to the standby, telemetry to the monitoring host). A
line is current only while both ends were probed inside the freshness window. Heartbeat and telemetry lines join every
host to one other, so they start hidden and show for the selected host.
Nothing here measures traffic, and no volume is drawn.
"""
from __future__ import annotations

import html
from typing import Any

FRESH_FLOOR_SECONDS = 90
MAX_PER_CELL = 6
MAX_NODES = 60
HIDDEN_KINDS = {"heartbeat", "telemetry"}

TIERS: list[tuple[str, tuple[str, ...]]] = [
    ("Control", ("control", "application")), ("DNS", ("dns", "dns-edge")), ("Hubs", ("hub",)), ("Edges", ("edge",)),
    ("Services", ("object-store", "database", "usage", "monitoring", "observability", "clickhouse", "clickhouse-keeper")),
]
HEALTH_WORDS = {"online": "Online", "degraded": "Containers need attention", "offline": "Unreachable", "unknown": "Not probed"}
ACTIVITY_WORDS = {"live": "Current", "updating": "Fleet is working on it", "stale": "Stale", "failed": "Failed", "unknown": "Not probed"}
LINK_WORDS = {"heartbeat": "Heartbeat to control", "changelog": "Reads the change log from its hub", "zone": "Zone transfer from the primary",
              "replication": "Control replication to the standby", "telemetry": "Telemetry to the monitoring host"}
BOX_W, BOX_H, COL_GAP, ROW_GAP, LEFT, TOP, LANE_HEAD = 164, 44, 28, 10, 16, 8, 30


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def fresh_window(interval: int) -> int:
    """How old a probe may be and still count as current: two probe rounds, never less than 90 seconds."""
    return max(FRESH_FLOOR_SECONDS, 2 * interval)


def _disk_gb(inventory: dict[str, Any]) -> float | None:
    disks = inventory.get("disks") or []
    system = [d["total_gb"] for d in disks if d.get("label") == "system"]
    return round(sum(system), 1) if system else (max((d["total_gb"] for d in disks), default=None))


def _memory(mb: int | None) -> str:
    return "" if not mb else (f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb} MB")


def node_model(name: str, node: dict[str, Any], *, live: dict[str, Any] | None, check_ok: bool | None, inventory: dict[str, Any] | None,
               installed: bool, release: str, busy: bool, now: float, fresh: int, standby: bool) -> dict[str, Any]:
    if live:
        health = live["state"]
        probed = live.get("at")
    else:
        health = "unknown" if check_ok is None else ("online" if check_ok else "offline")
        probed = None
    inventory = inventory or {}
    return {
        "name": name, "role": node["role"], "region": node.get("region") or "global", "location": node.get("location") or "", "pop": node.get("pop") or name,
        "health": health, "health_word": HEALTH_WORDS[health], "current": probed is not None and now - probed <= fresh,
        "version": release if installed else "Not installed", "cores": inventory.get("cpu_cores"), "memory": _memory(inventory.get("mem_total_mb")),
        "disk_gb": _disk_gb(inventory), "busy": busy, "standby": standby, "enabled": node.get("enabled", True),
    }


def activity(a: dict[str, Any], b: dict[str, Any]) -> str:
    """The state of a relation between two hosts, in the order a reader should worry about it."""
    ends = (a, b)
    if any(n["health"] == "offline" for n in ends):
        return "failed"
    if any(n["health"] == "unknown" for n in ends):
        return "unknown"
    if any(not n["current"] for n in ends):
        return "stale"
    if any(n["busy"] for n in ends):
        return "updating"
    return "live"


def relations(state: dict[str, Any], models: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """Every relation the configuration defines between hosts that are in the map."""
    standby = (state.get("ha") or {}).get("standby")
    controls = sorted(n for n, m in models.items() if m["role"] == "control" and n != standby)
    primary = controls[0] if controls else None
    monitoring = (state.get("features", {}).get("monitoring") or {}).get("host")
    hubs: dict[str, list[str]] = {}
    for name, m in sorted(models.items()):
        if m["role"] == "hub":
            hubs.setdefault(m["region"], []).append(name)
    found: list[dict[str, str]] = []

    def add(kind: str, source: str, target: str) -> None:
        if source != target and source in models and target in models:
            found.append({"id": f"{kind}:{source}>{target}", "kind": kind, "from": source, "to": target})

    for name, m in sorted(models.items()):
        role = m["role"]
        if primary and role in {"edge", "dns-edge", "dns", "hub", "usage", "object-store"}:
            add("heartbeat", name, primary)
        if role in {"edge", "dns-edge"} and hubs.get(m["region"]):
            add("changelog", name, hubs[m["region"]][0])
        if primary and role in {"dns", "dns-edge"}:
            add("zone", name, primary)
        if monitoring and role != "monitoring" and name != monitoring:
            add("telemetry", name, monitoring)
    if standby and primary:
        add("replication", primary, standby)
    return found


def build(state: dict[str, Any], *, live: dict[str, dict[str, Any]], results: dict[str, bool], hardware: dict[str, dict[str, Any]],
          installed: set[str], busy: set[str], now: float, interval: int) -> dict[str, Any]:
    fresh = fresh_window(interval)
    standby = (state.get("ha") or {}).get("standby")
    release = state["global"].get("release") or ""
    models = {n: node_model(n, v, live=live.get(n), check_ok=results.get(n), inventory=hardware.get(n), installed=n in installed, release=release,
                            busy=n in busy, now=now, fresh=fresh, standby=n == standby) for n, v in sorted(state["nodes"].items())}
    links = relations(state, models)
    for link in links:
        link["activity"] = activity(models[link["from"]], models[link["to"]])
    return {"nodes": models, "links": links, "fresh_seconds": fresh}


def live_view(model: dict[str, Any]) -> dict[str, Any]:
    """What the page polls: only the parts that change, keyed by the ids the markup carries."""
    return {"nodes": {n: {"health": m["health"], "word": m["health_word"], "busy": m["busy"], "current": m["current"]} for n, m in model["nodes"].items()},
            "links": {link["id"]: link["activity"] for link in model["links"]}, "words": ACTIVITY_WORDS}


def layout(nodes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Region lanes top to bottom, role columns left to right. A cell over its bound shows a counted node for the rest."""
    lanes: dict[str, dict[int, list[str]]] = {}
    tier_of = {role: i for i, (_t, roles) in enumerate(TIERS) for role in roles}
    for name, m in nodes.items():
        lanes.setdefault(m["region"], {}).setdefault(tier_of[m["role"]], []).append(name)
    placed: dict[str, tuple[int, int]] = {}
    boxes: list[dict[str, Any]] = []
    lane_rects: list[dict[str, Any]] = []
    y = TOP + 22
    shown = 0
    for region in sorted(lanes):
        cells = lanes[region]
        rows = max(min(len(v), MAX_PER_CELL) + (1 if len(v) > MAX_PER_CELL else 0) for v in cells.values())
        lane_top = y
        for tier, names in sorted(cells.items()):
            x = LEFT + tier * (BOX_W + COL_GAP)
            names.sort()
            for row, name in enumerate(names[:MAX_PER_CELL]):
                if shown >= MAX_NODES:
                    break
                placed[name] = (x, y + LANE_HEAD + row * (BOX_H + ROW_GAP))
                shown += 1
            hidden = [n for n in names if n not in placed]
            if hidden:
                boxes.append({"hidden": hidden, "x": x, "y": y + LANE_HEAD + min(len(names), MAX_PER_CELL) * (BOX_H + ROW_GAP), "tier": TIERS[tier][0], "region": region})
        height = LANE_HEAD + rows * (BOX_H + ROW_GAP) + 6
        members = [n for names in cells.values() for n in names]
        down = sum(nodes[n]["health"] == "offline" for n in members)
        summary = ("1 host" if len(members) == 1 else f"{len(members)} hosts") + (f", {down} unreachable" if down else "")
        lane_rects.append({"region": region, "summary": summary, "y": lane_top - 4, "h": height})
        y += height + 14
    width = LEFT * 2 + len(TIERS) * BOX_W + (len(TIERS) - 1) * COL_GAP
    return {"placed": placed, "counted": boxes, "lanes": lane_rects, "width": width, "height": y}


def _edge_path(a: tuple[int, int], b: tuple[int, int]) -> str:
    ax, ay, bx, by = a[0], a[1] + BOX_H // 2, b[0], b[1] + BOX_H // 2
    if ax < bx:
        x1, x2 = ax + BOX_W, bx
    elif ax > bx:
        x1, x2 = ax, bx + BOX_W
    else:
        x1 = x2 = ax + BOX_W // 2
        ay, by = (a[1] + BOX_H, b[1]) if a[1] < b[1] else (a[1], b[1] + BOX_H)
        mid = (ay + by) / 2
        return f"M{x1} {ay} C{x1 - 40} {mid} {x2 - 40} {mid} {x2} {by}"
    mid = (x1 + x2) / 2
    return f"M{x1} {ay} C{mid} {ay} {mid} {by} {x2} {by}"


def _resources(m: dict[str, Any]) -> str:
    parts = [f"{m['cores']} cores" if m.get("cores") else "", m.get("memory") or "", f"{m['disk_gb']:g} GB disk" if m.get("disk_gb") else ""]
    return ", ".join(p for p in parts if p) or "Not read yet"


def detail_html(m: dict[str, Any], links: list[dict[str, str]]) -> str:
    mine = [link for link in links if m["name"] in (link["from"], link["to"])]
    rows = [("Role", m["role"] + (" (standby)" if m["standby"] else "")), ("Health", m["health_word"]), ("Version", m["version"]),
            ("Resources", _resources(m)), ("Region", m["region"]), ("Location", m["location"] or "Not set"), ("PoP", m["pop"])]
    facts = "".join(f"<div><dt>{esc(k)}</dt><dd>{esc(v)}</dd></div>" for k, v in rows)
    relation = "".join(f'<li data-link="{esc(link["id"])}">{esc(LINK_WORDS[link["kind"]])}: {esc(link["to"] if link["from"] == m["name"] else link["from"])}, '
                       f'<span class="link-word">{esc(ACTIVITY_WORDS[link["activity"]])}</span></li>' for link in mine) or "<li>No relation drawn for this host.</li>"
    return (f'<section class="map-detail" data-detail="{esc(m["name"])}" hidden><h3>{esc(m["name"])}</h3><dl class="facts">{facts}</dl>'
            f'<h4>Relations</h4><ul>{relation}</ul><a class="btn" href="/nodes/{esc(m["name"])}">Open the node page</a></section>')


def render(model: dict[str, Any]) -> str:
    """The map: toolbar, the SVG, a legend, and one hidden details block per host. Without scripts every host is still a link."""
    nodes, links = model["nodes"], model["links"]
    if not nodes:
        return '<p class="empty">No nodes yet. Add the control node on the Nodes page and the map draws it.</p>'
    lay = layout(nodes)
    placed = lay["placed"]
    out = []
    for lane in lay["lanes"]:
        out.append(f'<rect class="lane" x="4" y="{lane["y"]}" width="{lay["width"] - 8}" height="{lane["h"]}" rx="8"/><text class="lane-name" x="14" y="{lane["y"] + 19}">{esc(lane["region"])}<tspan class="lane-count" dx="8">{esc(lane["summary"])}</tspan></text>')
    for i, (title, _roles) in enumerate(TIERS):
        out.append(f'<text class="tier-name" x="{LEFT + i * (BOX_W + COL_GAP)}" y="{TOP + 8}">{esc(title)}</text>')
    drawn = [link for link in links if link["from"] in placed and link["to"] in placed]
    for link in drawn:
        word = f'{LINK_WORDS[link["kind"]]}: {link["from"]} to {link["to"]}, {ACTIVITY_WORDS[link["activity"]]}'
        out.append(f'<path class="link"{" hidden" if link["kind"] in HIDDEN_KINDS else ""} data-from="{esc(link["from"])}" data-to="{esc(link["to"])}" data-link="{esc(link["id"])}" data-kind="{link["kind"]}" data-activity="{link["activity"]}" d="{_edge_path(placed[link["from"]], placed[link["to"]])}"><title>{esc(word)}</title></path>')
    for name, (x, y) in placed.items():
        m = nodes[name]
        where = m["location"] if m["pop"] == name else m["pop"]
        sub = f'{m["role"]}{" (standby)" if m["standby"] else ""}{", " + where if where else ""}'
        out.append(
            f'<a class="node" href="/nodes/{esc(name)}" data-node="{esc(name)}" data-health="{m["health"]}"{" data-busy" if m["busy"] else ""} role="button" aria-label="{esc(name)}, {esc(m["role"])}, {esc(m["health_word"])}. Open details.">'
            f'<rect x="{x}" y="{y}" width="{BOX_W}" height="{BOX_H}" rx="6"/><circle class="dot" cx="{x + 14}" cy="{y + 15}" r="5"/>'
            f'<text class="n" x="{x + 28}" y="{y + 19}">{esc(name[:20])}</text><text class="s" x="{x + 14}" y="{y + 35}">{esc(sub[:26])}</text></a>')
    for cell in lay["counted"]:
        count = len(cell["hidden"])
        out.append(f'<a class="node counted" href="/inventory" aria-label="{count} more {esc(cell["tier"].lower())} hosts in {esc(cell["region"])}, listed on the Inventory page">'
                   f'<rect x="{cell["x"]}" y="{cell["y"]}" width="{BOX_W}" height="{BOX_H}" rx="6"/><text class="n" x="{cell["x"] + 14}" y="{cell["y"] + 26}">+{count} more {esc(cell["tier"].lower())}</text></a>')
    label = "Fleet map: " + ", ".join(f"{n} ({m['role']}, {m['health_word']})" for n, m in list(nodes.items())[:30]) + ("..." if len(nodes) > 30 else "")
    kinds = sorted({link["kind"] for link in drawn})
    toggles = "".join(f'<label class="check"><input type="checkbox" data-map-kind="{k}"{"" if k in HIDDEN_KINDS else " checked"}>{esc(LINK_WORDS[k])}</label>' for k in kinds)
    legend = "".join(f'<li><span class="key" data-activity="{a}" aria-hidden="true"></span>{esc(w)}</li>' for a, w in ACTIVITY_WORDS.items())
    tools = ('<div class="map-tools" role="toolbar" aria-label="Map controls">'
             '<button type="button" data-map-act="in" aria-label="Zoom in">+</button><button type="button" data-map-act="out" aria-label="Zoom out">-</button>'
             '<button type="button" data-map-act="reset">Reset view</button><button type="button" data-map-act="full" aria-pressed="false">Full screen</button>'
             '<span class="hint">Select a host for its details, and again to close them. Drag to pan.</span></div>')
    hidden_note = '<p class="hint">Some hosts are grouped into a counted box. Open Inventory for the full list.</p>' if lay["counted"] else ""
    return (f'<div class="fleet-map" data-testid="fleet-map" data-fresh="{model["fresh_seconds"]}">{tools}'
            f'<div class="map-body"><div class="map-view" tabindex="0" role="group" aria-label="Fleet map. Use the arrow keys to pan and plus and minus to zoom.">'
            f'<svg viewBox="0 0 {lay["width"]} {lay["height"]}" width="{lay["width"]}" height="{lay["height"]}" role="group" aria-label="{esc(label)}">{"".join(out)}</svg></div>'
            f'<aside class="map-side" aria-live="polite" aria-label="Host details" hidden><button type="button" class="map-close" data-map-close>Close</button>{"".join(detail_html(nodes[n], links) for n in placed)}</aside></div>'
            f'<ul class="map-legend" aria-label="Line states">{legend}</ul><div class="map-kinds">{toggles}</div>{hidden_note}</div>')
