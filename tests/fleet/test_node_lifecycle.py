"""Adding, removing and re-roling nodes without interrupting traffic: every plan and refusal, the order of the steps, and rollback."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from test_fleet import add, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import dns_distribution
from cdnfoundry_fleet import node_lifecycle as plans
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.management import dns_records, nameserver_holders
from cdnfoundry_fleet.node_lifecycle_ops import DRAIN_GRACE_SECONDS, NodeLifecycleOps, serial
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)


def fleet(store: FleetState, *, pops: int = 2, dns: int = 2) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    for i in range(1, dns + 1):
        add(store, node(f"dns-{i}", "dns", f"192.0.2.{20 + i}"))
    for i in range(1, pops + 1):
        add(store, {**node(f"pop-{i}", "edge", f"192.0.2.{30 + i}"), "extra_env": {"EDGE_ID": f"00000000-0000-4000-8000-00000000003{i}"}})


class FakeControlPlane:
    """The routing state `cdnf:edges:lifecycle` reports, with what each action changes."""

    def __init__(self) -> None:
        self.edges: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.refuse: dict[str, str] = {}
        self.ready_after = 0
        self.polls = 0

    def serving(self, name: str, *, published: bool = True, kind: str = "pop") -> None:
        self.edges[name] = {"kind": kind, "drained": False, "withdrawn": False, "published": published and kind == "pop", "verified": 100}

    def __call__(self, action: str, name: str) -> dict[str, Any]:
        self.calls.append((action, name))
        if action in self.refuse:
            return {"ok": False, "error": "refused", "message": self.refuse[action]}
        edge = self.edges.get(name)
        if edge is None:
            return {"ok": True, "retired": True, "already_absent": True} if action == "retire" else {"ok": False, "error": "edge_not_found", "message": "No edge"}
        if action == "drain":
            edge.update(drained=True, published=False)
        elif action == "undrain":
            edge.update(drained=False, published=not edge["withdrawn"])
        elif action == "release":
            edge.update(withdrawn=False, published=not edge["drained"])
        elif action == "retire":
            del self.edges[name]
            return {"ok": True, "retired": True}
        self.polls += 1
        ready = self.polls > self.ready_after
        endpoints = [] if edge["kind"] == "hub" else [{"pool": "shared", "anycast": False, "withdrawn": edge["withdrawn"], "published": edge["published"], "reason": "ready", "other_published": 1}]
        return {"ok": True, "name": name, "kind": edge["kind"], "drained": edge["drained"], "registered": True, "heartbeat_fresh": ready,
                "cells_ready": 8 if ready else 0, "domains_pending": 0 if ready else 3, "domains_assigned": 3, "endpoints": endpoints,
                "routing": {"revision": 4, "deployed_revision": 4, "published": True, "ttl_seconds": 300}, "heartbeat_fresh_seconds": 30,
                "dns": {"cursor": 9, "latest": 9, "pending": 0} if ready else None,
                "change_log": {"verified_sequence": edge["verified"], "head_sequence": 100}}


class FakeEngine:
    """The engine surface the node lifecycle uses, recording host commands and activations."""

    def __init__(self, store: FleetState, work: Path, control: FakeControlPlane) -> None:  # noqa: F811
        self.store, self.work, self.control = store, work, control
        self.commands: list[tuple[str, str]] = []
        self.activations: list[dict[str, Any]] = []
        self.done: set[str] = set(store.load()["nodes"])
        self.fail_activation_at: int | None = None
        self.bootstraps: list[tuple[str, bool]] = []
        self.delegations: list[dict[str, Any]] | None = []
        self.serials = {"local": "ns1.example.net. hostmaster.example.net. 7 3600 600 604800 300", "peer": "ns1.example.net. hostmaster.example.net. 7 3600 600 604800 300"}

    def installed(self) -> set[str]:
        return set(self.done)

    def forget_installed(self, name: str) -> None:
        self.done.discard(name)

    def held_rollout(self) -> None:
        return None

    def edge_lifecycle(self, action: str, name: str) -> dict[str, Any]:
        return self.control(action, name)

    def nameserver_addresses(self) -> dict[str, Any]:
        if self.delegations is None:
            raise FleetError("control is unreachable")
        return {"ok": True, "configured": True, "nameservers": self.delegations}

    def run_on(self, name: str, command: str) -> str:
        self.commands.append((name, command))
        if command.startswith("dig @127.0.0.1"):
            return self.serials["local"]
        if command.startswith("dig @"):
            return self.serials["peer"]
        return ""

    def bootstrap(self, name: str, *, country: str | None, continent: str | None, log: Any, withdrawn: bool) -> Any:
        self.bootstraps.append((name, withdrawn))
        self.done.add(name)
        role = self.store.load()["nodes"][name]["role"]
        if role in plans.EDGE_ROLES or role == "hub":
            self.control.edges[name] = {"kind": "hub" if role == "hub" else "pop", "drained": False, "withdrawn": withdrawn, "published": False, "verified": 99}
        return SimpleNamespace(ok=True)

    def enroll(self, name: str, *, country: str, continent: str, withdrawn: bool) -> tuple[bool, str]:
        self.control.edges[name] = {"kind": "pop", "drained": False, "withdrawn": withdrawn, "published": False, "verified": 0}
        return True, "enrolled"

    def enroll_dns_nodes(self, log: Any = None) -> list[str]:
        done = []
        state = self.store.load()
        for name, spec in state["nodes"].items():
            if name in self.done and dns_distribution.needs_agent(state, spec) and not spec.get("extra_env", {}).get("EDGE_ID"):
                assert name not in self.control.edges, "one name holds one identity in the control plane"
                self.store.update_node(self.store.load(), name, {"extra_env": {**spec.get("extra_env", {}), "EDGE_ID": "00000000-0000-4000-8000-0000000000dd"}})
                self.control.serving(name, kind="dns")
                done.append(name)
        return done

    def apply_config(self, log: Any = None, dns_agents: bool = True) -> Any:
        assert dns_agents is False, "a node change enrolls a zone agent only when it knows the name is free"
        self.activations.append({"nodes": sorted(self.store.load()["nodes"]), "roles": {n: v["role"] for n, v in self.store.load()["nodes"].items()}})
        if self.fail_activation_at is not None and len(self.activations) == self.fail_activation_at:
            return SimpleNamespace(ok=False, failed="pop-1:activate", detail="the health check failed")
        return SimpleNamespace(ok=True)


def make(store: FleetState, tmp_path: Path, *, clock: dt.datetime = NOW) -> tuple[NodeLifecycleOps, FakeEngine, FakeControlPlane, list[float]]:  # noqa: F811
    control = FakeControlPlane()
    for name, spec in store.load()["nodes"].items():
        if spec["role"] in plans.EDGE_ROLES:
            control.serving(name)
    engine = FakeEngine(store, tmp_path / "work", control)
    engine.work.mkdir(parents=True, exist_ok=True)
    slept: list[float] = []
    ticks = iter(range(0, 10**9, 10))
    ops = NodeLifecycleOps(engine, say=lambda message: None, sleep=slept.append, now=lambda: float(next(ticks)), clock=lambda: clock)
    return ops, engine, control, slept


# -- plans and refusals ------------------------------------------------------------------------------------


def test_the_last_pop_dns_node_and_control_node_are_refused(store: FleetState) -> None:  # noqa: F811
    fleet(store, pops=1, dns=2)
    state = store.load()
    assert "last PoP" in plans.plan_remove(state, "pop-1").refusal
    assert "leaves 1 DNS node" in plans.plan_remove(state, "dns-1").refusal
    assert "last control node" in plans.plan_remove(state, "control-1").refusal
    assert "control add-standby" in plans.plan_add(state, "control-1").refusal
    assert "not in the plan" in plans.plan_remove(state, "ghost").refusal


def test_a_dns_node_that_holds_a_nameserver_is_refused_until_the_glue_moved_and_expired(store: FleetState) -> None:  # noqa: F811
    fleet(store, dns=3)
    state = store.load()
    assert nameserver_holders(state) == {"ns1": "dns-1", "ns2": "dns-2"}
    assert "answers for ns1.example.net" in plans.plan_remove(state, "dns-1").refusal
    assert plans.plan_remove(state, "dns-3").refusal is None, "a node without a nameserver name can leave"
    with store.transaction() as candidate:
        candidate["global"]["nameservers"] = {"ns1": "dns-3", "ns2": "dns-2"}
        candidate["global"]["nameserver_released"] = {"dns-1": "2026-12-19T12:00:00Z"}
    state = store.load()
    refusal = plans.plan_remove(state, "dns-1", now=NOW).refusal
    assert refusal and "24 h 0 min more" in refusal
    assert plans.plan_remove(state, "dns-1", now=NOW + dt.timedelta(days=1, seconds=1)).refusal is None


def test_a_pinned_nameserver_survives_a_new_node_that_sorts_first_and_cannot_be_removed_from_the_plan(store: FleetState) -> None:  # noqa: F811
    fleet(store, dns=2)
    with store.transaction() as candidate:
        candidate["global"]["nameservers"] = dict(nameserver_holders(candidate))
    add(store, node("dns-0", "dns", "192.0.2.20"))
    _records, glue = dns_records(store.load())
    assert [g["node"] for g in glue] == ["dns-1", "dns-2"]
    with store.locked(), pytest.raises(ValidationError, match="ns1 points at dns-1"):
        store.remove_node(store.load(), "dns-1")


def test_role_changes_allowed_in_place_and_the_others_refused(store: FleetState) -> None:  # noqa: F811
    fleet(store, dns=3)
    state = store.load()
    assert plans.plan_role(state, "pop-1", "dns-edge").refusal is None
    assert plans.plan_role(state, "dns-3", "dns-edge").refusal is None
    assert "not a role change" in plans.plan_role(state, "pop-1", "hub").refusal
    assert "already has" in plans.plan_role(state, "pop-1", "edge").refusal
    assert "answers for ns1" in plans.plan_role({**state, "nodes": {**state["nodes"], "dns-1": {**state["nodes"]["dns-1"], "role": "dns-edge"}}}, "dns-1", "edge").refusal


def test_feature_hosts_usage_nodes_hubs_without_hold_and_an_unfinished_change_are_refused(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    add(store, node("hub-1", "hub", "192.0.2.50"))
    add(store, node("usage-1", "usage", "192.0.2.51"))
    state = store.load()
    assert "--draining" in plans.plan_add(state, "hub-1").refusal
    assert "usage database" in plans.plan_remove(state, "usage-1").refusal
    state["features"]["monitoring"]["host"] = "pop-2"
    assert "monitoring host" in plans.plan_remove(state, "pop-2").refusal
    assert "node rollback" in plans.plan_remove(state, "pop-2", journal={"action": "add", "node": "pop-3", "status": "failed"}).refusal


def test_a_plan_lists_activate_before_drain_for_a_pop_and_the_glue_check_for_dns(store: FleetState) -> None:  # noqa: F811
    fleet(store, dns=3)
    add(store, node("pop-3", "dns-edge", "192.0.2.33"))
    lines = plans.plan_add(store.load(), "pop-3").describe()
    text = "\n".join(lines)
    assert text.index("endpoint withdrawn") < text.index("acknowledged every domain") < text.index("release its endpoint")
    removal = "\n".join(plans.plan_remove(store.load(), "pop-1").describe())
    assert removal.index("drain pop-1") < removal.index("TTL") < removal.index("stop the services") < removal.index("retire pop-1")


# -- running a change ----------------------------------------------------------------------------------------


def test_adding_a_pop_enrolls_it_withdrawn_and_releases_it_only_after_it_acknowledged_its_domains(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store)
    add(store, node("pop-3", "edge", "192.0.2.33"))
    ops, engine, control, _ = make(store, tmp_path)
    engine.done.discard("pop-3")
    control.ready_after = 3

    assert ops.add("pop-3", country="DE", continent="EU") == {"added": "pop-3", "role": "edge"}
    assert engine.bootstraps == [("pop-3", True)]
    actions = [a for a, n in control.calls if n == "pop-3"]
    assert actions.index("release") > 3, "the endpoint is released only after the PoP reports ready"
    assert actions[-1] == "status" and control.edges["pop-3"]["published"]
    assert ops.last_change()["status"] == "done"


def test_a_pop_that_never_gets_ready_is_drained_again_and_the_change_rolled_back(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store)
    add(store, node("pop-3", "edge", "192.0.2.33"))
    ops, engine, control, _ = make(store, tmp_path)
    engine.done.discard("pop-3")
    control.ready_after = 10**6
    with pytest.raises(FleetError, match="previous state is active again"):
        ops.add("pop-3", country="DE", continent="EU")
    assert ("release", "pop-3") not in control.calls
    assert control.edges["pop-3"]["drained"] and not control.edges["pop-3"]["published"]
    assert ops.last_change()["status"] == "rolled-back"


def test_removing_a_pop_drains_it_waits_the_ttl_then_stops_it_and_retires_it_last(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store)
    ops, engine, control, slept = make(store, tmp_path)

    ops.remove("pop-2", drain_seconds=120)
    assert slept.count(300 + DRAIN_GRACE_SECONDS) == 1, "the drain waits the routing TTL, not the shorter --drain-seconds"
    assert ("pop-2", "./stop.sh") in engine.commands
    assert "pop-2" not in store.load()["nodes"] and engine.activations[-1]["nodes"] == ["control-1", "dns-1", "dns-2", "pop-1"]
    assert [a for a, n in control.calls if a != "status"] == ["drain", "retire"]
    assert "pop-2" not in engine.installed() and "pop-2" not in control.edges


def test_a_failed_removal_starts_the_pop_restores_the_inventory_and_undrains_it(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store)
    before = store.load()["nodes"]
    ops, engine, control, _ = make(store, tmp_path)
    engine.fail_activation_at = 1
    with pytest.raises(FleetError, match="previous state is active again"):
        ops.remove("pop-2")
    assert store.load()["nodes"] == before
    assert engine.commands[-1] == ("pop-2", "./start.sh")
    assert control.edges["pop-2"] == {**control.edges["pop-2"], "drained": False, "published": True}
    assert ("retire", "pop-2") not in control.calls


def test_the_control_plane_refusing_the_drain_stops_the_removal_before_anything_stops(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store)
    ops, engine, control, _ = make(store, tmp_path)
    control.refuse["drain"] = "DNS publishes no other PoP for the pool shared"
    with pytest.raises(FleetError, match="no other PoP"):
        ops.remove("pop-2")
    assert not any(command == "./stop.sh" for _, command in engine.commands)
    assert "pop-2" in store.load()["nodes"]


def test_a_hub_is_used_by_edges_only_after_it_holds_the_log_and_leaves_their_lists_before_it_stops(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    fleet(store)
    add(store, {**node("hub-1", "hub", "192.0.2.50"), "draining": True, "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000050"}})
    renderer = Renderer(source_repo, store, tmp_path / "bundles")
    assert renderer._hub_list(store.load(), store.load()["nodes"]["pop-1"]) == "", "a draining hub is not in any edge's list"
    ops, engine, control, _ = make(store, tmp_path)
    engine.done.discard("hub-1")
    ops.add("hub-1")
    assert store.load()["nodes"]["hub-1"]["draining"] is False
    assert renderer._hub_list(store.load(), store.load()["nodes"]["pop-1"]).startswith("00000000-0000-4000-8000-000000000050=")

    ops.remove("hub-1")
    assert engine.activations[-2]["nodes"].count("hub-1") == 1, "the edges drop the hub while it still runs"
    assert ("hub-1", "./stop.sh") in engine.commands and ("retire", "hub-1") in control.calls


def test_a_dns_node_is_added_once_its_serial_matches_a_serving_node_and_pins_the_nameservers(store: FleetState, tmp_path: Path, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(plans, "dns_only_refusal", lambda state, name: None)  # as with Lightning Stream, without its object store
    fleet(store)
    add(store, node("dns-0", "dns", "192.0.2.20"))
    ops, engine, _, _ = make(store, tmp_path)
    engine.done.discard("dns-0")
    assert ops.add("dns-0")["added"] == "dns-0"
    assert store.load()["global"]["nameservers"] == {"ns1": "dns-1", "ns2": "dns-2"}, "the node that sorts first does not take ns1"
    assert any(command.startswith("dig @192.0.2.21") for _, command in engine.commands)
    assert serial("a. b. 2026122001 3600 600 604800 300") == 2026122001 and serial("") is None


def test_a_dns_only_node_is_refused_while_the_edge_agent_sets_up_the_zones(store: FleetState) -> None:  # noqa: F811
    """A dns host runs no edge agent, so with zone transfers it would never get its transfer key or a new zone."""
    fleet(store)
    add(store, node("dns-0", "dns", "192.0.2.20"))
    add(store, {**node("pop-3", "dns-edge", "192.0.2.33"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000033"}})
    state = store.load()
    for plan in (plans.plan_add(state, "dns-0"), plans.plan_role(state, "pop-3", "dns")):
        assert "Use the role dns-edge" in plan.refusal and plan.steps == []
    state["features"]["dns_distribution"] = {"mode": "lightning_stream"}
    assert plans.plan_add(state, "dns-0").refusal is None and plans.plan_role(state, "pop-3", "dns").refusal is None


def test_turning_a_dns_edge_into_an_edge_drains_it_stops_only_the_dns_services_and_undrains_it(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=3)
    add(store, {**node("pop-3", "dns-edge", "192.0.2.33"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000033"}})
    ops, engine, control, _ = make(store, tmp_path)
    ops.change_role("pop-3", "edge")
    stop = next(command for name, command in engine.commands if "comm -23" in command)
    assert "--profile dns config --services" in stop.split("comm")[0].split("&&")[0], "the dropped profile is dns"
    assert store.load()["nodes"]["pop-3"]["role"] == "edge"
    assert [a for a, n in control.calls if a != "status"] == ["drain", "undrain"]


def test_turning_a_dns_edge_into_a_dns_node_retires_its_pop_and_drops_its_edge_id(store: FleetState, tmp_path: Path, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(plans, "dns_only_refusal", lambda state, name: None)  # as with Lightning Stream, without its object store
    fleet(store, dns=2)
    add(store, {**node("pop-3", "dns-edge", "192.0.2.33"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000033"}})
    ops, engine, control, _ = make(store, tmp_path)
    ops.change_role("pop-3", "dns")
    spec = store.load()["nodes"]["pop-3"]
    assert spec["role"] == "dns" and spec["extra_env"]["EDGE_ID"] != "00000000-0000-4000-8000-000000000033"
    assert ("retire", "pop-3") in control.calls


def test_a_dns_node_with_a_zone_agent_is_retired_when_it_leaves(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=2)
    add(store, {**node("dns-3", "dns", "192.0.2.23"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000023"}})
    ops, engine, control, _ = make(store, tmp_path)
    control.serving("dns-3", kind="dns")
    ops.remove("dns-3")
    assert ("retire", "dns-3") in control.calls and "dns-3" not in control.edges and ("drain", "dns-3") not in control.calls


def test_a_dns_node_that_becomes_a_pop_gives_up_its_agent_row_first(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=2)
    add(store, {**node("dns-3", "dns", "192.0.2.23"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000023"}})
    ops, engine, control, _ = make(store, tmp_path)
    control.serving("dns-3", kind="dns")
    ops.change_role("dns-3", "dns-edge", country="DE", continent="EU")
    assert control.calls[0] == ("retire", "dns-3") and control.edges["dns-3"]["kind"] == "pop"


def test_turning_a_dns_edge_into_a_dns_node_enrolls_its_zone_agent_after_the_pop_is_retired(store: FleetState, tmp_path: Path, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(plans, "dns_only_refusal", lambda state, name: None)
    fleet(store, dns=2)
    add(store, {**node("pop-3", "dns-edge", "192.0.2.33"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000033"}})
    ops, engine, control, _ = make(store, tmp_path)
    ops.change_role("pop-3", "dns")
    assert control.edges["pop-3"]["kind"] == "dns"
    assert store.load()["nodes"]["pop-3"]["extra_env"]["EDGE_ID"].endswith("dd")


def test_a_failed_change_from_dns_to_a_pop_leaves_the_dns_node_with_a_working_identity(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=2)
    add(store, {**node("dns-3", "dns", "192.0.2.23"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000023"}})
    ops, engine, control, _ = make(store, tmp_path)
    control.serving("dns-3", kind="dns")
    engine.fail_activation_at = 1
    with pytest.raises(FleetError, match="previous state is active again"):
        ops.change_role("dns-3", "dns-edge", country="DE", continent="EU")
    spec = store.load()["nodes"]["dns-3"]
    assert spec["role"] == "dns" and spec["extra_env"]["EDGE_ID"].endswith("dd") and control.edges["dns-3"]["kind"] == "dns"


def test_a_dns_node_behind_a_customer_pair_or_with_the_control_plane_unreachable_keeps_its_dns(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=3)
    add(store, {**node("pop-3", "dns-edge", "192.0.2.33"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000033"}})
    ops, engine, control, _ = make(store, tmp_path)
    engine.delegations = [{"hostname": "ns4.example.net", "use": "pair 2", "addresses": ["192.0.2.33"]}]
    with pytest.raises(ValidationError, match=r"ns4.example.net \(pair 2\) point\(s\) at pop-3"):
        ops.change_role("pop-3", "edge")
    with pytest.raises(ValidationError, match="ns4.example.net"):
        ops.remove("pop-3")
    engine.delegations = None
    with pytest.raises(ValidationError, match="could not read the nameserver addresses"):
        ops.remove("pop-3")
    assert engine.commands == [] and control.calls == [] and store.load()["nodes"]["pop-3"]["role"] == "dns-edge", "nothing started"


def test_recording_moved_nameservers_checks_public_dns_and_starts_the_glue_wait(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=3)
    ops, _, _, _ = make(store, tmp_path)
    with pytest.raises(ValidationError, match="does not point at dns-3 yet"):
        ops.set_nameservers("dns-3", "dns-2", check=lambda name, addresses: (False, "1.1.1.1 sees 192.0.2.21"))
    seen: list[tuple[str, list[str]]] = []
    result = ops.set_nameservers("dns-3", "dns-2", check=lambda name, addresses: (seen.append((name, addresses)) or True, "ok"))
    assert seen == [("ns1.example.net", ["192.0.2.23"])]
    assert result["released"] == ["dns-1"]
    assert "dns-1" in store.load()["global"]["nameserver_released"]
    assert "glue address" in plans.plan_remove(store.load(), "dns-1").refusal


def test_a_failed_change_blocks_the_next_one_until_it_is_rolled_back(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store)
    ops, engine, control, _ = make(store, tmp_path)
    engine.fail_activation_at = 1
    control.refuse["undrain"] = "control plane down"
    with pytest.raises(FleetError, match="rollback did not finish"):
        ops.remove("pop-2")
    assert ops.last_change()["status"] == "failed"
    with pytest.raises(ValidationError, match="node rollback"):
        ops.remove("pop-1")
    del control.refuse["undrain"]
    engine.fail_activation_at = None
    assert ops.rollback() == {"rolled_back": "remove", "node": "pop-2"}
    assert json.loads(ops.journal.read_text())["status"] == "rolled-back"


# -- shared nameserver addresses -----------------------------------------------------------------------------


SHARED = "198.51.100.53"


def share(ops: NodeLifecycleOps, engine: FakeEngine, nodes: list[str], *, address: str = SHARED) -> dict[str, Any]:
    engine.delegations = [{"hostname": "ns1.example.net", "use": "platform", "shared": True, "addresses": [address]}]
    return ops.set_shared_address(address, nodes)


def test_a_node_leaves_a_shared_address_only_while_two_others_still_serve_it(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=6)
    ops, engine, _, _ = make(store, tmp_path)
    share(ops, engine, ["dns-3", "dns-4", "dns-5", "dns-6"])
    state = store.load()
    assert plans.plan_remove(state, "dns-6").refusal is None, "three other nodes keep serving it"
    plan = plans.plan_remove(state, "dns-6")
    assert any("at least 2 other DNS nodes still serve the shared address 198.51.100.53" in step.label for step in plan.steps)
    assert ops.status("dns-6")["shared_addresses"] == [SHARED]

    share(ops, engine, ["dns-4", "dns-5", "dns-6"])
    assert plans.plan_remove(store.load(), "dns-6").refusal is None, "two others remain"
    share(ops, engine, ["dns-5", "dns-6"])
    refusal = plans.plan_remove(store.load(), "dns-6").refusal
    assert refusal and "shared address 198.51.100.53" in refusal and "leaves 1" in refusal and "node nameservers --address 198.51.100.53" in refusal
    assert ops.status("dns-1")["shared_addresses"] == []


def test_a_shared_address_with_two_nodes_keeps_both_and_one_node_keeps_its_own_removal_refused(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=5)
    ops, engine, _, _ = make(store, tmp_path)
    share(ops, engine, ["dns-3", "dns-4"])
    for name in ("dns-3", "dns-4"):
        assert "leaves 1" in plans.plan_remove(store.load(), name).refusal
    assert plans.plan_remove(store.load(), "dns-5").refusal is None
    with pytest.raises(ValidationError, match="at least two DNS nodes"):
        ops.set_shared_address(SHARED, ["dns-3"])


def test_recording_a_shared_address_checks_the_identity_the_nodes_and_the_address(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=3, pops=1)
    ops, engine, _, _ = make(store, tmp_path)
    engine.delegations = [{"hostname": "ns1.example.net", "use": "platform", "shared": False, "addresses": [SHARED]}]
    with pytest.raises(ValidationError, match="not marked shared in the System DNS identity"):
        ops.set_shared_address(SHARED, ["dns-1", "dns-2"])
    engine.delegations = [{"hostname": "ns1.example.net", "use": "platform", "shared": True, "addresses": [SHARED]}]
    with pytest.raises(ValidationError, match="pop-1 is not an enabled DNS node"):
        ops.set_shared_address(SHARED, ["dns-1", "pop-1"])
    with pytest.raises(ValidationError, match="not an IP address"):
        ops.set_shared_address("ns1", ["dns-1", "dns-2"])
    engine.delegations = None
    with pytest.raises(ValidationError, match="could not read the nameserver addresses"):
        ops.set_shared_address(SHARED, ["dns-1", "dns-2"])
    assert "shared_addresses" not in store.load()["global"]


def test_forgetting_a_shared_address_needs_it_out_of_the_identity(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=5)
    ops, engine, _, _ = make(store, tmp_path)
    share(ops, engine, ["dns-3", "dns-4"])
    assert "leaves 1" in plans.plan_remove(store.load(), "dns-3").refusal
    with pytest.raises(ValidationError, match="still marked shared"):
        ops.set_shared_address(SHARED, None, forget=True)
    engine.delegations = []
    assert ops.set_shared_address(SHARED, None, forget=True) == {"forgot": SHARED}
    assert plans.plan_remove(store.load(), "dns-3").refusal is None
    with pytest.raises(ValidationError, match="no record"):
        ops.set_shared_address(SHARED, None, forget=True)


def test_a_node_behind_a_shared_address_leaves_through_the_delegation_check_only_when_fleet_knows_the_address(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=6)
    ops, engine, control, _ = make(store, tmp_path)
    own = store.load()["nodes"]["dns-6"]["public_ipv4"]
    engine.delegations = [{"hostname": "ns3.example.net", "use": "pair 2", "shared": True, "addresses": [own]}]
    with pytest.raises(ValidationError, match="Fleet has no record that dns-6 is one of the DNS nodes"):
        ops.remove("dns-6")
    share(ops, engine, ["dns-3", "dns-4", "dns-5", "dns-6"], address=own)
    ops.remove("dns-6")
    assert "dns-6" not in store.load()["nodes"]
    assert store.load()["global"]["shared_addresses"][own] == ["dns-3", "dns-4", "dns-5"], "the removed node leaves the record"
    engine.delegations = [{"hostname": "ns3.example.net", "use": "pair 2", "shared": False, "addresses": [store.load()["nodes"]["dns-5"]["public_ipv4"]]}]
    with pytest.raises(ValidationError, match=r"ns3.example.net \(pair 2\) point\(s\) at dns-5"):
        ops.remove("dns-5")


def test_a_node_that_stops_being_dns_leaves_the_shared_address_record(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=5)
    add(store, {**node("pop-3", "dns-edge", "192.0.2.33"), "extra_env": {"EDGE_ID": "00000000-0000-4000-8000-000000000033"}})
    ops, engine, _, _ = make(store, tmp_path)
    share(ops, engine, ["dns-4", "pop-3"])
    assert "shared address" in plans.plan_role(store.load(), "pop-3", "edge").refusal, "a role change that drops DNS counts like a removal"
    share(ops, engine, ["dns-3", "dns-4", "dns-5", "pop-3"])
    ops.change_role("pop-3", "edge")
    assert store.load()["global"]["shared_addresses"][SHARED] == ["dns-3", "dns-4", "dns-5"]


def test_the_inventory_refuses_a_shared_address_record_that_names_a_missing_node_or_a_bad_address(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store, dns=3)
    state = store.load()
    for record, message in (({"not-an-ip": ["dns-1", "dns-2"]}, "not an IP address"), ({SHARED: ["dns-1", "ghost"]}, "ghost, which is not an enabled DNS node"),
                            ({SHARED: ["control-1", "dns-1"]}, "control-1, which is not an enabled DNS node"), ({SHARED: []}, "list of different DNS nodes"),
                            ({SHARED: ["dns-1", "dns-1"]}, "list of different DNS nodes")):
        candidate = json.loads(json.dumps(state))
        candidate["global"]["shared_addresses"] = record
        with pytest.raises(ValidationError, match=message):
            store.validate(candidate, require_secrets=False)
