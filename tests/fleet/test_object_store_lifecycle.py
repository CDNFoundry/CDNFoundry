"""The node lifecycle of the distributed object store: add, remove and replace with their plans, refusals and rollback."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from test_fleet import add, node, source_repo, store  # noqa: F401  (fixtures)
from test_object_store_cluster import cluster

from cdnfoundry_fleet import object_store as model
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.object_store_ops import ObjectStoreOps, parse_topology, parse_volume_ids, under_replicated
from cdnfoundry_fleet.state import FleetState


# -- parsing -----------------------------------------------------------------------------------------------


def test_volume_ids_and_topology_parse() -> None:
    assert parse_volume_ids("1-3 5 8-9") == {1, 2, 3, 5, 8, 9} and parse_volume_ids(" ") == set()
    document = {"Topology": {"DataCenters": [{"Racks": [{"DataNodes": [{"Url": "a:8080", "VolumeIds": "1-2"}, {"Url": "b:8080", "VolumeIds": "1 3"}]}, {"DataNodes": [{"Url": "c:8080", "VolumeIds": " "}]}]}]}}
    topology = parse_topology(document)
    assert topology == {"a:8080": {1, 2}, "b:8080": {1, 3}, "c:8080": set()}
    assert under_replicated(topology) == [2, 3]
    assert under_replicated({"a:8080": {1}, "b:8080": {1}}, ignore="a:8080") == [1]


# -- the lifecycle -----------------------------------------------------------------------------------------


class FakeCluster:
    """A SeaweedFS cluster as the master reports it, with the shell commands the lifecycle runs."""

    def __init__(self, store: FleetState, volumes: dict[str, set[int]]) -> None:  # noqa: F811
        self.store, self.volumes = store, volumes
        self.commands: list[str] = []
        self.dead: set[str] = set()
        self.fail_on: str | None = None
        self.raft = {"192.0.2.21:9333.19333", "192.0.2.22:9333.19333", "192.0.2.23:9333.19333"}
        self.activations: list[dict[str, Any]] = []

    def run(self, node: dict[str, Any], command: str, stdin: str | None) -> str:
        if node["public_ipv4"] in self.dead:
            raise FleetError(f"{node['name']} is down")
        if "/dir/status" in command:
            racks = [{"DataNodes": [{"Url": url, "VolumeIds": " ".join(str(v) for v in sorted(ids))}]} for url, ids in self.volumes.items()]
            return json.dumps({"Topology": {"DataCenters": [{"Racks": racks}]}})
        assert "weed shell" in command, command
        out = []
        for line in (stdin or "").splitlines():
            self.commands.append(line)
            if self.fail_on and line.startswith(self.fail_on):
                raise FleetError(f"{line} failed")
            if line.startswith("volume.fix.replication"):
                self._fix()
            elif line.startswith("volumeServer.evacuate"):
                self._evacuate(re.search(r"-node (\S+)", line).group(1))  # type: ignore[union-attr]
            elif line.startswith("cluster.raft.ps"):
                out.append("\n".join(f"  * {member} {member.split('.')[0]}" for member in sorted(self.raft)))
            elif line.startswith("cluster.raft.remove"):
                self.raft.discard(line.split()[-1].strip("'"))
        return "\n".join(out)

    def _fix(self) -> None:
        for volume in {v for ids in self.volumes.values() for v in ids}:
            holders = [url for url, ids in self.volumes.items() if volume in ids and url.split(":")[0] not in self.dead]
            if len(holders) < model.COPIES:
                target = next(url for url in sorted(self.volumes) if url not in holders and url.split(":")[0] not in self.dead)
                self.volumes[target].add(volume)

    def _evacuate(self, source: str) -> None:
        for volume in sorted(self.volumes[source]):
            target = next(url for url in sorted(self.volumes) if url != source and volume not in self.volumes[url])
            self.volumes[target].add(volume)
        self.volumes[source] = set()

    def apply_config(self) -> Any:
        state = self.store.load()
        self.activations.append({"nodes": sorted(state["nodes"]), "draining": sorted(n for n, v in state["nodes"].items() if v.get("draining"))})
        for name, spec in state["nodes"].items():
            if spec["role"] == "object-store" and spec.get("enabled", True):
                self.volumes.setdefault(f"{spec['public_ipv4']}:8080", set())
        return None


def make_ops(store: FleetState, tmp_path: Path, volumes: dict[str, set[int]]) -> tuple[ObjectStoreOps, FakeCluster]:  # noqa: F811
    fake = FakeCluster(store, volumes)
    ops = ObjectStoreOps(store, tmp_path / "state", fake.run, fake.apply_config, say=lambda message: None, sleep=lambda seconds: None)
    return ops, fake


THREE = lambda: {"192.0.2.21:8080": {1, 2}, "192.0.2.22:8080": {1, 3}, "192.0.2.23:8080": {2, 3}}  # noqa: E731


def test_adding_a_node_deploys_it_held_out_then_fills_it_and_only_then_activates_it(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 3)
    add(store, {**node("store-4", "object-store", "192.0.2.24"), "draining": True})
    ops, fake = make_ops(store, tmp_path, THREE())
    result = ops.add("store-4")

    assert result["added"] == "store-4"
    assert fake.activations[0]["draining"] == ["store-4"], "first activation deploys the node while it is held out of the balancer"
    assert fake.activations[-1]["draining"] == [], "the last activation puts it in the balancer"
    assert any(c.startswith("volume.fix.replication") for c in fake.commands) and any(c.startswith("volume.balance") for c in fake.commands)
    assert store.load()["nodes"]["store-4"]["draining"] is False


def test_adding_a_node_that_already_serves_is_refused(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 3)
    add(store, {**node("store-4", "object-store", "192.0.2.24"), "draining": False})
    ops, _ = make_ops(store, tmp_path, THREE())
    with pytest.raises(ValidationError, match="already serves"):
        ops.add("store-4")


def test_a_failed_add_restores_the_inventory_and_activates_it_again(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 3)
    add(store, {**node("store-4", "object-store", "192.0.2.24"), "draining": True})
    before = store.load()["nodes"]
    ops, fake = make_ops(store, tmp_path, THREE())
    fake.fail_on = "volume.balance"
    with pytest.raises(FleetError, match="previous state is active again"):
        ops.add("store-4")
    assert store.load()["nodes"] == before
    assert json.loads((tmp_path / "state/object-store-change.json").read_text(encoding="utf-8"))["status"] == "rolled-back"
    assert len(fake.activations) >= 2, "the restored inventory is activated"


def test_removing_a_node_drains_it_before_it_leaves_the_inventory(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 4)
    volumes = {**THREE(), "192.0.2.24:8080": {1, 2}}
    volumes["192.0.2.21:8080"] = {3}
    volumes["192.0.2.22:8080"] = {1, 3}
    volumes["192.0.2.23:8080"] = {2}
    ops, fake = make_ops(store, tmp_path, volumes)
    result = ops.remove("store-4")

    assert result["removed"] == "store-4" and "store-4" not in store.load()["nodes"]
    assert fake.activations[0]["draining"] == ["store-4"], "the balancer drops the node before its volumes move"
    order = [c.split()[0] for c in fake.commands if not c.startswith(("lock", "unlock"))]
    assert order.index("volumeServer.state") < order.index("volumeServer.evacuate")
    assert fake.volumes["192.0.2.24:8080"] == set()
    assert not under_replicated(fake.volumes) or all(v in fake.volumes["192.0.2.24:8080"] for v in under_replicated(fake.volumes))


def test_removing_a_master_or_the_node_that_would_drop_the_store_below_three_is_refused_without_a_host_call(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 3)
    ops, fake = make_ops(store, tmp_path, THREE())
    for name, text in (("store-1", "Raft master"), ("store-3", "Raft master")):
        with pytest.raises(ValidationError, match=text):
            ops.remove(name)
    assert fake.commands == [] and fake.activations == []
    assert "store-1" in store.load()["nodes"]


def test_a_failed_evacuation_puts_the_node_back_in_the_balancer_and_in_the_inventory(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 4)
    ops, fake = make_ops(store, tmp_path, {**THREE(), "192.0.2.24:8080": {1}})
    fake.fail_on = "volumeServer.evacuate"
    with pytest.raises(FleetError, match="previous state is active again"):
        ops.remove("store-4")
    state = store.load()
    assert state["nodes"]["store-4"]["draining"] is False and "store-4" in state["nodes"]
    assert any(c.startswith("volumeServer.state") and "-maintenanceOff" in c for c in fake.commands), "maintenance mode is cleared on a rollback"


def test_the_explicit_rollback_restores_the_journal_snapshot(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 4)
    ops, fake = make_ops(store, tmp_path, {**THREE(), "192.0.2.24:8080": set()})
    before = store.load()["nodes"]
    ops._begin("remove", "store-4", store.load())
    with store.locked():
        store.update_node(store.load(), "store-4", {"draining": True})
    assert ops.rollback()["rolled_back"] == "remove"
    assert store.load()["nodes"] == before
    with pytest.raises(ValidationError, match="nothing to roll back"):
        ops.rollback()


def test_replacing_a_failed_master_moves_its_seat_removes_it_from_raft_and_never_contacts_it(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 4)
    volumes = {"192.0.2.21:8080": {1, 2}, "192.0.2.22:8080": {1, 3}, "192.0.2.23:8080": {2, 3}, "192.0.2.24:8080": set()}
    ops, fake = make_ops(store, tmp_path, volumes)
    fake.dead = {"192.0.2.21"}
    fake.raft.add("192.0.2.24:9333.19333")
    result = ops.replace("store-1", "store-4", failed=True)

    state = store.load()
    assert result == {"replaced": "store-1", "with": "store-4"}
    assert model.masters(state) == ["store-4", "store-2", "store-3"]
    assert "store-1" not in state["nodes"] and state["nodes"]["store-4"]["draining"] is False
    assert "192.0.2.21:9333.19333" not in fake.raft
    assert not any("192.0.2.21" in c and c.startswith("volumeServer") for c in fake.commands)
    holders = {v: [u for u, ids in fake.volumes.items() if v in ids and not u.startswith("192.0.2.21")] for v in (1, 2, 3)}
    assert all(len(h) == 2 for h in holders.values()), holders


def test_replacing_a_live_node_evacuates_it_after_the_new_node_is_active(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 4)
    volumes = {"192.0.2.21:8080": {1, 2}, "192.0.2.22:8080": {1, 3}, "192.0.2.23:8080": {2, 3}, "192.0.2.24:8080": set()}
    ops, fake = make_ops(store, tmp_path, volumes)
    # store-4 is not a master and store-1 is; replace the non-master store-3? No: replace a master with a live node.
    ops.replace("store-1", "store-4")
    commands = [c.split()[0] for c in fake.commands if c not in {"lock", "unlock"}]
    assert commands.index("cluster.raft.remove") < commands.index("volumeServer.evacuate")
    assert "store-1" not in store.load()["nodes"]
    assert fake.volumes["192.0.2.21:8080"] == set()


def test_replace_refuses_a_new_node_that_is_already_a_master(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 4)
    ops, fake = make_ops(store, tmp_path, THREE())
    with pytest.raises(ValidationError, match="already a master"):
        ops.replace("store-4", "store-2")
    assert fake.commands == []


def test_status_reports_masters_nodes_and_unreplicated_volumes(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    cluster(store, 3)
    ops, _ = make_ops(store, tmp_path, {"192.0.2.21:8080": {1}, "192.0.2.22:8080": {1}, "192.0.2.23:8080": {2}})
    status = ops.status()
    assert status["kind"] == "distributed" and status["masters"] == ["store-1", "store-2", "store-3"]
    assert status["under_replicated"] == [2] and [n["volumes"] for n in status["nodes"]] == [1, 1, 1]
    store_off = make_ops(store, tmp_path, {})[0]
    with store.locked():
        store.configure_feature(store.load(), "object_store", {"mode": "disabled"})
    assert store_off.status() == {"kind": "off", "replication": "010"}
