"""The topology review: each rule on a passing and a failing inventory, the next node, and how every role is installed."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import node_lifecycle as plans  # noqa: E402
from cdnfoundry_fleet import topology  # noqa: E402
from cdnfoundry_fleet.state import ROLES  # noqa: E402


def node(name: str, role: str, region: str = "eu", location: str = "fra", ip: str | None = None, **extra: Any) -> dict[str, Any]:
    number = sum(ord(c) for c in name) % 200 + 1
    return {"name": name, "role": role, "region": region, "location": location, "pop": extra.pop("pop", name), "hostname": f"{name}.example.net",
            "public_ipv4": ip or f"192.0.2.{number}", "public_ipv6": None, "enabled": True, "draining": False, **extra}


def fleet(*nodes: dict[str, Any], features: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
    return {"global": {"operator_domain": "ops.example.net", "platform_domain": "cdn.example.net", **top.pop("global", {})},
            "features": {"monitoring": {"mode": "disabled", "host": None}, "logs": {"mode": "disabled", "host": None}, **(features or {})},
            "nodes": {n["name"]: n for n in nodes}, **top}


def good() -> dict[str, Any]:
    return fleet(node("control-1", "control"), node("dns-1", "dns-edge", "eu", "fra", ip="192.0.2.11"), node("dns-2", "dns-edge", "as", "sin", ip="192.0.2.12"),
                 node("mon-1", "monitoring"))


def rules(result: dict[str, Any]) -> list[str]:
    return [f["rule"] for f in result["findings"]]


def test_a_sound_design_has_no_findings_and_no_next_node() -> None:
    result = topology.review(good())
    assert result["ok"] and result["findings"] == [] and result["next_node"] is None
    assert topology.exit_code(result) == 0


def test_two_dns_nodes_are_needed() -> None:
    state = fleet(node("control-1", "control"), node("dns-1", "dns", ip="192.0.2.11"), node("edge-1", "edge", "as", "sin"), node("edge-2", "edge", "us", "iad"))
    found = [f for f in topology.review(state)["findings"] if f["rule"] == "dns-node-count"]
    assert len(found) == 1 and found[0]["severity"] == "error" and found[0]["nodes"] == ["dns-1"]
    assert found[0]["suggest"]["role"] == "dns-edge" and found[0]["suggest"]["location"] != "fra" and "add-node --node dns-edge-" in found[0]["command"]
    assert not [f for f in topology.review(good())["findings"] if f["rule"] == "dns-node-count"]


def test_ns1_and_ns2_in_one_location_are_an_error_with_a_move_when_another_node_exists() -> None:
    state = good()
    state["nodes"]["dns-2"]["location"] = "fra"
    state["nodes"]["dns-3"] = node("dns-3", "dns", "as", "sin", ip="192.0.2.13")
    state["global"]["nameservers"] = {"ns1": "dns-1", "ns2": "dns-2"}
    found = [f for f in topology.review(state)["findings"] if f["rule"] == "nameservers-locations"]
    assert len(found) == 1 and found[0]["severity"] == "error" and "fra" in found[0]["message"]
    assert found[0]["command"].endswith("node nameservers --ns1 192.0.2.11 --ns2 192.0.2.13")
    state["global"]["nameservers"] = {"ns1": "dns-1", "ns2": "dns-3"}
    assert not [f for f in topology.review(state)["findings"] if f["rule"] == "nameservers-locations"]


def test_ns1_and_ns2_in_one_location_ask_for_a_new_node_when_there_is_none_elsewhere() -> None:
    state = good()
    state["nodes"]["dns-2"]["location"] = "fra"
    state["nodes"]["edge-1"] = node("edge-1", "edge", "as", "sin")
    found = next(f for f in topology.review(state)["findings"] if f["rule"] == "nameservers-locations")
    assert found["suggest"]["role"] == "dns-edge" and found["suggest"]["location"] == "sin" and "--role dns-edge --region as --location sin" in found["command"]


def test_ns1_and_ns2_with_one_labelled_provider_are_a_warning_and_an_unlabelled_one_is_not_compared() -> None:
    state = good()
    state["nodes"]["dns-1"]["provider"] = state["nodes"]["dns-2"]["provider"] = "example-cloud"
    found = next(f for f in topology.review(state)["findings"] if f["rule"] == "nameservers-locations")
    assert found["severity"] == "warning" and "example-cloud" in found["message"]
    del state["nodes"]["dns-2"]["provider"]
    assert "nameservers-locations" not in rules(topology.review(state))


def pairs(*groups: tuple[str, str, str, str]) -> dict[str, Any]:
    entries = []
    for use, name, ip, _ in groups:
        entries.append({"hostname": name, "use": use, "shared": False, "addresses": [ip]})
    return {"ok": True, "configured": True, "nameservers": entries}


def test_the_two_names_of_a_customer_pair_must_not_share_a_location() -> None:
    state = good()
    state["nodes"]["dns-3"] = node("dns-3", "dns", "eu", "fra", ip="192.0.2.13")
    state["nodes"]["dns-4"] = node("dns-4", "dns", "as", "sin", ip="192.0.2.14")
    bad = pairs(("pair 1", "ns3.cdn.example.net", "192.0.2.11", ""), ("pair 1", "ns4.cdn.example.net", "192.0.2.13", ""))
    found = [f for f in topology.review(state, nameservers=bad)["findings"] if f["rule"] == "customer-pair-locations"]
    assert len(found) == 1 and "pair 1" in found[0]["message"] and found[0]["severity"] == "error" and "192.0.2.12" in found[0]["fix"]
    ok = pairs(("pair 1", "ns3.cdn.example.net", "192.0.2.11", ""), ("pair 1", "ns4.cdn.example.net", "192.0.2.14", ""))
    assert "customer-pair-locations" not in rules(topology.review(state, nameservers=ok))


def test_a_customer_pair_in_one_place_with_no_other_dns_node_asks_for_one() -> None:
    state = fleet(node("control-1", "control"), node("dns-1", "dns", "eu", "fra", ip="192.0.2.11"), node("dns-2", "dns", "eu", "fra", ip="192.0.2.12"), node("edge-1", "edge", "as", "sin"))
    bad = pairs(("pair 2", "ns5.cdn.example.net", "192.0.2.11", ""), ("pair 2", "ns6.cdn.example.net", "192.0.2.12", ""))
    found = next(f for f in topology.review(state, nameservers=bad)["findings"] if f["rule"] == "customer-pair-locations")
    assert found["suggest"]["location"] == "sin" and "add-node" in found["command"]


def test_an_address_that_is_no_dns_node_of_the_fleet_is_not_guessed_at() -> None:
    state = good()
    odd = pairs(("pair 1", "ns3.cdn.example.net", "198.51.100.7", ""), ("pair 1", "ns4.cdn.example.net", "192.0.2.11", ""))
    assert "customer-pair-locations" not in rules(topology.review(state, nameservers=odd))


def test_without_the_control_plane_only_the_pair_rule_is_skipped_and_it_says_so() -> None:
    state = good()
    state["nodes"]["dns-2"]["location"] = "fra"
    result = topology.review(state, nameservers=None, nameservers_error="connection refused")
    skipped = [s for s in result["skipped"] if s["rule"] != "hardware-minimum"]
    assert [s["rule"] for s in skipped] == ["customer-pair-locations"] and "connection refused" in skipped[0]["reason"]
    assert "nameservers-locations" in rules(result)
    empty = topology.review(state, nameservers={"ok": True, "configured": False, "nameservers": []})
    assert "pairs" in empty["skipped"][0]["reason"]


def test_a_shared_address_needs_two_locations_and_the_report_lists_its_nodes() -> None:
    state = good()
    state["global"]["shared_addresses"] = {"198.51.100.53": ["dns-1", "dns-2"]}
    result = topology.review(state)
    assert "shared-address-locations" not in rules(result)
    assert result["addresses"] == [{"address": "198.51.100.53", "nodes": ["dns-1", "dns-2"], "locations": ["fra", "sin"]}]
    state["nodes"]["dns-2"]["location"] = "fra"
    assert "shared-address-locations" in rules(topology.review(state))


def test_a_shared_name_in_two_locations_passes_the_name_rule() -> None:
    state = good()
    state["nodes"]["dns-3"] = node("dns-3", "dns", "as", "sin", ip="192.0.2.13")
    state["global"]["nameservers"] = {"ns1": "dns-1", "ns2": "dns-2"}
    state["global"]["shared_addresses"] = {"192.0.2.11": ["dns-1", "dns-3"], "192.0.2.12": ["dns-2", "dns-3"]}
    assert "nameservers-locations" not in rules(topology.review(state))


def test_two_pops_each_in_its_own_location() -> None:
    state = fleet(node("control-1", "control"), node("dns-1", "dns", ip="192.0.2.11"), node("dns-2", "dns", "as", "sin", ip="192.0.2.12"))
    found = next(f for f in topology.review(state)["findings"] if f["rule"] == "edge-pops")
    assert found["gap"] == 2 and found["suggest"]["role"] == "edge" and "--country <CC>" in found["suggest"]["then"]
    state["nodes"]["edge-1"] = node("edge-1", "edge", "eu", "fra")
    state["nodes"]["edge-2"] = node("edge-2", "edge", "eu", "fra")
    found = next(f for f in topology.review(state)["findings"] if f["rule"] == "edge-pops")
    assert "one location" in found["message"] and found["gap"] == 1
    state["nodes"]["edge-2"]["location"] = "ams"
    assert "edge-pops" not in rules(topology.review(state))


def test_hubs_are_checked_only_when_a_hub_is_used_and_two_are_needed_in_each_region_with_pops() -> None:
    state = good()
    state["nodes"]["edge-eu"] = node("edge-eu", "edge", "eu", "fra")
    state["nodes"]["edge-as"] = node("edge-as", "edge", "as", "sin")
    assert "hub-per-region" not in rules(topology.review(state))  # no hub at all: nothing is used
    state["nodes"]["hub-eu-1"] = node("hub-eu-1", "hub", "eu", "ams")
    found = [f for f in topology.review(state)["findings"] if f["rule"] == "hub-per-region"]
    assert {f["suggest"]["region"] for f in found} == {"eu", "as"} and {f["gap"] for f in found} == {1, 2}
    as_hub = next(f for f in found if f["suggest"]["region"] == "as")
    assert "--role hub --region as" in as_hub["command"] and "--draining" in as_hub["command"]
    state["nodes"]["hub-eu-2"] = node("hub-eu-2", "hub", "eu", "ams")
    state["nodes"]["hub-as-1"] = node("hub-as-1", "hub", "as", "sin")
    state["nodes"]["hub-as-2"] = node("hub-as-2", "hub", "as", "sin")
    assert "hub-per-region" not in rules(topology.review(state))
    state["nodes"]["hub-as-2"]["draining"] = True  # held out: it serves nobody yet
    assert "hub-per-region" in rules(topology.review(state))


def test_a_hub_on_a_pop_host_is_a_warning() -> None:
    state = good()
    state["nodes"]["edge-eu"] = node("edge-eu", "edge", "eu", "fra", pop="fra-pop")
    state["nodes"]["hub-eu-1"] = node("hub-eu-1", "hub", "eu", "fra", pop="fra-pop")
    state["nodes"]["hub-eu-2"] = node("hub-eu-2", "hub", "eu", "ams")
    found = next(f for f in topology.review(state)["findings"] if f["rule"] == "hub-not-on-pop")
    assert found["nodes"] == ["hub-eu-1"] and "update-node --node hub-eu-1 --pop hub-eu-1" in found["command"]


@pytest.mark.parametrize("feature,flag", [("monitoring", "configure-monitoring"), ("logs", "configure-logs")])
def test_the_monitoring_and_log_host_are_not_an_edge(feature: str, flag: str) -> None:
    state = good()
    state["nodes"]["edge-1"] = node("edge-1", "edge", "as", "sin")
    state["features"][feature] = {"mode": "dedicated" if feature == "monitoring" else "centralized", "host": "edge-1"}
    found = next(f for f in topology.review(state)["findings"] if f["rule"] == "monitoring-off-edge")
    assert found["nodes"] == ["edge-1"] and flag in found["command"] and "mon-1" in found["command"]
    del state["nodes"]["mon-1"]
    found = next(f for f in topology.review(state)["findings"] if f["rule"] == "monitoring-off-edge")
    assert found["suggest"]["role"] == "monitoring"
    state["features"][feature]["host"] = "control-1"
    assert "monitoring-off-edge" not in rules(topology.review(state))


def ha_state(standby_location: str, active_provider: str | None = None, standby_provider: str | None = None) -> dict[str, Any]:
    extra = {"provider": active_provider} if active_provider else {}
    standby_extra = {"provider": standby_provider} if standby_provider else {}
    state = fleet(node("control-1", "control", "eu", "fra", **extra), node("control-2", "control", "eu", standby_location, **standby_extra),
                  node("dns-1", "dns", ip="192.0.2.11"), node("dns-2", "dns", "as", "sin", ip="192.0.2.12"))
    state["ha"] = {"mode": "two-node", "active": "control-1", "standby": "control-2"}
    return state


def test_a_control_standby_belongs_in_another_location() -> None:
    assert "control-standby-location" not in rules(topology.review(ha_state("ams")))
    found = next(f for f in topology.review(ha_state("fra"))["findings"] if f["rule"] == "control-standby-location")
    assert found["severity"] == "error" and found["suggest"]["role"] == "control" and "control add-standby" in found["suggest"]["command"]
    provider = next(f for f in topology.review(ha_state("ams", "example-cloud", "example-cloud"))["findings"] if f["rule"] == "control-standby-location")
    assert provider["severity"] == "warning"
    assert "control-standby-location" not in rules(topology.review(ha_state("ams", "example-cloud", "other-cloud")))
    single = good()
    assert "control-standby-location" not in rules(topology.review(single))  # no standby configured: nothing to place


def store_state(count: int, locations: tuple[str, ...] = ("fra", "ams", "sin")) -> dict[str, Any]:
    state = good()
    for i in range(count):
        state["nodes"][f"store-{i + 1}"] = node(f"store-{i + 1}", "object-store", "eu", locations[i % len(locations)])
    state["features"]["object_store"] = {"mode": "distributed", "masters": []}
    return state


def test_a_distributed_object_store_needs_three_nodes_in_different_locations() -> None:
    assert "object-store-nodes" not in rules(topology.review(store_state(3)))
    found = next(f for f in topology.review(store_state(2))["findings"] if f["rule"] == "object-store-nodes")
    assert found["severity"] == "error" and found["gap"] == 1 and found["suggest"]["role"] == "object-store"
    one_place = next(f for f in topology.review(store_state(3, ("fra",)))["findings"] if f["rule"] == "object-store-nodes")
    assert one_place["severity"] == "warning" and "fra" in one_place["message"]
    single = good()
    single["features"]["object_store"] = {"mode": "enabled"}
    assert "object-store-nodes" not in rules(topology.review(single))


def test_hardware_below_the_documented_minimum_is_a_warning_and_unread_hosts_are_reported() -> None:
    state = good()
    hardware = {"control-1": {"cpu_cores": 2, "mem_total_mb": 3900}, "dns-1": {"cpu_cores": 4, "mem_total_mb": 7900}, "dns-2": {"cpu_cores": 4, "mem_total_mb": 7900}}
    result = topology.review(state, hardware)
    found = [f for f in result["findings"] if f["rule"] == "hardware-minimum"]
    assert [f["nodes"] for f in found] == [["control-1"]] and "2 CPU core(s), not 4" in found[0]["message"] and "4 GB of memory, not 8" in found[0]["message"]
    assert found[0]["command"].endswith("inventory --refresh --node control-1")
    skipped = next(s for s in result["skipped"] if s["rule"] == "hardware-minimum")
    assert "mon-1" in skipped["reason"]
    hardware["control-1"] = {"cpu_cores": 4, "mem_total_mb": 7800}  # 7.8 GB is an 8 GB host
    assert "hardware-minimum" not in rules(topology.review(state, hardware))
    hardware["dns-1"] = {"cpu_cores": 1, "mem_total_mb": 1900}  # a dns-edge host is held to the edge minimum
    assert [f["nodes"] for f in topology.review(state, hardware)["findings"] if f["rule"] == "hardware-minimum"] == [["dns-1"]]


def test_every_role_has_a_documented_minimum_and_a_small_hub_is_reported() -> None:
    assert set(topology.HARDWARE_MINIMUMS) == ROLES
    state = good()
    state["nodes"]["hub-1"] = node("hub-1", "hub", "eu", "ams")
    hardware = {"hub-1": {"cpu_cores": 1, "mem_total_mb": 1024}}
    found = [f for f in topology.review(state, hardware)["findings"] if f["rule"] == "hardware-minimum"]
    assert [f["nodes"] for f in found] == [["hub-1"]] and "(2 vCPU, 2 GB RAM)" in found[0]["message"]
    hardware["hub-1"] = {"cpu_cores": 2, "mem_total_mb": 1950}
    assert "hardware-minimum" not in rules(topology.review(state, hardware))


def test_the_next_node_is_the_one_that_closes_the_most_gaps_and_errors_come_first() -> None:
    state = fleet(node("control-1", "control"), node("dns-1", "dns", ip="192.0.2.11"))
    result = topology.review(state)
    assert result["findings"][0]["severity"] == "error"
    suggestion = result["next_node"]
    assert suggestion["role"] in {"dns-edge", "edge"} and suggestion["gap"] >= 1 and suggestion["closes"]
    assert suggestion["command"].startswith("scripts/cdnfoundry-fleet add-node --node ") and suggestion["then"].startswith("scripts/cdnfoundry-fleet node add --node ")
    # One DNS node closes two gaps (a second node, and ns1 and ns2 apart); two missing PoPs tie it, and the error wins the tie.
    assert (suggestion["role"], suggestion["gap"], suggestion["closes"]) == ("dns-edge", 2, ["dns-node-count", "nameservers-locations"])
    state["nodes"]["dns-2"] = node("dns-2", "dns", "as", "sin", ip="192.0.2.12")
    only_edges = topology.review(state)
    assert only_edges["next_node"]["role"] == "edge" and only_edges["next_node"]["gap"] == 2


def test_the_suggested_name_is_free_and_valid() -> None:
    state = fleet(node("control-1", "control"), node("dns-sin-1", "dns", "as", "sin"))
    for finding in topology.review(state)["findings"]:
        if finding["suggest"]:
            assert finding["suggest"]["name"] not in state["nodes"]
            assert re.fullmatch(r"[a-z][a-z0-9-]{1,62}", finding["suggest"]["name"])


def test_every_role_has_an_install_path_and_the_table_matches_the_node_lifecycle() -> None:
    assert {p["role"] for p in topology.INSTALL_PATHS} == ROLES
    for path in topology.INSTALL_PATHS:
        # An application node needs the private network it shares with the control node.
        state = fleet(node("control-1", "control", private_address="10.20.0.1"), node("target-1", path["role"], draining=True, private_address="10.20.0.2"), features={"object_store": {"mode": "distributed", "masters": []}, "dns_distribution": {"mode": "lightning_stream"}})
        plan = plans.plan_add(state, "target-1")
        assert (plan.refusal is None) == path["via_node_add"], (path["role"], plan.refusal)
    assert [p["role"] for p in topology.INSTALL_PATHS if not p["via_node_add"]] == ["control", "database", "usage"]


def test_database_members_that_share_a_location_are_reported() -> None:
    state = good()
    state["nodes"]["db-1"] = node("db-1", "database", "eu", "fra", database_member="standby")
    state["nodes"]["db-2"] = node("db-2", "database", "as", "sin", database_member="witness")
    found = [f for f in topology.review(state)["findings"] if f["rule"] == "database-member-location"]
    assert [f["severity"] for f in found] == ["error"] and found[0]["nodes"] == ["control-1", "db-1"]
    state["nodes"]["db-1"]["location"] = "ams"
    assert "database-member-location" not in rules(topology.review(state))
    state["nodes"]["db-2"]["location"] = "ams"
    found = [f for f in topology.review(state)["findings"] if f["rule"] == "database-member-location"]
    assert [f["severity"] for f in found] == ["warning"] and found[0]["nodes"] == ["db-2"]
