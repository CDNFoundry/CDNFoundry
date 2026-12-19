"""The object store of the change log: which kind runs, where its nodes sit, and what a change to its nodes may do.

Four kinds exist. `off` keeps the log in PostgreSQL. `single` is one SeaweedFS process on the control node. `distributed`
is a SeaweedFS cluster on three or more `object-store` nodes behind one stable address on every control node.
`external` is a service the operator runs (Amazon S3, Cloudflare R2, another S3-compatible store); Fleet only tells
Laravel where it is. This module holds the pure rules: the validation of the stored settings, the choice of masters,
the safe minimums, and the plans of the node lifecycle. The steps that touch hosts live in `object_store_ops`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .common import ValidationError

# auto turns the single node on while a hub node exists; distributed and external are always chosen by the operator.
OBJECT_STORE_MODES = {"auto", "enabled", "disabled", "distributed", "external"}
STORE_ROLE = "object-store"
# Volumes keep two copies on two different nodes (SeaweedFS placement 010: one copy in another rack, every node is a rack).
REPLICATION = "010"
COPIES = 2
# A node may fail and the store must still place both copies, so the cluster serves from at least copies + 1 nodes.
MINIMUM_NODES = COPIES + 1
# Raft masters: an odd number. Three tolerate one failure, five tolerate two.
MASTER_COUNTS = (3, 5)
DEFAULT_BUCKET = "cdnfoundry-change-log"
DEFAULT_REGION = "us-east-1"
BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
REGION_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
EXTERNAL_SECRETS = ("object-store-external-access-key", "object-store-external-secret-key")
# Every port a node publishes. The firewall admits fleet addresses only.
S3_PORT = 8333
MASTER_PORT = 9333
VOLUME_PORT = 8080
FILER_PORT = 8888
NODE_PORTS = ((MASTER_PORT, "tcp"), (MASTER_PORT + 10000, "tcp"), (VOLUME_PORT, "tcp"), (VOLUME_PORT + 10000, "tcp"),
              (FILER_PORT, "tcp"), (FILER_PORT + 10000, "tcp"), (S3_PORT, "tcp"))


def entry(state: dict[str, Any]) -> dict[str, Any]:
    return state.get("features", {}).get("object_store", {"mode": "auto"})


def kind(state: dict[str, Any]) -> str:
    """off, single, distributed or external, after `auto` has looked for a hub node."""
    mode = entry(state).get("mode", "auto")
    if mode == "auto":
        return "single" if any(n.get("role") == "hub" and n.get("enabled", True) for n in state.get("nodes", {}).values()) else "off"
    return {"enabled": "single", "disabled": "off"}.get(mode, mode)


def object_store_enabled(state: dict[str, Any]) -> bool:
    """The single SeaweedFS service runs on the control node."""
    return kind(state) == "single"


def active(state: dict[str, Any]) -> bool:
    """Laravel writes the log to an object store (any kind), instead of serving it from PostgreSQL alone."""
    return kind(state) != "off"


def store_nodes(state: dict[str, Any], *, enabled_only: bool = True) -> list[dict[str, Any]]:
    nodes = [n for n in state.get("nodes", {}).values() if n.get("role") == STORE_ROLE and (n.get("enabled", True) or not enabled_only)]
    return sorted(nodes, key=lambda n: n["name"])


def serving_nodes(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Store nodes the balancer sends requests to: enabled and not draining."""
    return [n for n in store_nodes(state) if not n.get("draining")]


def masters(state: dict[str, Any]) -> list[str]:
    return list(entry(state).get("masters") or [])


def choose_masters(state: dict[str, Any]) -> list[str]:
    """The first three enabled store nodes by name. A larger cluster keeps three masters; more are an operator choice."""
    names = [n["name"] for n in store_nodes(state)]
    return names[:3]


