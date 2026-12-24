"""Plans for adding, removing and re-roling a node without interrupting traffic or the control plane.

A plan says what a change will do, in order, or why it must not run. It reads only the fleet state, so it is the same in the
CLI and on the Fleet web page and changes nothing. The steps that touch hosts and the control plane run in `node_lifecycle_ops`.
The object store keeps its own plans (`object_store.plan_add`, `plan_remove`); the control role keeps the `control` commands.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from . import application, clickhouse_cluster, database_cluster, dns_distribution, hub_telemetry, monitoring_cluster, object_store
from .management import nameserver_holders, shared_addresses, shared_addresses_of
from .object_store import LifecyclePlan, PlanStep

EDGE_ROLES = frozenset({"edge", "dns-edge"})
DNS_ROLES = frozenset({"dns", "dns-edge"})
# A role change keeps the host's other services and data. Any other change of role is a new host: remove one, add the other.
ROLE_CHANGES = {("edge", "dns-edge"), ("dns-edge", "edge"), ("dns", "dns-edge"), ("dns-edge", "dns")}
MINIMUM_DNS_NODES = 2
# A shared address stays safe to serve when one node fails only if two others still announce it.
MINIMUM_SHARED_SERVERS = 2
# Parent zones commonly hand out nameserver glue with a two-day TTL: a resolver may keep asking the old address that long.
GLUE_HOLD_SECONDS = 172_800


def dns_only_refusal(state: dict[str, Any], name: str) -> str | None:
    """With zone transfers the edge agent gives a DNS node its transfer key and its zones, and a `dns` host runs no agent."""
    if dns_distribution.lightning_enabled(state):
        return None
    return (f"{name} would get no new zones as a dns node: with zone transfers the edge agent on the host sets them up, and the dns role runs no edge agent. "
            "Use the role dns-edge, or the Lightning Stream DNS distribution")


def _refuse(plan: LifecyclePlan, reason: str) -> LifecyclePlan:
    plan.refusal = reason
    plan.steps = []
    return plan


def _enabled(state: dict[str, Any], roles: frozenset[str], *, without: str) -> list[str]:
    return sorted(n for n, v in state["nodes"].items() if n != without and v["role"] in roles and v.get("enabled", True))


def _parse(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def glue_wait_left(state: dict[str, Any], name: str, now: dt.datetime | None = None) -> int:
    """Seconds until resolvers can no longer hold a glue address of `name` that the operator moved to another node."""
    released = (state["global"].get("nameserver_released") or {}).get(name)
    if not released:
        return 0
    now = now or dt.datetime.now(dt.timezone.utc)
    return max(0, int(GLUE_HOLD_SECONDS - (now - _parse(released)).total_seconds()))


def _dns_removal_refusal(state: dict[str, Any], name: str, now: dt.datetime | None) -> str | None:
    """Why a host must keep its DNS role, or None. Shared by `remove` and the role change that drops DNS."""
    remaining = _enabled(state, DNS_ROLES, without=name)
    if len(remaining) < MINIMUM_DNS_NODES:
        return (f"Removing DNS from {name} leaves {len(remaining)} DNS node(s); the platform needs {MINIMUM_DNS_NODES} so ns1 and ns2 "
                "answer from different hosts. Add a DNS node first")
    held = [label for label, holder in nameserver_holders(state).items() if holder == name]
    if held:
        return (f"{name} answers for {', '.join(held)}.{state['global']['platform_domain']}: the glue at your registrar and the "
                f"System DNS identity point at it. Point {', '.join(held)} at another DNS node at the registrar and in the panel, then run "
                f"`node nameservers` so Fleet records it, and remove {name} after the glue TTL")
    for address, nodes in shared_addresses(state).items():
        others = [n for n in nodes if n != name and n in remaining]
        if name in nodes and len(others) < MINIMUM_SHARED_SERVERS:
            return (f"{name} is one of {len(nodes)} DNS nodes that serve the shared address {address}. Removing its DNS leaves "
                    f"{len(others)}, and a shared address needs at least {MINIMUM_SHARED_SERVERS} others. Add a DNS node that serves it and run "
                    f"`node nameservers --address {address} --nodes ...` to record it, or take {address} out of the System DNS identity and run `node nameservers --address {address} --forget`")
    left = glue_wait_left(state, name, now)
    if left:
        return (f"{name} answered for a platform nameserver until recently. Resolvers may still hold its glue address for "
                f"{left // 3600} h {left % 3600 // 60} min more; remove it after that")
    return None


def _edge_removal_refusal(state: dict[str, Any], name: str) -> str | None:
    if not _enabled(state, EDGE_ROLES, without=name):
        return f"{name} is the last PoP. Add and activate another PoP first, so traffic has somewhere to go"
    if not any(v["role"] == "control" and v.get("enabled", True) for v in state["nodes"].values()):
        return "No enabled control node: the control plane must take the PoP out of DNS before it stops"
    return None


def _edge_drain_steps(name: str) -> list[PlanStep]:
    return [
        PlanStep(f"drain {name} in the control plane", "DNS stops publishing its addresses; the control plane refuses when no other PoP serves a pool"),
        PlanStep("wait until the platform zone without it is on the DNS primary"),
        PlanStep("wait the DNS TTL of the routing records, so resolvers that cached the old answer let it expire", "the PoP keeps serving meanwhile"),
    ]


def _edge_ready_steps(name: str, *, dns: bool) -> list[PlanStep]:
    steps = [PlanStep(f"wait until {name} reports to the control plane with ready cells and has acknowledged every domain placed on it",
                      "no traffic reaches it yet")]
    if dns:
        steps.append(PlanStep(f"wait until the DNS service of {name} holds every zone", "the heartbeat cursor reaches the newest change"))
    return steps


UNFINISHED = frozenset({"running", "failed"})


def _busy(state: dict[str, Any], journal: dict[str, Any] | None) -> str | None:
    if journal and journal.get("status") in UNFINISHED:
        return (f"The last node change ({journal.get('action')} {journal.get('node')}) is {journal.get('status')}. "
                "Run `node rollback`, or finish it, before another change")
    return None


def plan_add(state: dict[str, Any], name: str, *, installed: set[str] | frozenset[str] = frozenset(), journal: dict[str, Any] | None = None) -> LifecyclePlan:
    plan = LifecyclePlan("add", name)
    node = state["nodes"].get(name)
    if node is None:
        return _refuse(plan, f"{name} is not in the plan. Add it first with add-node, then show this plan again")
    if (reason := _busy(state, journal)):
        return _refuse(plan, reason)
    role = node["role"]
    if role == object_store.STORE_ROLE:
        return object_store.plan_add(state, name)
    if role == "control":
        return _refuse(plan, "A second control node is a standby: use `control add-standby`, which copies the database and switches over without a gap")
    if role == application.ROLE:
        return _plan_add_application(plan, state, node)
    if role == database_cluster.ROLE:
        return _refuse(plan, "A database node is installed by the database commands: `database enable` installs the standby and the witness, `database add-replica` a replica")
    if name in installed:
        return _refuse(plan, f"{name} is already installed. To change its role use `node change-role`; to install it again use bootstrap")
    if not node.get("enabled", True):
        return _refuse(plan, f"{name} is disabled")
    steps = [PlanStep(f"install {name} from the current release")]
    if role in EDGE_ROLES:
        if not any(v["role"] == "control" and v.get("enabled", True) for v in state["nodes"].values()):
            return _refuse(plan, "No enabled control node to enroll the PoP with")
        steps = [PlanStep(f"install {name} and enroll it with its service endpoint withdrawn", "DNS does not publish it, and its gateway does not listen yet")]
        steps += _edge_ready_steps(name, dns=role == "dns-edge")
        steps += [PlanStep("release its endpoint", "the gateway binds the addresses and acknowledges them, then DNS publishes the PoP"),
                  PlanStep("wait until DNS publishes it and the platform zone is on the DNS primary")]
    elif role == "dns":
        if (reason := dns_only_refusal(state, name)):
            return _refuse(plan, reason)
        steps += [PlanStep(f"wait until {name} answers the platform zone with the same serial as a serving DNS node"),
                  PlanStep("leave ns1 and ns2 where they are", "the new node answers only the resolvers your routing or a nameserver change sends to it")]
    elif role == "hub":
        if not node.get("draining"):
            return _refuse(plan, f"{name} would be used by edges before it holds the change log. Add it with add-node --role hub --draining")
        steps += [PlanStep(f"wait until {name} has verified the change log up to the newest segment", "edges do not use it yet"),
                  PlanStep("activate it: edges of its region list it first", "apply-config renders the new hub list; each edge keeps the control region as its fallback")]
    elif role == "usage":
        return _refuse(plan, "A usage node holds the usage database. Install it with bootstrap before you point usage at it (configure-database usage)")
    else:
        steps += [PlanStep("apply the configuration to the other nodes", "firewall allowlists and monitoring targets")]
    plan.steps = steps
    return plan


def _plan_add_application(plan: LifecyclePlan, state: dict[str, Any], node: dict[str, Any]) -> LifecyclePlan:
    name = node["name"]
    if not node.get("enabled", True):
        return _refuse(plan, f"{name} is disabled")
    if (reason := application.refusal(state, node)):
        return _refuse(plan, reason)
    if not node.get("draining"):
        return _refuse(plan, f"{name} is already behind the gateway")
    steps = [PlanStep("open the application listeners on the control node", "a new service on its private address, admitted for application nodes only; nothing restarts"),
             PlanStep(f"install {name} from the current release"),
             PlanStep(f"wait until {name} answers its health check from the control node", "no request reaches it yet"),
             PlanStep(f"put {name} behind the control node's gateway", "the gateway reloads its list of nodes without dropping a connection")]
    if not application.clustered(state):
        steps.append(PlanStep("elect one scheduler across the nodes: the control node restarts its application services",
                              f"{name} serves the panels and the API meanwhile; edge agents retry their calls"))
    plan.steps = steps
    return plan


def plan_remove(state: dict[str, Any], name: str, *, journal: dict[str, Any] | None = None, now: dt.datetime | None = None) -> LifecyclePlan:
    plan = LifecyclePlan("remove", name)
    node = state["nodes"].get(name)
    if node is None:
        return _refuse(plan, f"{name} is not in the plan")
    if (reason := _busy(state, journal)):
        return _refuse(plan, reason)
    role = node["role"]
    if duties := monitoring_cluster.duties(state, name):
        return _refuse(plan, f"{name} is a monitoring member ({', '.join(duties)}). Remove it first with `monitoring remove --service {duties[0]} --member {name}`")
    if role == object_store.STORE_ROLE:
        return object_store.plan_remove(state, name)
    if role == "control":
        others = _enabled(state, frozenset({"control"}), without=name)
        if not others:
            return _refuse(plan, f"{name} is the last control node; the panels, the API and every edge depend on it")
        return _refuse(plan, "A control node leaves through the `control` commands: `control switchover` first when it is active, then `control remove-standby`")
    for feature in ("monitoring", "logs"):
        if state["features"][feature].get("host") == name:
            return _refuse(plan, f"{name} is the {feature} host. Move {feature} to another node first (configure-{feature})")
    if role == "usage":
        return _refuse(plan, f"{name} holds the usage database. Move usage to another database first (configure-database usage); Fleet does not move its data")
    if role == database_cluster.ROLE and database_cluster.active(state):
        return _refuse(plan, f"{name} is part of the database cluster. Use `database remove-replica`, `database replace`, or `database disable`")
    steps: list[PlanStep] = []
    if role == application.ROLE:
        if not any(v["role"] == "control" and v.get("enabled", True) for v in state["nodes"].values()):
            return _refuse(plan, "No enabled control node: it must keep serving the panels and the API")
        last = not [n for n in application.nodes(state) if n["name"] != name]
        steps.append(PlanStep("check that the control node answers its health check", "Fleet refuses the removal otherwise: something must keep serving"))
        if last and application.clustered(state):
            steps.append(PlanStep("return the control node to a single scheduler: it restarts its application services", f"{name} serves meanwhile"))
        steps.append(PlanStep(f"take {name} out of the control node's gateway", "then wait for its requests to finish"))
        steps.append(PlanStep(f"stop the services on {name}", "./stop.sh: running jobs finish first; the named volumes stay"))
        if last:
            steps.append(PlanStep("close the application listeners on the control node"))
        steps.append(PlanStep(f"remove {name} from the inventory and apply the configuration to the other nodes", "firewall allowlists and monitoring targets"))
        plan.steps = steps
        return plan
    if clickhouse_cluster.enabled(state) and name in clickhouse_cluster.member_names(state):
        return _refuse(plan, f"{name} is a member of the ClickHouse cluster. Take it out first with `clickhouse remove` or `clickhouse replace`")
    if role == "hub" and hub_telemetry.present(state) and not [n for n in hub_telemetry.hubs(state) if n["name"] != name]:
        return _refuse(plan, f"{name} is the last hub that receives telemetry. Add another hub, or turn hub telemetry off first")
    if role in EDGE_ROLES:
        if (reason := _edge_removal_refusal(state, name)):
            return _refuse(plan, reason)
        steps += _edge_drain_steps(name)
    if role in DNS_ROLES:
        if (reason := _dns_removal_refusal(state, name, now)):
            return _refuse(plan, reason)
        steps.append(PlanStep(f"check with the control plane that no platform nameserver or customer nameserver pair points at {name}", "withdraw it from any anycast route you run first"))
        for address in shared_addresses_of(state, name):
            steps.append(PlanStep(f"check that at least {MINIMUM_SHARED_SERVERS} other DNS nodes still serve the shared address {address}", "Fleet does not withdraw the route; stop announcing it from this node yourself"))
    if role == "hub":
        steps += [PlanStep(f"stop listing {name} on the edges", "apply-config; each edge moves to its other hub or to the control region"),
                  PlanStep("wait one heartbeat interval so every edge has its new hub list")]
    steps.append(PlanStep(f"stop the services on {name}", "./stop.sh: the containers stop and the named volumes stay"))
    steps.append(PlanStep(f"remove {name} from the inventory and apply the configuration to the other nodes", "firewall allowlists, monitoring targets, hub lists"))
    if role in EDGE_ROLES or role == "hub":
        steps.append(PlanStep(f"retire {name} in the control plane", "its row, cells and endpoints are deleted and the shared key epoch rotates"))
    plan.steps = steps
    return plan


def plan_role(state: dict[str, Any], name: str, role: str, *, journal: dict[str, Any] | None = None, now: dt.datetime | None = None) -> LifecyclePlan:
    plan = LifecyclePlan("change-role", name, replacement=role)
    node = state["nodes"].get(name)
    if node is None:
        return _refuse(plan, f"{name} is not in the plan")
    if (reason := _busy(state, journal)):
        return _refuse(plan, reason)
    current = node["role"]
    if current == role:
        return _refuse(plan, f"{name} already has the role {role}")
    if (current, role) not in ROLE_CHANGES:
        return _refuse(plan, f"{current} to {role} is not a role change Fleet makes in place: remove {name} and add a new node with the role {role}")
    if role == "dns" and (reason := dns_only_refusal(state, name)):
        return _refuse(plan, reason)
    steps: list[PlanStep] = []
    if current in EDGE_ROLES:
        if not _enabled(state, EDGE_ROLES, without=name):
            return _refuse(plan, f"{name} is the last PoP; it cannot leave DNS while its services change. Add another PoP first")
        steps += _edge_drain_steps(name)
    if current in DNS_ROLES and role not in DNS_ROLES:
        if (reason := _dns_removal_refusal(state, name, now)):
            return _refuse(plan, reason)
    if role in EDGE_ROLES and current not in EDGE_ROLES:
        steps.append(PlanStep(f"enroll {name} as a PoP with its service endpoint withdrawn"))
    steps.append(PlanStep(f"set the role of {name} to {role} and apply its new bundle", "only this node's services change"))
    if role in EDGE_ROLES:
        steps += _edge_ready_steps(name, dns=role == "dns-edge")
        if current in EDGE_ROLES:
            steps.append(PlanStep(f"undrain {name}", "DNS publishes it again"))
        else:
            steps.append(PlanStep("release its endpoint", "the gateway binds the addresses, then DNS publishes the PoP"))
        steps.append(PlanStep("wait until DNS publishes it and the platform zone is on the DNS primary"))
    else:
        steps.append(PlanStep(f"retire {name} as a PoP in the control plane"))
        steps.append(PlanStep(f"wait until {name} answers the platform zone with the same serial as a serving DNS node"))
    plan.steps = steps
    return plan
