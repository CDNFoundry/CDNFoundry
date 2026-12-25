"""The design engine: every template passes the topology review, filling is deterministic, and nothing installs or removes a node."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import database_cluster, design, design_templates  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402

TEMPLATES = [t["id"] for t in design_templates.load()["templates"] if t["id"] != "expand"]
CITIES = "eu:frankfurt,amsterdam,paris"


def empty() -> dict[str, Any]:
    return {"global": {"operator_domain": "ops.example.net", "platform_domain": "cdn.example.net"}, "features": {"monitoring": {"mode": "disabled", "host": None}, "logs": {"mode": "disabled", "host": None}}, "nodes": {}}


def node(name: str, role: str, region: str = "eu", location: str = "frankfurt", **extra: Any) -> dict[str, Any]:
    number = sum(ord(c) for c in name) % 200 + 1
    return {"name": name, "role": role, "region": region, "location": location, "pop": name, "hostname": f"{name}.example.net", "public_ipv4": f"192.0.2.{number}",
            "public_ipv6": None, "enabled": True, "draining": False, **extra}


def places_of(template: str, **answers: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    built = design.build(template, {"regions": CITIES, **answers}, empty())
    return built, built["places"]


@pytest.mark.parametrize("template", TEMPLATES)
@pytest.mark.parametrize("size", ["minimum", "recommended"])
def test_every_template_passes_the_topology_review_at_both_sizes(template: str, size: str) -> None:
    built, places = places_of(template)
    if size == "minimum":
        places = [p for p in places if p["need"] == "needed"]
    result = design.review_design(built, places, empty())
    accepted = set(design_templates.template(template).get("accepts", {}))
    assert [f["rule"] for f in result["findings"] if f["rule"] not in accepted] == []
    if size == "recommended":
        assert result["findings"] == []


@pytest.mark.parametrize("cities", ["eu:frankfurt,amsterdam", "eu:frankfurt,amsterdam;asia:singapore,tokyo,osaka", "eu:" + ",".join(f"city-{i}" for i in range(12))])
@pytest.mark.parametrize("template", ["small", "regional-ha", "multi-region", "anycast", "dns-only"])
def test_designs_pass_the_review_for_other_city_lists(template: str, cities: str) -> None:
    built = design.build(template, {"regions": cities}, empty())
    assert design.review_design(built, built["places"], empty())["findings"] == []
    needed = [p for p in built["places"] if p["need"] == "needed"]
    assert design.review_design(built, needed, empty())["findings"] == []


def test_the_same_input_gives_the_same_places_in_the_same_order() -> None:
    first = design.build("multi-region", {"regions": CITIES}, empty())
    assert first == design.build("multi-region", {"regions": CITIES}, empty())
    stages = [p["stage"] for p in first["places"]]
    assert stages == sorted(stages)
    assert first["places"][0]["id"] == "control-frankfurt-1"
    smallest = [p for p in first["places"] if p["stage"] == 1]
    assert {p["role"] for p in smallest} == {"control", "dns", "edge"}
    assert len({p["location"] for p in smallest if p["role"] == "dns"}) == 2


def test_the_database_design_is_one_fleet_accepts() -> None:
    built, places = places_of("many-domains")
    state = design.simulate(places, empty())[0]
    assert "ha" not in state
    assert database_cluster.refusal(state) is None


def test_stated_traffic_adds_estimated_edge_places() -> None:
    few = design.build("small", {"peak_rps": 500}, empty())["places"]
    many = design.build("small", {"peak_rps": 20000, "waf_share": 1}, empty())["places"]
    extra = [p for p in many if p["source"].startswith("Estimate")]
    assert len(many) > len(few) and extra and all(p["need"] == "needed" for p in extra)


def test_questions_have_defaults_and_refuse_nonsense() -> None:
    answers = design.normalize_answers({})
    assert answers == design.DEFAULT_ANSWERS
    for bad, message in [({"regions": " "}, "city"), ({"survive": "moon"}, "survive"), ({"peak_rps": "lots"}, "number"), ({"waf_share": 2}, "between"), ({"colour": "red"}, "Unknown answer"), ({"goal": "huge"}, "Unknown design")]:
        with pytest.raises(ValidationError, match=message):
            design.normalize_answers(bad)
    with pytest.raises(ValidationError, match="at least 3 cities"):
        design.build("many-domains", {"regions": "eu:frankfurt,amsterdam"}, empty())
    with pytest.raises(ValidationError, match="supports"):
        design.build("multi-region", {"peak_rps": 1000000}, empty())


def test_fewer_servers_in_total_put_dns_and_sites_on_one_host_and_say_when_to_split() -> None:
    built = design.build("multi-region", {"regions": "eu:frankfurt,amsterdam", "servers_total": 6}, empty())
    roles = [p["role"] for p in built["places"] if p["need"] == "needed"]
    assert "dns-edge" in roles and "Split them" in " ".join(built["notes"])
    assert design.review_design(built, built["places"], empty())["findings"] == []


def test_suggest_compares_up_to_three_designs_and_says_what_each_does_not_cover() -> None:
    result = design.suggest({"goal": "multi-region", "regions": "eu:frankfurt,amsterdam"}, empty())
    assert [d["template"] for d in result["designs"]] == ["multi-region", "regional-ha"]
    assert result["refused"][0]["template"] == "many-domains" and "3 cities" in result["refused"][0]["reason"]
    first = result["designs"][0]
    assert first["needed"] < first["total"] and first["not_covered"] and all(r["source"] for r in first["roles"])
    assert {row["what"] for row in first["location"]} == {"DNS answers", "Websites are served", "Configuration changes"}
    assert all(row["ok"] for row in first["location"])
    small = design.suggest({"goal": "small"}, empty())["designs"][0]
    assert not {row["what"]: row["ok"] for row in small["host"]}["Configuration changes"]
    assert len(design.suggest({"goal": "test"}, empty())["designs"]) == 3


def test_a_running_fleet_is_imported_into_the_places_exact_location_first() -> None:
    built = design.build("small", {}, empty())
    state = empty()
    state["nodes"] = {n["name"]: n for n in [node("ctl", "control", location="amsterdam"), node("pop-a", "dns-edge", location="amsterdam"),
                                              node("pop-b", "dns-edge", location="oslo"), node("spare", "usage")]}
    filled = design.fill(built["places"], state)
    by_node = {p["node"]: p for p in filled if p["node"]}
    assert by_node["pop-a"]["location"] == "amsterdam"
    assert by_node["pop-b"]["location"] == "frankfurt"
    assert design.outside(filled, state) == ["spare"]
    assert design.fill(filled, state) == filled


def test_a_partial_fleet_shows_states_stages_and_what_it_can_do() -> None:
    built = design.build("small", {}, empty())
    state = empty()
    state["nodes"] = {"control-1": node("control-1", "control"), "pop-1": node("pop-1", "dns-edge")}
    places = design.states(design.fill(built["places"], state), {"control-1"}, None)
    found = {p["node"]: p["state"] for p in places if p["node"]}
    assert found == {"control-1": "in-service", "pop-1": "assigned"}
    assert design.current_stage(places) == 1
    stage = design.progress(places, design_templates.load()["stages"])[0]
    assert stage["in_service"] == 1 and stage["can"] == ["Manage domains in the panels and API."] and len(stage["missing"]) == 2
    installing = design.states(places, {"control-1"}, {"action": "add", "node": "pop-1", "status": "failed"})
    assert {p["node"]: p["state"] for p in installing if p["node"]}["pop-1"] == "installing"


def test_a_changed_design_shows_the_difference_and_keeps_every_node() -> None:
    old = design.build("small", {}, empty())
    state = empty()
    state["nodes"] = {"control-1": node("control-1", "control"), "pop-1": node("pop-1", "dns-edge")}
    filled = design.fill(old["places"], state)
    filled[-1]["skipped"] = True
    new = design.build("multi-region", {"regions": "eu:frankfurt,amsterdam"}, empty())
    carried = design.carry_over(filled, new["places"], state)
    diff = design.changes(filled, carried)
    assert diff["added"] and diff["removed"]
    assert diff["unplaced_nodes"] == ["pop-1"]
    assert design.outside(carried, state) == ["pop-1"]
    assert list(state["nodes"]) == ["control-1", "pop-1"]
    again = design.carry_over(filled, copy.deepcopy(old["places"]), state)
    assert again == filled


def test_the_proposal_puts_a_new_server_in_the_first_open_place_of_its_city() -> None:
    built = design.build("small", {}, empty())
    state = empty()
    places = design.states(design.fill(built["places"], state), set(), None)
    big = design.propose(built, places, state, {"location": "amsterdam", "cpu_cores": 8, "memory_gb": 16})
    assert big["place"] == "dns-edge-amsterdam-1" and "amsterdam" in big["reason"] and big["warnings"] == []
    first = design.propose(built, places, state, {"cpu_cores": 8, "memory_gb": 16})
    assert first["place"] == "control-frankfurt-1"
    assert first == design.propose(built, places, state, {"cpu_cores": 8, "memory_gb": 16})
    tiny = design.propose(built, places, state, {"location": "frankfurt", "cpu_cores": 2, "memory_gb": 2})
    assert all(r["too_small"] for r in tiny["ranked"] if r["id"].startswith("control"))
    assert "below the minimum" in tiny["reason"] or tiny["ranked"][0]["too_small"] is False


def test_the_proposal_warns_when_the_choice_breaks_a_review_rule() -> None:
    built = design.build("small", {}, empty())
    state = empty()
    places = design.fill(built["places"], state)
    second = next(p["id"] for p in places if p["id"] == "dns-edge-amsterdam-1")
    warnings = design.warnings_for(built, places, state, second, {"location": "frankfurt", "cpu_cores": 8, "memory_gb": 16})
    assert any("location" in w for w in warnings)
    assert design.warnings_for(built, places, state, second, {"cpu_cores": 2, "memory_gb": 2})


def test_an_expansion_starts_from_the_running_fleet() -> None:
    state = empty()
    state["nodes"] = {n["name"]: n for n in [node("control-1", "control"), node("pop-1", "dns-edge")]}
    built = design.build("expand", {"regions": "eu:frankfurt,amsterdam;asia:singapore", "add_hosts": 1}, state)
    existing = [p for p in built["places"] if p["node"]]
    assert sorted(p["node"] for p in existing) == ["control-1", "pop-1"]
    new = [p for p in built["places"] if not p["node"]]
    assert {"amsterdam", "singapore"} <= {p["location"] for p in new}
    assert any(p["purpose"] == "standby" for p in new)
    assert any("Review rule" in p["source"] for p in new)
    assert design.review_design(built, built["places"], state)["findings"] == []
    with pytest.raises(ValidationError, match="no fleet"):
        design.build("expand", {}, empty())


def test_a_dns_only_design_does_not_ask_for_a_pop_until_there_is_one() -> None:
    built, places = places_of("dns-only")
    result = design.review_design(built, places, empty())
    assert result["ok"] and any(s["rule"] == "edge-pops" for s in result["skipped"])
    state = empty()
    state["nodes"] = {"e": node("e", "edge")}
    assert design.not_wanted(built, state) == {}


def test_the_designs_are_data_only() -> None:
    saved = json.loads(json.dumps(design.build("small", {}, empty())))
    assert saved["places"][0]["node"] is None
