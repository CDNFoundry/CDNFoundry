"""`cdnfoundry-fleet object-store ...`: add, remove and replace a node of the distributed object store.

Every change shows its plan first, activates the target before it drains the source, refuses what would leave the store
below its safe minimum, and restores the previous inventory and activates it again when a step fails. The steps that
touch hosts are the same Fleet actions as the rest of Fleet (`apply-config` deploys the changed bundles one node at a
time) plus SeaweedFS's own `weed shell` commands, run inside a store node's container.
"""
from __future__ import annotations

import copy
import json
import re
import shlex
import time
from pathlib import Path
from typing import Any, Callable

from . import object_store as model
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now
from .network import store_address
from .state import FleetState

COMPOSE = "docker compose --env-file .env.prod"
WAIT_SECONDS = 600
REPLICATION_ROUNDS = 12
# `run(node, command, stdin)` runs a shell command on a node and returns its output; it raises FleetError on a non-zero exit.
Run = Callable[[dict[str, Any], str, str | None], str]


def parse_volume_ids(text: str) -> set[int]:
    """SeaweedFS writes a node's volumes as `1-6 8 10-11`."""
    found: set[int] = set()
    for part in text.split():
        low, _, high = part.partition("-")
        found.update(range(int(low), int(high or low) + 1))
    return found


def parse_topology(document: dict[str, Any]) -> dict[str, set[int]]:
    """{volume server address: volume ids} from the master's /dir/status."""
    servers: dict[str, set[int]] = {}
    for center in (document.get("Topology") or {}).get("DataCenters") or []:
        for rack in center.get("Racks") or []:
            for server in rack.get("DataNodes") or []:
                servers[str(server["Url"])] = parse_volume_ids(str(server.get("VolumeIds") or ""))
    return servers


def under_replicated(topology: dict[str, set[int]], *, ignore: str | None = None) -> list[int]:
    """Volumes with fewer than the required copies, counting the copies that sit on `ignore` as lost."""
    copies: dict[int, int] = {}
    for address, volumes in topology.items():
        if address == ignore:
            continue
        for volume in volumes:
            copies[volume] = copies.get(volume, 0) + 1
    every = {volume for volumes in topology.values() for volume in volumes}
    return sorted(volume for volume in every if copies.get(volume, 0) < model.COPIES)


