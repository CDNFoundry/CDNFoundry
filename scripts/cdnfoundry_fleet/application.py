"""Optional application nodes: more hosts that run the panels, the API and the workers behind the control node's gateway.

The control node keeps the databases, both Valkey instances, the private services, the gateway and every local file. An
application node runs the same release (core, web, Horizon, scheduler) and reaches those services on the control node's
private address. Nothing here changes a fleet without an application node.
"""
from __future__ import annotations

from typing import Any

from . import network
from .common import ValidationError
from .ha import enabled as ha_enabled, validate_replication_address

ROLE = "application"
WEB_PORT = 8080
# Service name on the control node -> (port published on its private address, port of the service). An application node maps
# each name to that address, so the application's settings stay the same on every node. The second Valkey and Vector's
# metrics take another published port, because the first port is already used.
LISTENERS: dict[str, tuple[int, int]] = {
    "control-db": (5432, 5432),
    "redis": (6379, 6379),
    "cache": (6380, 6379),
    "pdns-primary": (8081, 8081),
    "clickhouse": (8123, 8123),
    "prometheus": (9090, 9090),
    "loki": (3100, 3100),
    "alertmanager": (9093, 9093),
    "object-store": (8333, 8333),
    "vector": (9698, 9598),
}
# The services of the release an application node runs. Their dependencies on the databases are on the control node.
APPLICATION_SERVICES = ("core", "web", "horizon", "scheduler", "octane")
REMOTE_DEPENDENCIES = ("control-db", "redis", "cache")
TRUSTED_PROXIES = "127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"


def section(state: dict[str, Any]) -> dict[str, Any]:
    value = (state.get("features") or {}).get("application")
    return value if isinstance(value, dict) else {}


