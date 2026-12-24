"""The fleet map: the layout, the relations, and the activity states of every line."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import web_map as wm  # noqa: E402

NOW = 1_000_000.0


def node(role: str, region: str = "eu", pop: str | None = None) -> dict[str, Any]:
    return {"role": role, "region": region, "location": "fra", "pop": pop, "enabled": True}


def fleet(nodes: dict[str, dict[str, Any]], **top: Any) -> dict[str, Any]:
    return {"global": {"release": "v2.9.0"}, "features": {"monitoring": {"mode": "disabled", "host": None}}, "nodes": nodes, **top}


def probe(state: str = "online", age: int = 5) -> dict[str, Any]:
    return {"state": state, "at": NOW - age}


def model(state: dict[str, Any], live: dict[str, Any], busy: set[str] | None = None, hardware: dict[str, Any] | None = None) -> dict[str, Any]:
    return wm.build(state, live=live, results={}, hardware=hardware or {}, installed=set(state["nodes"]), busy=busy or set(), now=NOW, interval=60)


def links_by_kind(m: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    out: dict[str, list[dict[str, str]]] = {}
    for link in m["links"]:
        out.setdefault(link["kind"], []).append(link)
    return out


def full_fleet() -> dict[str, Any]:
    return fleet({"control-1": node("control"), "control-2": node("control"), "dns-1": node("dns"), "dns-edge-1": node("dns-edge", "as"),
                  "hub-eu": node("hub"), "edge-1": node("edge"), "edge-2": node("edge", "as"), "store-1": node("object-store"),
                  "usage-1": node("usage"), "mon-1": node("monitoring")},
                 ha={"standby": "control-2"}, features={"monitoring": {"mode": "dedicated", "host": "mon-1"}})


def test_every_known_relation_is_drawn_and_nothing_else() -> None:
    state = full_fleet()
    m = model(state, {n: probe() for n in state["nodes"]})
    kinds = links_by_kind(m)
    assert [(link["from"], link["to"]) for link in kinds["replication"]] == [("control-1", "control-2")]
    assert [(link["from"], link["to"]) for link in kinds["changelog"]] == [("edge-1", "hub-eu")]  # only an edge of the hub's region reads from it
    assert {link["from"] for link in kinds["zone"]} == {"dns-1", "dns-edge-1"} and {link["to"] for link in kinds["zone"]} == {"control-1"}
    assert {link["to"] for link in kinds["heartbeat"]} == {"control-1"}  # never to the standby
    assert {link["to"] for link in kinds["telemetry"]} == {"mon-1"} and "mon-1" not in {link["from"] for link in kinds["telemetry"]}
    assert all(link["activity"] == "live" for link in m["links"])


def test_no_monitoring_host_means_no_telemetry_line() -> None:
    state = fleet({"control-1": node("control"), "edge-1": node("edge")})
    assert "telemetry" not in links_by_kind(model(state, {"control-1": probe(), "edge-1": probe()}))


def test_a_stale_probe_stops_the_line_and_a_failed_host_marks_it_failed() -> None:
    state = fleet({"control-1": node("control"), "edge-1": node("edge"), "edge-2": node("edge")})
    m = model(state, {"control-1": probe(), "edge-1": probe(age=wm.fresh_window(60) + 1), "edge-2": probe("offline")})
    by = {link["from"]: link["activity"] for link in m["links"]}
    assert by == {"edge-1": "stale", "edge-2": "failed"}


def test_a_host_never_probed_is_not_current() -> None:
    state = fleet({"control-1": node("control"), "edge-1": node("edge")})
    assert model(state, {"control-1": probe()})["links"][0]["activity"] == "unknown"


def test_a_running_action_marks_its_host_updating_but_failure_wins() -> None:
    state = fleet({"control-1": node("control"), "edge-1": node("edge"), "edge-2": node("edge")})
    m = model(state, {"control-1": probe(), "edge-1": probe(), "edge-2": probe("offline")}, busy={"edge-1", "edge-2"})
    assert {link["from"]: link["activity"] for link in m["links"]} == {"edge-1": "updating", "edge-2": "failed"}


def test_the_freshness_window_is_two_probe_rounds_and_never_under_ninety_seconds() -> None:
    assert wm.fresh_window(15) == 90 and wm.fresh_window(60) == 120


def test_version_and_resources_come_from_what_fleet_already_read() -> None:
    state = fleet({"control-1": node("control")})
    hw = {"control-1": {"cpu_cores": 4, "mem_total_mb": 8192, "disks": [{"label": "system", "total_gb": 80.0}, {"label": "data", "total_gb": 200.0}]}}
    m = model(state, {"control-1": probe()}, hardware=hw)["nodes"]["control-1"]
    assert (m["version"], m["cores"], m["memory"], m["disk_gb"]) == ("v2.9.0", 4, "8.0 GB", 80.0)
    html = wm.render(model(state, {"control-1": probe()}, hardware=hw))
    assert "4 cores, 8.0 GB, 80 GB disk" in html and 'href="/nodes/control-1"' in html


def test_a_cell_over_its_bound_is_grouped_into_one_counted_node() -> None:
    nodes = {f"edge-{i:02d}": node("edge") for i in range(wm.MAX_PER_CELL + 5)}
    html = wm.render(model(fleet(nodes), {n: probe() for n in nodes}))
    assert "+5 more edges" in html and html.count('data-node="edge-') == wm.MAX_PER_CELL and html.count('class="node counted"') == 1


def test_the_whole_map_never_draws_more_than_the_node_bound() -> None:
    nodes = {f"edge-{r}-{i}": node("edge", f"r{r}") for r in range(20) for i in range(5)}
    html = wm.render(model(fleet(nodes), {}))
    assert html.count('data-node="edge-') <= wm.MAX_NODES


def test_lines_that_join_every_host_to_one_start_hidden_and_each_region_is_counted() -> None:
    state = fleet({"control-1": node("control"), "edge-1": node("edge"), "edge-2": node("edge")})
    html = wm.render(model(state, {"control-1": probe(), "edge-1": probe(), "edge-2": probe("offline")}))
    paths = [part.split(">")[0] for part in html.split("<path ")[1:]]
    assert paths and all((" hidden" in path) == ('data-kind="heartbeat"' in path or 'data-kind="telemetry"' in path) for path in paths)
    assert 'data-map-kind="heartbeat">' in html and "3 hosts, 1 unreachable" in html


def test_every_state_is_a_word_as_well_as_a_style() -> None:
    state = fleet({"control-1": node("control"), "edge-1": node("edge")})
    html = wm.render(model(state, {"control-1": probe(), "edge-1": probe("offline")}))
    for word in ("Failed", "Unreachable", "Current", "Stale", "Not probed", "Fleet is working on it"):
        assert word in html
    assert 'data-activity="failed"' in html and "Heartbeat to control: edge-1 to control-1, Failed" in html


def test_an_empty_fleet_says_so() -> None:
    assert "No nodes yet" in wm.render({"nodes": {}, "links": [], "fresh_seconds": 90})


def test_names_are_escaped() -> None:
    state = fleet({"<img src=x>": node("edge"), "control-1": node("control")})
    html = wm.render(model(state, {}))
    assert "<img src=x>" not in html


def test_the_poll_carries_only_state_by_name() -> None:
    state = fleet({"control-1": node("control"), "edge-1": node("edge")})
    view = wm.live_view(model(state, {"control-1": probe(), "edge-1": probe()}))
    assert set(view["nodes"]) == {"control-1", "edge-1"} and set(view["links"].values()) == {"live"}


def test_every_role_has_a_column_on_the_map():
    from cdnfoundry_fleet.state import ROLES

    assert ROLES <= {role for _title, roles in wm.TIERS for role in roles}