class ObjectStoreOps:
    def __init__(self, store: FleetState, state_dir: Path, run: Run, apply_config: Callable[[], Any], *, say: Callable[[str], None] = print,
                 sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.monotonic) -> None:
        self.store, self.state_dir, self.run, self.apply_config, self.say, self.sleep, self.now = store, state_dir, run, apply_config, say, sleep, now

    # -- helpers -----------------------------------------------------------------------------------------

    @property
    def journal(self) -> Path:
        return self.state_dir / "object-store-change.json"

    def server_address(self, node: dict[str, Any]) -> str:
        return f"{store_address(self.store.load(), node)}:{model.VOLUME_PORT}"

    def _exec(self, node: dict[str, Any], command: str, stdin: str | None = None) -> str:
        return self.run(node, f"{COMPOSE} exec -T object-store-node {command}", stdin)

    def _live_nodes(self, state: dict[str, Any], exclude: set[str]) -> list[dict[str, Any]]:
        return [n for n in model.store_nodes(state) if n["name"] not in exclude]

    def _master_addresses(self, state: dict[str, Any]) -> list[str]:
        nodes = state["nodes"]
        return [f"{store_address(state, nodes[name])}:{model.MASTER_PORT}" for name in model.masters(state) if name in nodes]

    def topology(self, state: dict[str, Any], *, via: set[str] | None = None, exclude: set[str] | None = None) -> dict[str, set[int]]:
        """The volumes of every server as a master reports them, asking from a live node and trying each master."""
        failures: list[str] = []
        exclude = exclude or set()
        for node in self._live_nodes(state, exclude):
            for master in self._master_addresses(state):
                try:
                    return parse_topology(json.loads(self._exec(node, f"wget -q -O - http://{master}/dir/status")))
                except (FleetError, ValueError) as exc:
                    failures.append(f"{node['name']} -> {master}: {exc}")
        raise FleetError("No master answered: " + "; ".join(failures[-3:]))

    def shell(self, state: dict[str, Any], lines: list[str], *, exclude: set[str] | None = None) -> str:
        """Run weed shell commands under the cluster lock, from the first live node that reaches a master."""
        script = "\n".join(["lock", *lines, "unlock"]) + "\n"
        errors: list[str] = []
        for node in self._live_nodes(state, exclude or set()):
            for master in self._master_addresses(state):
                try:
                    return self._exec(node, f"/usr/bin/weed shell -master={master}", script)
                except FleetError as exc:
                    errors.append(str(exc))
        raise FleetError("weed shell could not run: " + "; ".join(errors[-2:]))

    def _wait(self, label: str, seconds: int, condition: Callable[[], bool]) -> None:
        deadline = self.now() + seconds
        while not condition():
            if self.now() >= deadline:
                raise FleetError(f"Timed out after {seconds}s waiting for {label}")
            self.sleep(5)

    def _activate(self, label: str) -> None:
        self.say(f"activating: {label}")
        outcome = self.apply_config()
        if outcome is not None and not getattr(outcome, "ok", True):
            raise FleetError(f"Activation failed at {getattr(outcome, 'failed', None)}: {getattr(outcome, 'detail', '')}")

    def _fix_replication(self, state: dict[str, Any], exclude: set[str] | None = None) -> None:
        """Each pass adds at most one missing copy per volume, so it repeats until nothing is under-replicated."""
        for _ in range(REPLICATION_ROUNDS):
            self.shell(state, ["volume.fix.replication -apply"], exclude=exclude)
            self.sleep(3)
            if not under_replicated(self.topology(state, exclude=exclude)):
                return
        raise FleetError(f"Volumes are still under-replicated after {REPLICATION_ROUNDS} passes: {under_replicated(self.topology(state, exclude=exclude))}")

    # -- journal and rollback ----------------------------------------------------------------------------

    def _begin(self, action: str, node: str, snapshot: dict[str, Any], *, other: str | None = None) -> None:
        atomic_json(self.journal, {"action": action, "node": node, "other": other, "started_at": utc_now(), "status": "running", "snapshot": snapshot}, 0o600)

    def _finish(self, status: str) -> None:
        if self.journal.exists():
            record = load_json(self.journal)
            record.update({"status": status, "finished_at": utc_now()})
            if status in {"done", "rolled-back"}:
                record.pop("snapshot", None)
            atomic_json(self.journal, record, 0o600)

    def last_change(self) -> dict[str, Any] | None:
        return load_json(self.journal) if self.journal.exists() else None

    def rollback(self) -> dict[str, Any]:
        """Restore the inventory from before the last change, open the held node again, and activate it."""
        if not self.journal.exists():
            raise ValidationError("There is no object store change to roll back")
        record = load_json(self.journal)
        snapshot = record.get("snapshot")
        if not snapshot:
            raise ValidationError(f"The last change ({record.get('action')} {record.get('node')}) finished and has nothing to roll back")
        self.say(f"rolling back {record['action']} {record['node']}")
        self.store.restore(snapshot)
        restored = self.store.load()
        for node in model.store_nodes(restored):
            if node["name"] != record.get("other") and not node.get("draining"):
                try:
                    self.shell(restored, [f"volumeServer.state -nodes {self.server_address(node)} -maintenanceOff"])
                except FleetError as exc:
                    self.say(f"could not clear maintenance mode on {node['name']}: {exc}")
        self._activate("the previous inventory")
        self._finish("rolled-back")
        return {"rolled_back": record["action"], "node": record["node"]}

    def _guard(self, action: str, node: str, snapshot: dict[str, Any], body: Callable[[], dict[str, Any]], *, other: str | None = None) -> dict[str, Any]:
        self._begin(action, node, snapshot, other=other)
        try:
            result = body()
        except Exception as exc:
            self.say(f"{action} {node} failed: {exc}")
            try:
                self.rollback()
            except Exception as again:
                self._finish("failed")
                raise FleetError(f"{action} {node} failed ({exc}) and the rollback did not finish ({again}). Run `object-store rollback` after fixing the cause") from exc
            raise FleetError(f"{action} {node} failed ({exc}); the previous state is active again") from exc
        self._finish("done")
        return result

    # -- plans -------------------------------------------------------------------------------------------

    def plan(self, action: str, node: str, other: str | None = None) -> model.LifecyclePlan:
        state = self.store.load()
        if action == "add":
            return model.plan_add(state, node)
        if action == "remove":
            return model.plan_remove(state, node)
        if action == "replace":
            return model.plan_replace(state, node, other or "")
        raise ValidationError(f"Unknown action: {action}")

    @staticmethod
    def _require(plan: model.LifecyclePlan) -> None:
        if plan.refusal:
            raise ValidationError(plan.refusal)

    # -- actions -----------------------------------------------------------------------------------------

    def add(self, name: str) -> dict[str, Any]:
        state = self.store.load()
        self._require(model.plan_add(state, name))
        if not state["nodes"][name].get("draining"):
            raise ValidationError(f"{name} already serves requests. Add a new node with add-node --role object-store --draining; Fleet activates it when it holds its share")
        snapshot = copy.deepcopy(state)

        def body() -> dict[str, Any]:
            self.say(f"1/4 deploying {name} held out of the balancer")
            self._activate(f"{name} and the firewall allowlists")
            current = self.store.load()
            address = self.server_address(current["nodes"][name])
            self.say("2/4 waiting for the master to list the node")
            self._wait(f"{name} to join the cluster", WAIT_SECONDS, lambda: address in self._try_topology(current))
            self.say("3/4 copying missing replicas and balancing volumes")
            self._fix_replication(current)
            self.shell(current, ["volume.balance -apply"])
            self.say(f"4/4 activating {name} in the balancer")
            self.store.update_node(self.store.load(), name, {"draining": False})
            self._activate(f"{name} in the balancer")
            return {"added": name, "volumes": {a: len(v) for a, v in self.topology(self.store.load()).items()}}

        return self._guard("add", name, snapshot, body)

    def _try_topology(self, state: dict[str, Any]) -> dict[str, set[int]]:
        try:
            return self.topology(state)
        except FleetError:
            return {}

    def remove(self, name: str) -> dict[str, Any]:
        state = self.store.load()
        self._require(model.plan_remove(state, name))
        snapshot = copy.deepcopy(state)
        address = self.server_address(state["nodes"][name])

        def body() -> dict[str, Any]:
            self.say(f"1/5 holding {name} out of the balancer")
            self.store.update_node(self.store.load(), name, {"draining": True})
            self._activate(f"the balancer without {name}")
            current = self.store.load()
            self.say("2/5 putting the volume server in maintenance mode")
            self.shell(current, [f"volumeServer.state -nodes {address} -maintenanceOn"])
            self.say("3/5 moving every volume off the node")
            self.shell(current, [f"volumeServer.evacuate -node {address} -apply"])
            self.sleep(5)
            self.say("4/5 checking replication")
            topology = self.topology(current)
            if topology.get(address):
                raise FleetError(f"{name} still holds volumes {sorted(topology[address])}")
            lost = under_replicated(topology, ignore=address)
            if lost:
                self._fix_replication(current, exclude=set())
                lost = under_replicated(self.topology(current), ignore=address)
            if lost:
                raise FleetError(f"Volumes {lost} would be under-replicated without {name}")
            self.say("5/5 removing the node from the inventory")
            self.store.remove_node(self.store.load(), name)
            self._activate("the allowlists without the node")
            return {"removed": name, "next": f"{name} keeps running with its data until you stop it; wipe its object-store volume before you reuse the host"}

        return self._guard("remove", name, snapshot, body)

    def replace(self, old: str, new: str, *, failed: bool = False) -> dict[str, Any]:
        state = self.store.load()
        self._require(model.plan_replace(state, old, new))
        snapshot = copy.deepcopy(state)
        was_master = old in model.masters(state)

        def body() -> dict[str, Any]:
            if was_master:
                self.say(f"1/6 {new} takes the master seat of {old}")
                with self.store.transaction() as candidate:
                    candidate["features"]["object_store"]["masters"] = [new if name == old else name for name in model.masters(candidate)]
            self.store.update_node(self.store.load(), new, {"draining": True})
            if failed:
                self.say(f"2/6 {old} is marked failed: it is disabled and not contacted")
                self.store.update_node(self.store.load(), old, {"enabled": False, "draining": True})
            else:
                self.store.update_node(self.store.load(), old, {"draining": True})
            current = self.store.load()
            self.say(f"3/6 deploying {new} held out of the balancer")
            self._activate(f"{new}")
            current = self.store.load()
            gone = {old} if failed else set()
            self._wait(f"{new} to join the cluster", WAIT_SECONDS, lambda: self.server_address(current["nodes"][new]) in self._try_topology_without(current, gone))
            if was_master:
                self.say(f"4/6 removing {old} from the Raft group")
                self._remove_raft_member(current, store_address(current, current["nodes"][old]), exclude=gone | {old} if failed else set())
            self.say("5/6 copying missing replicas")
            self._fix_replication(current, exclude=gone)
            self.store.update_node(self.store.load(), new, {"draining": False})
            self._activate(f"{new} in the balancer")
            current = self.store.load()
            if not failed:
                address = self.server_address(current["nodes"][old])
                self.shell(current, [f"volumeServer.state -nodes {address} -maintenanceOn"])
                self.shell(current, [f"volumeServer.evacuate -node {address} -apply"])
            self.say(f"6/6 removing {old} from the inventory")
            self.store.remove_node(self.store.load(), old)
            self._activate("the allowlists without the old node")
            return {"replaced": old, "with": new}

        return self._guard("replace", old, snapshot, body, other=new)

    def _try_topology_without(self, state: dict[str, Any], gone: set[str]) -> dict[str, set[int]]:
        try:
            return self.topology(state, exclude=gone)
        except FleetError:
            return {}

    def _remove_raft_member(self, state: dict[str, Any], address: str, *, exclude: set[str]) -> None:
        listing = self.shell(state, ["cluster.raft.ps"], exclude=exclude)
        member = next((token for token in re.findall(r"\S+", listing) if token.startswith(f"{address}:{model.MASTER_PORT}")), None)
        if member is None:
            return
        self.shell(state, [f"cluster.raft.remove -id {shlex.quote(member)}"], exclude=exclude)

    # -- status ------------------------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        state = self.store.load()
        kind = model.kind(state)
        result: dict[str, Any] = {"kind": kind, "replication": model.REPLICATION}
        if kind != "distributed":
            return result
        topology = self.topology(state)
        result.update({
            "masters": model.masters(state),
            "nodes": [{"name": n["name"], "address": self.server_address(n), "draining": bool(n.get("draining")), "volumes": len(topology.get(self.server_address(n), set()))}
                      for n in model.store_nodes(state)],
            "under_replicated": under_replicated(topology),
        })
        return result