def nodes(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The enabled application nodes, by name."""
    return [node for _, node in sorted(state["nodes"].items()) if node["role"] == ROLE and node.get("enabled", True)]


def serving(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The application nodes the gateway sends requests to."""
    return [node for node in nodes(state) if not node.get("draining")]


def enabled(state: dict[str, Any]) -> bool:
    return bool(nodes(state))


def clustered(state: dict[str, Any]) -> bool:
    """Whether the control node takes part in the scheduler election. The lifecycle turns it on after the first application node serves."""
    return enabled(state) and bool(section(state).get("cluster"))


def control_node(state: dict[str, Any]) -> dict[str, Any]:
    for _, node in sorted(state["nodes"].items()):
        if node["role"] == "control" and node.get("enabled", True):
            return node
    raise ValidationError("An application node needs an enabled control node")


def address(node: dict[str, Any]) -> str:
    return str(node.get("private_address") or "")


def peer_address(state: dict[str, Any], source: dict[str, Any], target: dict[str, Any]) -> str:
    """The address `source` uses to reach `target`: the one the private network chose, else the entered private address."""
    return network.reach(state, source["name"], target["name"]) or address(target)


def bracketed(value: str) -> str:
    return f"[{value}]" if ":" in value else value


def validate_private_address(value: str) -> str:
    try:
        return validate_replication_address(value)
    except ValidationError as exc:
        raise ValidationError(f"Private address {value!r} is not a private address. Application traffic to the databases and between the gateway "
                              "and the node is not encrypted, so it must stay on a private network or VPN.") from exc


def refusal(state: dict[str, Any], node: dict[str, Any]) -> str | None:
    """Why this application node cannot be part of the fleet, or None."""
    if ha_enabled(state):
        return ("Application nodes and a two-node control plane do not work together yet: a promoted standby would have to move every "
                "application node. Remove one of them first")
    controls = [n for n in state["nodes"].values() if n["role"] == "control" and n.get("enabled", True)]
    if not controls:
        return "An application node needs an enabled control node"
    if network.enabled(state):
        return None  # the private network gives every pair its address
    if not address(controls[0]):
        return f"The control node {controls[0]['name']} has no private address. Set it with update-node --private-address"
    if not address(node):
        return f"{node['name']} has no private address. Set it with --private-address"
    if address(node) == address(controls[0]):
        return f"{node['name']} and the control node have the same private address"
    return None


def validate(state: dict[str, Any]) -> None:
    for node in state.get("nodes", {}).values():
        if node.get("private_address"):
            validate_private_address(node["private_address"])
    for node in nodes(state):
        if reason := refusal(state, node):
            raise ValidationError(reason)
    used = [address(node) for node in nodes(state) if address(node)]
    if len(used) != len(set(used)):
        raise ValidationError("Two application nodes have the same private address")


def listened(services: dict[str, Any]) -> list[str]:
    """The listener names whose service this control node runs. The object store answers under one name in every mode."""
    present = set(services)
    if "clickhouse-router" in present:  # with a ClickHouse cluster every application node reaches the servers itself
        present.discard("clickhouse")
    if "object-store-balancer" in present:
        present.add("object-store")
    return [name for name in LISTENERS if name in present]


def listeners_config(names: list[str]) -> str:
    servers = "".join(
        f"  server {{ listen {published}; set $target {name}; proxy_pass $target:{port}; proxy_connect_timeout 3s; proxy_timeout 1h; }}\n"
        for name, (published, port) in LISTENERS.items() if name in names)
    return ("# Rendered by cdnfoundry-fleet. Do not edit.\n"
            "pid /var/run/listeners.pid;\nworker_processes 1;\nerror_log stderr warn;\n"
            "worker_rlimit_nofile 16384;\nevents { worker_connections 4096; }\n"
            "stream {\n  resolver 127.0.0.11 valid=5s;\n" + servers + "}\n")


def upstreams_config(state: dict[str, Any]) -> str:
    """What the control gateway adds to its reverse proxy. Without a serving application node it adds nothing."""
    header = "# Rendered by cdnfoundry-fleet. Do not edit.\n"
    members = serving(state)
    if not members:
        return header
    control = control_node(state)
    upstreams = " ".join(f"http://{bracketed(peer_address(state, control, node))}:{WEB_PORT}" for node in members)
    return header + f"""to {upstreams}
lb_policy least_conn
# A request that reaches no node, or a read that fails on one, is sent to another.
lb_try_duration 10s
lb_try_interval 250ms
fail_duration 10s
max_fails 1
health_uri /api/health
health_interval 3s
health_timeout 2s
health_status 2xx
"""


def apply_control(state: dict[str, Any], node: dict[str, Any], services: dict[str, Any]) -> None:
    """Publish the listeners of the control node on its private address."""
    relay = services.get("application-listeners")
    if relay is None:
        return
    # One binding per address an application node uses: a private path and a tunnel can be in use side by side.
    binds = sorted({bracketed(peer_address(state, member, node)) for member in nodes(state)})
    relay["ports"] = [f"{bind}:{LISTENERS[name][0]}:{LISTENERS[name][0]}/tcp" for bind in binds for name in listened(services)]


def apply_node(state: dict[str, Any], node: dict[str, Any], services: dict[str, Any]) -> None:
    """Point an application node's services at the control node."""
    control = control_node(state)
    hosts = [f"{name}={peer_address(state, node, control)}" for name in LISTENERS]
    for name in APPLICATION_SERVICES:
        service = services.get(name)
        if service is None:
            continue
        depends = service.get("depends_on")
        if isinstance(depends, dict):
            for dependency in REMOTE_DEPENDENCIES:
                depends.pop(dependency, None)
        if name != "web":
            service["extra_hosts"] = list(hosts)
            # The gateway reaches this node from the control node's private address, so its forwarded headers are trusted.
            service["environment"] = {**service.get("environment", {}), "TRUSTED_PROXIES": f"{TRUSTED_PROXIES},{peer_address(state, node, control)}"}


def environment(state: dict[str, Any], node: dict[str, Any]) -> dict[str, str]:
    """What differs on an application node from the control node's application settings."""
    return {
        "APPLICATION_NODE_NAME": node["name"],
        "APPLICATION_NODE_KIND": ROLE,
        "CONTROL_BIND": f"{bracketed(peer_address(state, control_node(state), node))}:{WEB_PORT}",
        "CONTROL_NODE_NAME": "",
        "CONTROL_PEER_ADDRESSES": "",
        "REDIS_CACHE_PORT": str(LISTENERS["cache"][0]),
        "VECTOR_METRICS_URL": f"http://vector:{LISTENERS['vector'][0]}/metrics",
    }


def firewall_rules(state: dict[str, Any], node: dict[str, Any]) -> list[tuple[int, str]]:
    """(port, admitted source address) of the private listeners of this node. Every other source is dropped."""
    if not enabled(state):
        return []
    if node["role"] == ROLE:
        return [(WEB_PORT, peer_address(state, node, control_node(state)))]
    if node["role"] == "control":
        return [(published, peer_address(state, node, member)) for published, _ in LISTENERS.values() for member in nodes(state)]
    return []
