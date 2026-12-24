"""Optional telemetry through the regional hubs.

Without the `hub_telemetry` section every collector inserts into ClickHouse itself, as before. With it, the collector of
an edge or DNS host sends its events to a hub of its region over an acknowledged, mutually authenticated connection, and
the hub inserts them in large batches. A small relay beside the collector uses the second hub when the first does not
answer. Nothing on the request path waits for any of this.

The collector keeps the names of its sinks, so the events waiting in its disk buffers are delivered by whichever kind of
sink reads them next.

Turning it off takes two steps, so nothing a hub has buffered is lost: `draining` sends the collectors straight to
ClickHouse again while the hubs deliver what they hold, and `disabled` then removes the hub collectors.
"""
from __future__ import annotations

import copy
from typing import Any

from . import network
from .common import ValidationError

FEATURE = "hub_telemetry"
SENDER_ROLES = frozenset({"edge", "dns", "dns-edge"})
# The name every hub certificate carries, so a relay checks either hub the same way.
SERVER_NAME = "telemetry-hub.cdnf.internal"
# One listener per sink, so each keeps its own reserved buffer on the hub and events need no routing field.
PORTS = {"clickhouse_edge": 6441, "clickhouse_edge_counts": 6442, "clickhouse_security": 6443,
         "clickhouse_dns": 6444, "clickhouse_origin_probes": 6445}
GIGABYTE = 1073741824
HUB_BUFFERS = {"clickhouse_edge": 4 * GIGABYTE, "clickhouse_edge_counts": GIGABYTE, "clickhouse_security": GIGABYTE,
               "clickhouse_dns": 2 * GIGABYTE, "clickhouse_origin_probes": GIGABYTE}
# About 100,000 rows or 5 seconds a table; the byte bound caps the memory one batch can take.
HUB_BATCH = {"max_events": 100000, "max_bytes": 33554432, "timeout_secs": 5}
CERTIFICATES = "/etc/cdnf/telemetry"
# The transforms whose output carries an id the collector sets: two equal count records stay two, and a row keeps its id when sent again.
IDENTIFIED = ("safe_edge_events", "safe_dns_events")


def section(state: dict[str, Any]) -> dict[str, Any]:
    value = (state.get("features") or {}).get(FEATURE)
    return value if isinstance(value, dict) else {}


def enabled(state: dict[str, Any]) -> bool:
    """The collectors send to the hubs."""
    return section(state).get("mode") == "enabled"


def present(state: dict[str, Any]) -> bool:
    """The hubs run their collectors: while the collectors send to them, and while they deliver what is left."""
    return section(state).get("mode") in {"enabled", "draining"}


def change_refusal(state: dict[str, Any], mode: str) -> str | None:
    if mode == "disabled" and enabled(state):
        return "Switch to --mode draining first and apply it: the hubs deliver what they hold while the collectors go back to ClickHouse"
    if mode == "draining" and not present(state):
        return "Hub telemetry is off; there is nothing to drain"
    return None


