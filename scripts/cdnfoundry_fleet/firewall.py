"""Host firewall for internal listeners.

Docker publishes container ports straight through the host's forwarding path, so a
host firewall such as ufw does not see them. This module renders `firewall.sh`, which
puts a default-deny chain in front of every internal listener (exporters, DNSdist
statistics, the PowerDNS transfer port) and admits only the fleet's own addresses.
Public listeners (DNS, HTTP, HTTPS, edge control) are never touched.
"""
from __future__ import annotations

import ipaddress
from typing import Any

from . import application, cache_tier, clickhouse_cluster, database_cluster, hub_telemetry, monitoring_cluster, network, peer_cache
from .dns_distribution import lightning_enabled
from .host_network import serves_http3, stage_of
from .object_store import NODE_PORTS
from .common import ValidationError

# Internal listeners and the roles that publish them. Ports are published by Docker (forwarded path)
# unless listed in HOST_NETWORK_PORTS, which belong to a host-network service.
FORWARDED_PORTS: dict[str, tuple[tuple[int, str], ...]] = {
    "node_exporter": ((9100, "tcp"),),
    "dnsdist_statistics": ((8083, "tcp"),),
    "lightning_stream_metrics": ((8500, "tcp"),),
    "vector_metrics": ((9598, "tcp"), (9599, "tcp")),
    "powerdns_transfer": ((5300, "tcp"), (5300, "udp")),
}
HOST_NETWORK_PORTS: dict[str, tuple[tuple[int, str], ...]] = {
    "edge_gateway_metrics": ((9105, "tcp"),),
}
# The port a regional hub publishes. Agents reach it with mutual TLS; the firewall admits fleet addresses only.
HUB_PORT = 8443
ADDRESS_FIELDS = ("public_ipv4", "public_ipv6", "bind_ipv4", "bind_ipv6", "monitor_ipv4", "monitor_ipv6", "log_ipv4", "log_ipv6")
WILDCARDS = {"0.0.0.0", "::"}