def normalize_external(config: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    """The settings of an external service; every field not given keeps its previous value."""
    endpoint = str(config.get("endpoint") or previous.get("endpoint") or "").strip()
    parts = urlsplit(endpoint)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValidationError("An external object store needs an https endpoint such as https://s3.eu-central-1.amazonaws.com, with no credentials or path (TLS is required)")
    bucket = str(config.get("bucket") or previous.get("bucket") or DEFAULT_BUCKET)
    if not BUCKET_RE.fullmatch(bucket) or ".." in bucket:
        raise ValidationError(f"Invalid bucket name: {bucket!r}")
    region = str(config.get("region") or previous.get("region") or DEFAULT_REGION)
    if not REGION_RE.fullmatch(region):
        raise ValidationError(f"Invalid region: {region!r}")
    path_style = config.get("path_style", previous.get("path_style", True))
    if not isinstance(path_style, bool):
        raise ValidationError("path_style must be true or false")
    return {"endpoint": f"https://{parts.netloc}", "bucket": bucket, "region": region, "path_style": path_style}


def validate_feature(state: dict[str, Any]) -> None:
    """The stored settings and the shape of a distributed cluster. Called on every write of the inventory."""
    section = entry(state)
    mode = section.get("mode", "auto")
    if mode not in OBJECT_STORE_MODES:
        raise ValidationError("Invalid object store mode")
    if mode == "external":
        normalize_external(section, {})
    if mode != "distributed":
        return
    members = store_nodes(state)
    chosen = masters(state)
    if len(set(chosen)) != len(chosen) or len(chosen) not in MASTER_COUNTS:
        raise ValidationError(f"The distributed object store needs {' or '.join(str(c) for c in MASTER_COUNTS)} masters; it has {len(chosen)}")
    missing = [name for name in chosen if name not in {n["name"] for n in members}]
    if missing:
        raise ValidationError(f"Master {', '.join(missing)} is not an enabled object-store node. Replace a master with `object-store replace`; it cannot be removed or disabled while it is one")
    if len(members) < MINIMUM_NODES:
        raise ValidationError(
            f"The distributed object store keeps {COPIES} copies and needs at least {MINIMUM_NODES} enabled object-store nodes; "
            f"this change leaves {len(members)}")
    if len(serving_nodes(state)) < COPIES:
        raise ValidationError(f"The balancer needs at least {COPIES} object-store nodes that are not draining; this change leaves {len(serving_nodes(state))}")


def validate_state(state: dict[str, Any]) -> None:
    validate_feature(state)
    for node in store_nodes(state, enabled_only=False):
        if node.get("public_ipv4") in (None, "", "0.0.0.0"):
            raise ValidationError(f"Object-store node {node['name']} needs a public IPv4 address, because the cluster addresses its members by it")


@dataclass
class PlanStep:
    label: str
    detail: str = ""


@dataclass
class LifecyclePlan:
    """What a node change will do, in order. `refusal` is set when the change must not run."""

    action: str
    node: str
    steps: list[PlanStep] = field(default_factory=list)
    refusal: str | None = None
    replacement: str | None = None

    def describe(self) -> list[str]:
        title = f"{self.action} {self.node}" + (f" with {self.replacement}" if self.replacement else "")
        if self.refusal:
            return [f"Refused: {title}", f"  {self.refusal}"]
        lines = [f"Plan: {title}"]
        for number, step in enumerate(self.steps, 1):
            lines.append(f"  {number}. {step.label}" + (f" ({step.detail})" if step.detail else ""))
        lines.append("  Rollback: the previous inventory is restored and the old state is activated again if a step fails.")
        return lines


def _refuse(plan: LifecyclePlan, reason: str) -> LifecyclePlan:
    plan.refusal = reason
    plan.steps = []
    return plan


def plan_add(state: dict[str, Any], name: str) -> LifecyclePlan:
    plan = LifecyclePlan("add", name)
    node = state.get("nodes", {}).get(name)
    if node is None:
        return _refuse(plan, f"{name} is not in the plan. Add it first: add-node --role {STORE_ROLE} --draining")
    if node["role"] != STORE_ROLE:
        return _refuse(plan, f"{name} has the role {node['role']}, not {STORE_ROLE}")
    if kind(state) != "distributed":
        return _refuse(plan, "The object store is not distributed. Run configure-object-store --mode distributed after the first three nodes exist")
    if not node.get("enabled", True):
        return _refuse(plan, f"{name} is disabled")
    plan.steps = [
        PlanStep("deploy the node while it is held out of the balancer", "it joins the cluster and receives no request yet"),
        PlanStep("wait until the master lists the node and its volume server answers"),
        PlanStep("fix under-replicated volumes and rebalance volumes onto the new node", "weed shell volume.fix.replication, volume.balance"),
        PlanStep("activate the node: add it to the balancer on every control node"),
    ]
    return plan


def plan_remove(state: dict[str, Any], name: str) -> LifecyclePlan:
    plan = LifecyclePlan("remove", name)
    node = state.get("nodes", {}).get(name)
    if node is None or node["role"] != STORE_ROLE:
        return _refuse(plan, f"{name} is not an object-store node")
    if kind(state) != "distributed":
        return _refuse(plan, "The object store is not distributed")
    if name in masters(state):
        return _refuse(plan, f"{name} is a Raft master ({', '.join(masters(state))}); removing it would drop below {len(masters(state))} masters and risk the quorum. Use `object-store replace {name} NEW` to move its master seat to another node first")
    remaining = [n for n in serving_nodes(state) if n["name"] != name]
    if len(remaining) < MINIMUM_NODES:
        return _refuse(plan, f"The store keeps {COPIES} copies and needs {MINIMUM_NODES} serving nodes; removing {name} leaves {len(remaining)}. Add a node first")
    plan.steps = [
        PlanStep("hold the node out of the balancer on every control node", "activate the target before draining the source"),
        PlanStep("put the volume server in maintenance mode so it takes no new volume"),
        PlanStep("move every volume off the node", "weed shell volumeServer.evacuate"),
        PlanStep("check that no volume is under-replicated and the node holds none", f"every volume must have {COPIES} copies on other nodes"),
        PlanStep("remove the node from the inventory and from every firewall allowlist"),
    ]
    return plan


def plan_replace(state: dict[str, Any], old: str, new: str) -> LifecyclePlan:
    plan = LifecyclePlan("replace", old, replacement=new)
    nodes = state.get("nodes", {})
    if old not in nodes or nodes[old]["role"] != STORE_ROLE:
        return _refuse(plan, f"{old} is not an object-store node")
    if new not in nodes or nodes[new]["role"] != STORE_ROLE:
        return _refuse(plan, f"{new} must be an object-store node already in the plan (add-node --role {STORE_ROLE} --draining)")
    if old == new:
        return _refuse(plan, "A node cannot replace itself")
    if kind(state) != "distributed":
        return _refuse(plan, "The object store is not distributed")
    if new in masters(state):
        return _refuse(plan, f"{new} is already a master; choose a node that is not")
    if not nodes[new].get("enabled", True):
        return _refuse(plan, f"{new} is disabled")
    is_master = old in masters(state)
    steps = [PlanStep(f"deploy {new} held out of the balancer" + (f", as a Raft master taking the seat of {old}" if is_master else ""))]
    if is_master:
        steps += [PlanStep("let the new master join the Raft group", "it is started with the final master list and joins the leader"),
                  PlanStep(f"remove {old} from the Raft group", "weed shell cluster.raft.remove, after the new master is a voter"),
                  PlanStep("restart the other masters one at a time with the new master list")]
    steps += [
        PlanStep(f"copy the missing replicas to {new}" , "weed shell volume.fix.replication until nothing is under-replicated"),
        PlanStep(f"activate {new} in the balancer and hold {old} out of it"),
        PlanStep(f"move any volume still on {old} away (skipped when {old} is dead)", "weed shell volumeServer.evacuate"),
        PlanStep(f"remove {old} from the inventory"),
    ]
    plan.steps = steps
    return plan