def hubs(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The hubs that may receive telemetry: enabled, not being added or removed, and reachable privately."""
    return sorted((n for n in state["nodes"].values()
                   if n["role"] == "hub" and n.get("enabled", True) and not n.get("draining") and (n.get("private_address") or network.enabled(state))),
                  key=lambda n: n["name"])


def hubs_for(state: dict[str, Any], node: dict[str, Any]) -> list[dict[str, Any]]:
    """The hubs of the host's region first, at most two: the first receives, the second takes over."""
    return sorted(hubs(state), key=lambda hub: (hub["region"] != node["region"], hub["name"]))[:2]


def address(state: dict[str, Any], sender: str, hub: str) -> str:
    """The address a sender uses for a hub: the private network's path between the two, or the entered private address."""
    return network.reach(state, sender, hub) or str(state["nodes"][hub].get("private_address") or "")


def senders(state: dict[str, Any], hub: str) -> list[str]:
    """The hosts whose collector may send to this hub, as first or second choice."""
    return sorted(name for name, node in state["nodes"].items()
                  if node["role"] in SENDER_ROLES and node.get("enabled", True) and hub in {item["name"] for item in hubs_for(state, node)})


def listen_addresses(state: dict[str, Any], hub: str) -> list[str]:
    """Where a hub's collector listens. Empty for a hub that receives nothing."""
    if hub not in {item["name"] for item in hubs(state)}:
        return []
    found = {address(state, sender, hub) for sender in senders(state, hub)} - {""}
    return sorted(found or {str(state["nodes"][hub].get("private_address") or "")} - {""})


def validate(state: dict[str, Any]) -> None:
    raw = (state.get("features") or {}).get(FEATURE)
    if raw is None:
        return
    if set(raw) - {"mode"} or raw.get("mode") not in {"enabled", "draining", "disabled"}:
        raise ValidationError("hub_telemetry has one setting, mode: enabled, draining or disabled")
    if not present(state):
        return
    if state["features"].get("monitoring", {}).get("mode", "disabled") == "disabled":
        raise ValidationError("Hub telemetry needs telemetry: run configure-monitoring first")
    if not hubs(state):
        raise ValidationError("Hub telemetry needs a hub with a private address. Set it with update-node --node <hub> --private-address <address>, "
                              "or turn the private network on with `network apply`")


def with_ids(base: dict[str, Any]) -> dict[str, Any]:
    """The collector's configuration with an id on every row and count record."""
    config = copy.deepcopy(base)
    for name in IDENTIFIED:
        transform = config["transforms"][name]
        transform["source"] = transform["source"].rstrip("\n") + "\n.event_id = uuid_v4()\n"
    return config


def _clickhouse_sinks(config: dict[str, Any]) -> list[str]:
    found = [name for name, sink in config["sinks"].items() if sink["type"] == "clickhouse"]
    unknown = sorted(set(found) - set(PORTS))
    if unknown:
        raise ValidationError(f"No hub listener is assigned to the telemetry sink {', '.join(unknown)}")
    return found


def sender_config(base: dict[str, Any]) -> dict[str, Any]:
    """The collector of an edge or DNS host: the same pipeline, sent to the relay instead of ClickHouse."""
    config = with_ids(base)
    for name in _clickhouse_sinks(config):
        sink = config["sinks"][name]
        config["sinks"][name] = {
            "type": "vector", "inputs": sink["inputs"], "address": f"telemetry-relay:{PORTS[name]}", "compression": True,
            "buffer": sink["buffer"],
            # A hub that does not answer is retried through the relay, which then picks the other one.
            "request": {"retry_initial_backoff_secs": 1, "retry_max_duration_secs": 30, "timeout_secs": 10},
        }
    return config


def hub_config(base: dict[str, Any]) -> dict[str, Any]:
    """A hub's collector: authenticated listeners, large batches, and an acknowledgement only once an event is on disk."""
    sources: dict[str, Any] = {"internal_metrics": {"type": "internal_metrics"}}
    sinks: dict[str, Any] = {}
    for name in _clickhouse_sinks(base):
        source = f"from_{name}"
        sources[source] = {
            "type": "vector", "address": f"0.0.0.0:{PORTS[name]}",
            "tls": {"enabled": True, "crt_file": f"{CERTIFICATES}/server.crt", "key_file": f"{CERTIFICATES}/server.key",
                    "ca_file": f"{CERTIFICATES}/ca.crt", "verify_certificate": True},
        }
        sink = copy.deepcopy(base["sinks"][name])
        sink.update({
            "inputs": [source], "batch": dict(HUB_BATCH), "acknowledgements": {"enabled": True},
            # A full buffer holds the senders back; their own disk buffers then take the events.
            "buffer": {"type": "disk", "max_size": HUB_BUFFERS[name], "when_full": "block"},
            "request": {"retry_initial_backoff_secs": 1, "retry_max_duration_secs": 30, "timeout_secs": 30},
        })
        sinks[name] = sink
    sinks["prometheus"] = {**base["sinks"]["prometheus"], "inputs": ["internal_metrics"]}
    return {"data_dir": base["data_dir"], "sources": sources, "sinks": sinks}


def relay_config(state: dict[str, Any], node: dict[str, Any]) -> str:
    """Plain connections from the collector on this host, mutually authenticated ones to the hubs."""
    chosen = hubs_for(state, node)
    if not chosen:
        raise ValidationError(f"{node['name']}: no hub can receive its telemetry")
    blocks = []
    for name, port in PORTS.items():
        servers = ""
        for index, hub in enumerate(chosen):
            value = address(state, node["name"], hub["name"])
            if not value:
                raise ValidationError(f"{node['name']}: no path to the hub {hub['name']} yet; run `network apply`")
            host = f"[{value}]" if ":" in value else value
            servers += f"        server {host}:{port} max_fails=1 fail_timeout=10s{' backup' if index else ''};\n"
        blocks.append(f"""    upstream {name} {{
{servers}    }}
    server {{
        listen {port};
        proxy_pass {name};
        proxy_connect_timeout 2s;
        proxy_timeout 60s;
        proxy_socket_keepalive on;
        proxy_ssl on;
        # A hub refuses a resumed session that carries a client certificate, so every connection makes a full handshake.
        proxy_ssl_session_reuse off;
        proxy_ssl_protocols TLSv1.2 TLSv1.3;
        proxy_ssl_certificate {CERTIFICATES}/client.crt;
        proxy_ssl_certificate_key {CERTIFICATES}/client.key;
        proxy_ssl_trusted_certificate {CERTIFICATES}/ca.crt;
        proxy_ssl_verify on;
        proxy_ssl_name {SERVER_NAME};
        proxy_ssl_server_name on;
    }}
""")
    return ("# Rendered by cdnfoundry-fleet. Do not edit.\nworker_processes 1;\nerror_log /dev/stderr warn;\npid /var/run/nginx.pid;\n"
            "events { worker_connections 256; }\nstream {\n" + "".join(blocks) + "}\n")


def firewall_rules(state: dict[str, Any], node: dict[str, Any]) -> list[tuple[int, str, str]]:
    """Which hosts may reach this hub's listeners."""
    if not present(state) or node["role"] != "hub":
        return []
    rules: list[tuple[int, str, str]] = []
    for name, sender in sorted(state["nodes"].items()):
        if sender["role"] not in SENDER_ROLES or not sender.get("enabled", True):
            continue
        for field in ("private_address", "public_ipv4", "public_ipv6"):
            if value := sender.get(field):
                rules += [(port, str(value), "tcp") for port in PORTS.values() if (port, str(value), "tcp") not in rules]
    return rules