def fleet_addresses(state: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Addresses of every enabled node, split by IP family. Wildcard bind addresses are not sources."""
    v4: set[str] = set()
    v6: set[str] = set()
    for node in state["nodes"].values():
        if not node.get("enabled"):
            continue
        for field in ADDRESS_FIELDS:
            value = node.get(field)
            if not value or value in WILDCARDS:
                continue
            (v4 if ipaddress.ip_address(value).version == 4 else v6).add(value)
    return sorted(v4, key=ipaddress.ip_address), sorted(v6, key=ipaddress.ip_address)


def _first_port(port: int | str) -> int:
    return int(str(port).split(":")[0])


def _restricted_rules(rules: list[tuple[int | str, str] | tuple[int | str, str, str]]) -> str:
    """Published ports admitted for named sources only, not for the whole fleet: the listeners between application and control nodes. A port may be a range, `18611:18618`."""
    if not rules:
        return ""
    by_family: dict[int, dict[tuple[int | str, str], list[str]]] = {4: {}, 6: {}}
    triples = [(rule[0], rule[1], rule[2] if len(rule) > 2 else "tcp") for rule in rules]
    keys = sorted({(port, protocol) for port, _, protocol in triples}, key=lambda key: (_first_port(key[0]), key[1]))
    for port, source, protocol in triples:
        sources = by_family[ipaddress.ip_address(source).version].setdefault((port, protocol), [])
        if source not in sources:
            sources.append(source)
    lines = ["    # Listeners admitted for named hosts only."]
    for version, command in ((4, "iptables"), (6, "ip6tables")):
        lines.append(f'    if [ "$ipt" = "{command}" ]; then')
        for port, protocol in keys:
            for source in by_family[version].get((port, protocol), []):
                lines.append(f'        "$ipt" -w -A "$forward" -p {protocol} -m conntrack --ctorigdstport "{port}" --ctdir ORIGINAL -s "{source}" -j RETURN')
            lines.append(f'        "$ipt" -w -A "$forward" -p {protocol} -m conntrack --ctorigdstport "{port}" --ctdir ORIGINAL -j DROP')
        lines.append("    fi")
    return "\n".join(lines) + "\n"


def _admitted_rules(rules: list[tuple[int, str, str]]) -> str:
    """Sources admitted to a port over a private path of the network, ahead of the default-deny of that port."""
    if not rules:
        return ""
    lines = ["    # Peers on a private path."]
    for version, command in ((4, "iptables"), (6, "ip6tables")):
        chosen = [rule for rule in rules if ipaddress.ip_address(rule[2]).version == version]
        if not chosen:
            continue
        lines.append(f'    if [ "$ipt" = "{command}" ]; then')
        for port, proto, source in chosen:
            lines.append(f'        "$ipt" -w -A "$forward" -p {proto} -m conntrack --ctorigdstport "{port}" --ctdir ORIGINAL -s "{source}" -j RETURN')
            lines.append(f'        "$ipt" -w -A "$input" -p {proto} --dport "{port}" -s "{source}" -j RETURN')
        lines.append("    fi")
    return "\n".join(lines) + "\n"


def _restricted_input_rules(rules: list[tuple[int | str, str]]) -> str:
    """The same admission for a listener a host network container binds itself, so it is judged on the input path."""
    if not rules:
        return ""
    lines = ["    # Listeners on the host admitted for named hosts only."]
    for version, command in ((4, "iptables"), (6, "ip6tables")):
        lines.append(f'    if [ "$ipt" = "{command}" ]; then')
        for port in sorted({port for port, _ in rules}, key=_first_port):
            for _, source in (r for r in rules if r[0] == port and ipaddress.ip_address(r[1]).version == version):
                lines.append(f'        "$ipt" -w -A "$input" -p tcp --dport "{port}" -s "{source}" -j RETURN')
            lines.append(f'        "$ipt" -w -A "$input" -p tcp --dport "{port}" -j DROP')
        lines.append("    fi")
    return "\n".join(lines) + "\n"


def render_firewall_script(state: dict[str, Any], node: dict[str, Any]) -> str:
    """An idempotent root script that applies the default-deny rules for this node and reapplies them after a reboot."""
    v4, v6 = fleet_addresses(state)
    if monitoring_cluster.enabled(state):
        # A member scrapes exporters from its private address when the hosts share a private network.
        private = [monitoring_cluster.address(state, name) for name in sorted(state["nodes"]) if monitoring_cluster.duties(state, name)]
        v4 = [*v4, *(a for a in private if a and ":" not in a and a not in v4)]
        v6 = [*v6, *(a for a in private if ":" in a and a not in v6)]
    published = dict(FORWARDED_PORTS)
    if lightning_enabled(state):
        # Zones travel through the object store; the primary publishes no transfer port.
        published.pop("powerdns_transfer")
    else:
        published.pop("lightning_stream_metrics")
    if node["role"] == "usage":
        published["usage_database"] = ((5432, "tcp"),)
    if node["role"] == "hub":
        published["hub_relay"] = ((HUB_PORT, "tcp"),)
    if node["role"] == "object-store":
        published["object_store_node"] = NODE_PORTS
    if node["name"] in monitoring_cluster.members(state, "loki"):
        published["loki_gateway"] = ((monitoring_cluster.LOKI_GATEWAY_PORT, "tcp"),)
    forwarded = [f"{port}/{proto}" for ports in published.values() for port, proto in ports]
    host = [f"{port}/{proto}" for ports in HOST_NETWORK_PORTS.values() for port, proto in ports]
    # The gateway limits connections per source address. A host whose cells listen on the host network needs the same
    # limit from the kernel; loopback and container traffic left this chain before it.
    # A shared cache publishes its listeners through Docker, or binds them on the host in host network mode.
    # So does a host of the regional cache tier.
    peer_rules: list[tuple[int | str, str]] = [*peer_cache.firewall_rules(state, node), *cache_tier.firewall_rules(state, node)]
    on_host = bool(stage_of(state, node))
    peer_published = [] if on_host else peer_rules
    peer_host = _restricted_input_rules(peer_rules) if on_host else ""
    limit = ""
    if stage_of(state, node):
        per_source = node.get("extra_env", {}).get("EDGE_GATEWAY_MAX_CONNECTIONS_PER_ADDRESS", "256")
        if not per_source.isdigit() or not 1 <= int(per_source) <= 65535:
            raise ValidationError(f"{node['name']}: EDGE_GATEWAY_MAX_CONNECTIONS_PER_ADDRESS must be a number from 1 to 65535")
        limit = f'''    mask=32
    case "$ipt" in ip6tables) mask=64 ;; esac
    "$ipt" -w -A "$input" -p tcp -m multiport --dports 80,443 --syn -m connlimit --connlimit-above {per_source} --connlimit-mask "$mask" -j REJECT --reject-with tcp-reset
'''
        if serves_http3(state, node):
            # QUIC has no SYN: the same number bounds the UDP flows one source may hold, judged when a flow starts.
            limit += f'''    "$ipt" -w -A "$input" -p udp --dport 443 -m conntrack --ctstate NEW -m connlimit --connlimit-above {per_source} --connlimit-mask "$mask" -j DROP
'''
    admitted = _admitted_rules(network.private_firewall(state, node))
    # The tunnel's own filter must stay ahead of these chains, so it is applied again after them.
    tunnel = "\n# The private network tunnel.\nif [ -f /etc/cdnfoundry/network/rules.sh ]; then sh /etc/cdnfoundry/network/rules.sh; fi" if network.enabled(state) else ""
    restricted = _restricted_rules(application.firewall_rules(state, node) + database_cluster.firewall_rules(state, node)
                                   + monitoring_cluster.firewall_rules(state, node["name"])
                                   + clickhouse_cluster.firewall_rules(state, node["name"], monitoring_cluster.monitoring_host(state))
                                   + hub_telemetry.firewall_rules(state, node) + peer_published)
    return f"""#!/usr/bin/env sh
# Generated by the Fleet tool for node {node['name']}. Do not edit; rerun start.sh after changing the fleet.
set -eu
if [ "$(id -u)" != "0" ]; then
    echo "firewall.sh must run as root." >&2
    exit 1
fi
FLEET_V4="{' '.join(v4)}"
FLEET_V6="{' '.join(v6)}"
FORWARDED_PORTS="{' '.join(forwarded)}"
HOST_PORTS="{' '.join(host)}"

# Each chain has two slots, A and B. A run fills the idle slot, points the parent chain at it, and only then
# removes the jumps to every other slot and empties them, so the filter is never empty and never half built.
# A chain from an earlier release, named without a slot, is retired the same way.
swap_chain() {{
    ipt="$1"; parent="$2"; base="$3"; new="$4"
    "$ipt" -w -I "$parent" 1 -j "$new"
    for old in "$base" "$base-A" "$base-B"; do
        [ "$old" = "$new" ] && continue
        while "$ipt" -w -D "$parent" -j "$old" 2>/dev/null; do :; done
        "$ipt" -w -F "$old" 2>/dev/null && "$ipt" -w -X "$old" 2>/dev/null || true
    done
}}

new_slot() {{
    ipt="$1"; parent="$2"; base="$3"
    if "$ipt" -w -C "$parent" -j "$base-A" 2>/dev/null; then echo "$base-B"; else echo "$base-A"; fi
}}

apply_family() {{
    ipt="$1"; fleet="$2"
    command -v "$ipt" >/dev/null 2>&1 || return 0
    "$ipt" -w -L DOCKER-USER >/dev/null 2>&1 || "$ipt" -w -N DOCKER-USER 2>/dev/null || return 0
    forward="$(new_slot "$ipt" DOCKER-USER CDNF-INTERNAL-FORWARD)"
    input="$(new_slot "$ipt" INPUT CDNF-INTERNAL-INPUT)"
    for chain in "$forward" "$input"; do
        "$ipt" -w -N "$chain" 2>/dev/null || "$ipt" -w -F "$chain"
    done
    # Traffic between containers on this host arrives on a Docker bridge and is not judged here.
    "$ipt" -w -A "$forward" -i docker0 -j RETURN
    "$ipt" -w -A "$forward" -i 'br-+' -j RETURN
{admitted}    # Forwarded (Docker-published) ports: judge the connection's original destination port.
    for entry in $FORWARDED_PORTS; do
        port="${{entry%/*}}"; proto="${{entry#*/}}"
        for source in $fleet; do
            "$ipt" -w -A "$forward" -p "$proto" -m conntrack --ctorigdstport "$port" --ctdir ORIGINAL -s "$source" -j RETURN
        done
        "$ipt" -w -A "$forward" -p "$proto" -m conntrack --ctorigdstport "$port" --ctdir ORIGINAL -j DROP
    done
{restricted}    "$ipt" -w -A "$forward" -j RETURN
    # Host-network services: loopback, container bridges, and the fleet only.
    "$ipt" -w -A "$input" -i lo -j RETURN
    "$ipt" -w -A "$input" -i docker0 -j RETURN
    "$ipt" -w -A "$input" -i 'br-+' -j RETURN
    for entry in $HOST_PORTS; do
        port="${{entry%/*}}"; proto="${{entry#*/}}"
        for source in $fleet; do
            "$ipt" -w -A "$input" -p "$proto" --dport "$port" -s "$source" -j RETURN
        done
        "$ipt" -w -A "$input" -p "$proto" --dport "$port" -j DROP
    done
{peer_host}{limit}    "$ipt" -w -A "$input" -j RETURN
    swap_chain "$ipt" DOCKER-USER CDNF-INTERNAL-FORWARD "$forward"
    swap_chain "$ipt" INPUT CDNF-INTERNAL-INPUT "$input"
}}

apply_family iptables "$FLEET_V4"
apply_family ip6tables "$FLEET_V6"{tunnel}

# Docker's own chains are rebuilt on boot, so the rules are applied again before containers return.
if [ -d /run/systemd/system ] && [ "${{1:-}}" != "--no-boot-unit" ]; then
    here="$(cd "$(dirname "$0")" && pwd)"
    cat > /etc/systemd/system/cdnfoundry-firewall.service <<UNIT
[Unit]
Description=CDNFoundry internal listener firewall
After=docker.service network-online.target
Wants=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$here/firewall.sh --no-boot-unit

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable cdnfoundry-firewall.service >/dev/null 2>&1 || true
fi
echo "Internal listener firewall applied for {node['name']}."
"""
