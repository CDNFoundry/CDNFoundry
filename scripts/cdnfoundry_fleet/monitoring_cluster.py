"""Optional monitoring members: a Prometheus pair per region, a second central Prometheus, an Alertmanager cluster,
and copies of Loki and Grafana.

Without the `monitoring_cluster` section nothing here applies and the fleet renders as before: one monitoring host runs
everything. With it:

- The hosts of a region that has a regional pair are scraped by that pair only. The pair keeps 15 days of detail,
  evaluates the alerts about single hosts and PoPs, and records bounded `fed:` series.
- The central Prometheus (the monitoring host, and its pair member) scrapes the control region and every region
  without a pair. It reads the `fed:` series by federation, records them back under their usual names, and evaluates
  every other alert. Its per-host alerts exclude federated series, so no alert is evaluated twice.
- Every Prometheus sends alerts to every Alertmanager, which deduplicates through its cluster.
"""
from __future__ import annotations

import copy
import ipaddress
import re
from pathlib import Path
from typing import Any

import yaml

from . import ha, network
from .common import ValidationError
from .object_store import LifecyclePlan, PlanStep

FEATURE = "monitoring_cluster"
ROLE = "observability"
PROFILE = "monitoring-member"
REGIONAL_HOSTS = frozenset({"edge", "dns", "dns-edge", "hub"})
# service -> the most extra members besides the monitoring host (a region's pair has no member on the monitoring host)
SERVICES: dict[str, int] = {"prometheus": 2, "central": 1, "alertmanager": 2, "loki": 2, "grafana": 1}
MINIMUM_ALERTMANAGERS = 2
DEFAULTS = {"regional_retention_days": 15, "regional_retention_gb": 50, "regional_memory_mb": 4096, "central_memory_mb": 2048}
BOUNDS = {"regional_retention_days": (1, 90), "regional_retention_gb": (1, 2000), "regional_memory_mb": (512, 65536), "central_memory_mb": (512, 65536)}
FALLBACK_SECRET = "alert-fallback-url"
GOSSIP_PORT = 9094
LOKI_GATEWAY_PORT = 8444
GENERATED = "generated/monitoring"

CENTRAL_RULE_FILES = ("telemetry-alerts.yml", "control-ha-alerts.yml", "traffic-alerts.yml", "security-alerts.yml", "slo-rules.yml", "dashboard-rules.yml")
# Alerts about one host or one PoP: a region's pair evaluates them for its hosts, the central Prometheus for every other host.
HOST_ALERTS = frozenset({
    "HostClockUnsynchronized", "HostClockDrift", "LokiHostFilesystemPressure", "LokiHostFilesystemCritical",
    "DNSDistUnavailable", "DNSDistBackendUnavailable", "PacketFilterNotAttached",
    "TelemetryEventsDropped", "TelemetryDeliveryFailures", "TelemetryBufferNearLimit", "TelemetryBufferFull", "TelemetryLogLinesLost",
    "OperationalLogCollectorUnavailable", "OperationalLogsDropped", "OperationalLogDeliveryFailures", "OperationalLogBufferNearLimit",
    "EdgePop5xxRatioHigh", "RequestFloodOnEdge", "EdgeProbeFailing", "LokiCopyDeliveryFailing",
})
HOST_METRICS = (
    "up", "node_timex_sync_status", "node_timex_offset_seconds", "node_filesystem_avail_bytes", "node_filesystem_size_bytes",
    "node_textfile_mtime_seconds", "dnsdist_server_status", "cdnf_packet_filter_attached", "vector_component_discarded_events_total",
    "vector_component_errors_total", "vector_buffer_size_bytes", "vector_buffer_max_size_bytes", "cdnf_telemetry_udp_receive_drops",
    "cdnf_edge_requests_total", "probe_success",
)

# What a region's pair offers to the central Prometheus: metric name -> (labels kept beside the target's, selector).
# Every aggregation names its labels, so a label nobody listed (a domain, a client, a CPU, a device) never leaves the region.
TARGET_LABELS = ("job", "instance", "node", "role", "region", "location", "pop", "probe", "ip_version")
_NODE_DEVICES = '{device!~"lo|veth.*|br-.*|docker.*"}'
_EDGE = ("edge",)
_HISTOGRAM = ("edge", "le")
FEDERATED: dict[str, tuple[tuple[str, ...], str]] = {
    "up": ((), ""),
    "node_cpu_seconds_total": (("mode",), ""),
    "node_memory_MemAvailable_bytes": ((), ""),
    "node_memory_MemTotal_bytes": ((), ""),
    "node_timex_offset_seconds": ((), ""),
    "node_timex_sync_status": ((), ""),
    "node_boot_time_seconds": ((), ""),
    "node_vmstat_oom_kill": ((), ""),
    "node_filesystem_avail_bytes": (("mountpoint", "fstype"), '{mountpoint="/"}'),
    "node_filesystem_size_bytes": (("mountpoint", "fstype"), '{mountpoint="/"}'),
    "node_network_receive_bytes_total": ((), _NODE_DEVICES),
    "node_network_transmit_bytes_total": ((), _NODE_DEVICES),
    "node_textfile_mtime_seconds": (("file",), '{file=~".*cdnfoundry_packet_filter.prom"}'),
    "cdnf_packet_filter_attached": ((), ""),
    "cdnf_telemetry_udp_receive_drops": ((), ""),
    "cdnf_edge_requests_total": (("edge", "status_class", "cache_status"), ""),
    "cdnf_edge_tls_requests_total": (("edge", "version"), ""),
    "cdnf_edge_bytes_sent_total": (_EDGE, ""),
    "cdnf_edge_bytes_received_total": (_EDGE, ""),
    "cdnf_edge_request_duration_seconds_bucket": (_HISTOGRAM, ""),
    "cdnf_edge_request_duration_seconds_sum": (_EDGE, ""),
    "cdnf_edge_request_duration_seconds_count": (_EDGE, ""),
    "cdnf_edge_origin_duration_seconds_bucket": (_HISTOGRAM, ""),
    "cdnf_edge_origin_duration_seconds_sum": (_EDGE, ""),
    "cdnf_edge_origin_duration_seconds_count": (_EDGE, ""),
    "cdnf_edge_origin_failures_total": (_EDGE, ""),
    "cdnf_edge_security_events_total": (("edge", "class"), ""),
    "cdnf_edge_tls_failures_total": (("edge", "reason"), ""),
    "cdnf_edge_origin_tls_handshakes_total": (("edge", "version", "group", "result"), ""),
    "cdnf_dns_queries_total": (("rcode", "outcome"), ""),
    "vector_component_sent_events_total": (("component_id",), ""),
    "vector_component_discarded_events_total": (("component_id", "intentional"), ""),
    "vector_component_errors_total": (("component_id",), ""),
    "vector_buffer_size_bytes": (("component_id",), ""),
    "vector_buffer_max_size_bytes": (("component_id",), ""),
    "cdnfoundry_operational_log_events": (("service", "level"), ""),
    "dnsdist_server_status": (("server",), ""),
    "dnsdist_latency_avg100": ((), ""),
    "dnsdist_latency_avg1000": ((), ""),
    "dnsdist_cache_hits": ((), ""),
    "lightningstream_syncer_snapshots_generated_last_unix_seconds": (("lmdb",), ""),
    "lightningstream_receiver_snapshots_last_received_seconds": (("lmdb", "syncer_instance"), ""),
    "probe_success": ((), ""),
    "probe_duration_seconds": ((), ""),
}


# -- the inventory section ---------------------------------------------------------------------------------

def section(state: dict[str, Any]) -> dict[str, Any]:
    value = (state.get("features") or {}).get(FEATURE)
    return value if isinstance(value, dict) else {}


def members(state: dict[str, Any], service: str) -> list[str]:
    """The extra members of one service. Regional pairs are in `regions`."""
    if service == "prometheus":
        return [name for names in regions(state).values() for name in names]
    return list(section(state).get(service) or [])


def regions(state: dict[str, Any]) -> dict[str, list[str]]:
    return {region: list(names) for region, names in sorted((section(state).get("regions") or {}).items()) if names}


def enabled(state: dict[str, Any]) -> bool:
    return any(members(state, service) for service in SERVICES)


def setting(state: dict[str, Any], name: str) -> int:
    return int(section(state).get(name, DEFAULTS[name]))


def duties(state: dict[str, Any], name: str) -> list[str]:
    """What this node does for the monitoring cluster."""
    return [service for service in SERVICES if name in members(state, service)]


def monitoring_host(state: dict[str, Any]) -> str | None:
    feature = state["features"]["monitoring"]
    if feature["mode"] == "dedicated":
        return feature.get("host")
    if feature["mode"] == "colocated":
        return next((name for name, node in sorted(state["nodes"].items()) if node["role"] == "control"), None)
    return None


def address(state: dict[str, Any], name: str) -> str:
    """The one address the other members use: the private network's once it is on, else the entered private address."""
    return network.group_address(state, name, "monitoring") or str(state["nodes"][name].get("private_address") or "")


def bracketed(value: str) -> str:
    return f"[{value}]" if ":" in value else value


def at(state: dict[str, Any], name: str, port: int) -> str:
    return f"{bracketed(address(state, name))}:{port}"


def alertmanagers(state: dict[str, Any]) -> list[str]:
    host = monitoring_host(state)
    return ([host] if host else []) + members(state, "alertmanager")


def centrals(state: dict[str, Any]) -> list[str]:
    host = monitoring_host(state)
    return ([host] if host else []) + members(state, "central")


def scraped_by_region(state: dict[str, Any], node: dict[str, Any]) -> str | None:
    """The region whose pair scrapes this host, or None when the central Prometheus does."""
    region = node["region"]
    if node["role"] in REGIONAL_HOSTS and region in regions(state):
        return region
    return None


def normalize(value: Any) -> dict[str, Any]:
    """A clean section: only known keys, sorted member lists, settings inside their bounds."""
    value = dict(value or {})
    unknown = sorted(set(value) - {"regions", *DEFAULTS, *(s for s in SERVICES if s != "prometheus")})
    if unknown:
        raise ValidationError(f"Unknown monitoring cluster setting: {', '.join(unknown)}")
    clean: dict[str, Any] = {}
    for service in SERVICES:
        if service != "prometheus" and value.get(service):
            clean[service] = sorted(set(map(str, value[service])))
    found = {str(region): sorted(set(map(str, names))) for region, names in (value.get("regions") or {}).items() if names}
    if found:
        clean["regions"] = found
    for name, default in DEFAULTS.items():
        number = value.get(name, default)
        low, high = BOUNDS[name]
        if isinstance(number, bool) or not str(number).isdigit() or not low <= int(number) <= high:
            raise ValidationError(f"{name} must be a whole number from {low} to {high}")
        if int(number) != default:
            clean[name] = int(number)
    return clean


def validate(state: dict[str, Any]) -> None:
    raw = (state.get("features") or {}).get(FEATURE)
    if raw is None:
        return
    normalize(raw)
    if not enabled(state):
        return
    host = monitoring_host(state)
    if host is None:
        raise ValidationError("Monitoring members need monitoring: run configure-monitoring first")
    if (state.get("ha") or {}).get("peers") and state["features"]["monitoring"]["mode"] == "colocated":
        raise ValidationError("Monitoring members and a two-node control plane need dedicated monitoring: colocated monitoring moves with a failover, "
                              "and every member would have to follow it. Run configure-monitoring --mode dedicated first")
    for service in ("central", "alertmanager", "loki", "grafana"):
        if len(members(state, service)) > SERVICES[service]:
            raise ValidationError(f"At most {SERVICES[service]} extra {service} member(s)")
    if members(state, "loki") and state["features"]["logs"]["mode"] != "centralized":
        raise ValidationError("A Loki copy needs central logs: run configure-logs first")
    for region, names in regions(state).items():
        if len(names) > SERVICES["prometheus"]:
            raise ValidationError(f"The region {region} has {len(names)} Prometheus members; a region has a pair at most")
        for name in names:
            node = state["nodes"].get(name)
            if node is None or node["role"] not in {ROLE, "hub"}:
                raise ValidationError(f"A regional Prometheus runs on a hub or an {ROLE} node, not on {name}")
            if node["region"] != region:
                raise ValidationError(f"{name} is in the region {node['region']}, not {region}")
    used = {host}
    for service in ("central", "alertmanager", "loki", "grafana"):
        for name in members(state, service):
            node = state["nodes"].get(name)
            if node is None or node["role"] != ROLE:
                raise ValidationError(f"A {service} member runs on an {ROLE} node, not on {name}")
            if name == host:
                raise ValidationError(f"{name} is the monitoring host; it already runs {service}")
    for names in regions(state).values():
        used.update(names)
    for service in ("central", "alertmanager", "loki", "grafana"):
        used.update(members(state, service))
    addresses: dict[str, str] = {}
    for name in sorted(used):
        node = state["nodes"][name]
        if not node.get("enabled", True):
            raise ValidationError(f"The monitoring member {name} is disabled")
        value = address(state, name)
        if network.enabled(state):
            continue  # the network gives every member its address before anything is rendered
        if not value:
            raise ValidationError(f"{name} has no private address. Set it with update-node --node {name} --private-address <address>")
        if value in addresses:
            raise ValidationError(f"{name} and {addresses[value]} have the same private address")
        addresses[value] = name


# -- moving the monitoring host ----------------------------------------------------------------------------

# The services of the monitoring host's own stack. Node exporter, the log collector and the control gateway are not part of it.
STACK = ("prometheus", "blackbox", "alertmanager", "grafana", "grafana-bootstrap", "grafana-plugins-init", "grafana-control-db-provision",
         "loki", "loki-data-init", "vector", "telemetry-gateway", "clickhouse", "clickhouse-migrate")


def logs_move(state: dict[str, Any], target: str) -> bool:
    """Central logs run beside the monitoring stack, so the log host follows it. A logs endpoint of your own stays as it is."""
    logs = state["features"]["logs"]
    wanted = logs["mode"] == "centralized" or logs.get("host") == monitoring_host(state)
    return wanted and not logs.get("endpoint") and logs.get("host") != target


def moved(state: dict[str, Any], target: str, *, failed: bool = False) -> dict[str, Any]:
    """The inventory with the monitoring stack on `target`. Only the features a move changes differ."""
    candidate = copy.deepcopy(state)
    old = monitoring_host(state)
    colocated = state["nodes"][target]["role"] == "control"
    monitoring = {"mode": "colocated" if colocated else "dedicated", "host": None if colocated else target}
    retired = {*state["features"]["monitoring"].get("retired", []), old} - {None, target}
    if retired := sorted(name for name in retired if state["nodes"].get(name, {}).get("role") == "monitoring"):
        monitoring["retired"] = retired
    candidate["features"]["monitoring"] = monitoring
    if logs_move(state, target):
        candidate["features"]["logs"] = {**state["features"]["logs"], "host": target}
    if failed and old and old != target:
        candidate["nodes"][old]["enabled"] = False
    return candidate


def plan_move(state: dict[str, Any], target: str | None, *, installed: set[str] | frozenset[str], reachable: set[str] | frozenset[str],
              failed: bool = False) -> LifecyclePlan:
    plan = LifecyclePlan("move monitoring to", str(target))
    old = monitoring_host(state)

    def refuse(reason: str) -> LifecyclePlan:
        plan.refusal = reason
        return plan

    node = state["nodes"].get(target or "")
    if node is None:
        return refuse(f"{target} is not in the plan. Add it with add-node and save its login with node-ssh first")
    if old is None:
        return refuse("Monitoring is off, so there is nothing to move: turn it on with configure-monitoring")
    if node["role"] not in {"monitoring", "control"}:
        return refuse(f"The monitoring stack runs on a monitoring node or on the control node, not on the {node['role']} node {target}")
    if not node.get("enabled", True):
        return refuse(f"{target} is disabled")
    if target == old and not logs_move(state, target):
        return refuse(f"{target} is already the monitoring host, and central logs are on it")
    if duties_of := duties(state, str(target)):
        return refuse(f"{target} is a monitoring member ({', '.join(duties_of)}). Remove it first with `monitoring remove --service {duties_of[0]} --member {target}`")
    # ClickHouse cluster servers keep their data wherever they are; a monitoring host that is one holds rows of its own.
    cluster_members = {*((state["features"].get("clickhouse_cluster") or {}).get("replicas") or {}),
                       *((state["features"].get("clickhouse_cluster") or {}).get("keepers") or {})}
    if target != old and old in cluster_members:
        return refuse(f"{old} is also a member of the ClickHouse cluster. Take it out first with `clickhouse replace`, which copies its data")
    owner = ha.telemetry_owner(state)
    if node["role"] == "control" and owner not in (None, target):
        return refuse(f"With a standby control node, colocated monitoring runs on {owner}, not on {target}")
    if failed and target != old and state["nodes"][old]["role"] != "monitoring":
        return refuse("--failed is for a dead monitoring host. A dead control node is handled by the `control` commands")
    if target not in reachable:
        return refuse(f"No SSH login is saved for {target}; run node-ssh first")
    if target != old and not failed and old not in reachable:
        return refuse(f"No SSH login is saved for {old}, so its services could not be stopped; run node-ssh first")
    try:
        candidate = moved(state, str(target), failed=failed)
        validate(candidate)
    except ValidationError as exc:
        return refuse(str(exc))

    if target == old:
        plan.steps = [PlanStep(f"point central logs at {target}, where Loki already runs, and apply the configuration", "no data moves")]
        return plan
    operator = state["global"]["operator_domain"]
    clustered = bool((state["features"].get("clickhouse_cluster") or {}).get("replicas"))
    stores = "Prometheus metrics, Alertmanager silences, Grafana's own database (users, and dashboards made in Grafana)"
    if state["features"]["logs"]["mode"] == "centralized":
        stores += ", Loki logs"
    if not clustered:
        stores += ", and ClickHouse (request, security and DNS events and their rollups, so panel analytics start empty)"
    plan.steps = [
        PlanStep(f"{'start' if target in installed else 'install and start'} the monitoring stack on {target}", f"{old} keeps serving"),
        PlanStep(f"check that Prometheus, Alertmanager, Grafana, Loki{'' if clustered else ' and ClickHouse'} answer on {target}"),
        PlanStep(f"wait until grafana.{operator} and telemetry.{operator} point at {target} in DNS and {target} serves a certificate for them",
                 "you change the DNS records; run the same command again after that"),
        PlanStep("apply the configuration to the other hosts", "collectors, firewall rules and scrape targets move to the new host"),
        PlanStep(f"check {target} again" + ("" if failed else f", then stop the monitoring services on {old}"),
                 f"{old} is marked failed and is not contacted" if failed else "containers are removed, named volumes are kept"),
        PlanStep(f"history is NOT copied: {stores}", f"it stays in the volumes on {old} until you delete them; moving back uses it again"),
    ]
    if clustered:
        plan.steps.append(PlanStep("ClickHouse runs as a cluster on its own servers: it is not moved and its history stays readable"))
    return plan


# -- plans -------------------------------------------------------------------------------------------------

def configuration(state: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(section(state))


def changed(state: dict[str, Any], service: str, *, add: str | None = None, remove: str | None = None, region: str | None = None) -> dict[str, Any]:
    """The section with one member added, removed, or both (a replacement)."""
    result = configuration(state)
    if service == "prometheus":
        found = result.setdefault("regions", {})
        region = region or (state["nodes"].get(add or remove or "", {}).get("region"))
        names = [name for name in found.get(region, []) if name != remove]
        found[region] = sorted({*names, add} - {None})
        if not found[region]:
            del found[region]
    else:
        names = [name for name in result.get(service, []) if name != remove]
        result[service] = sorted({*names, add} - {None})
    return result


def region_of(state: dict[str, Any], name: str) -> str | None:
    return next((region for region, names in regions(state).items() if name in names), None)


def _is_member(state: dict[str, Any], service: str, name: str) -> bool:
    return name in members(state, service)


def _candidate_refusal(state: dict[str, Any], value: dict[str, Any]) -> str | None:
    candidate = {**state, "features": {**state["features"], FEATURE: value}}
    try:
        validate(candidate)
    except ValidationError as exc:
        return str(exc)
    return None


def plan(state: dict[str, Any], action: str, service: str, name: str | None, *, other: str | None = None, region: str | None = None,
         installed: set[str] | frozenset[str] | None = None) -> LifecyclePlan:
    """What a change will do, or why it must not run. It reads only the inventory and changes nothing."""
    result = LifecyclePlan(f"monitoring {action}", name or region or service)

    def refuse(reason: str) -> LifecyclePlan:
        result.refusal = reason
        return result

    if service not in SERVICES:
        return refuse(f"Unknown service {service}; use one of {', '.join(SERVICES)}")
    if action == "disable":
        if service == "prometheus":
            if region not in regions(state):
                return refuse(f"The region {region} has no Prometheus pair" if region else "Disabling a regional pair needs --region")
            names = regions(state)[region]
        else:
            names = members(state, service)
            if not names:
                return refuse(f"There is no extra {service} member")
        result.node = region or service
        result.steps = [PlanStep("apply the configuration without them",
                                 f"the central Prometheus scrapes {region} again" if service == "prometheus" else f"the monitoring host alone runs {service}"),
                        PlanStep(f"stop {service} on {', '.join(names)}", "named volumes stay")]
        return result
    if not name:
        return refuse(f"monitoring {action} needs --member")
    node = state["nodes"].get(name)
    if node is None:
        return refuse(f"{name} is not in the plan. Add it first with add-node, then `node add`")
    arriving = other if action == "replace" else name if action == "add" else None
    if action in {"remove", "replace"} and not _is_member(state, service, name):
        return refuse(f"{name} is not a {service} member")
    if action == "replace" and not other:
        return refuse("replace needs --with, the node that takes its place")
    if arriving:
        if arriving not in state["nodes"]:
            return refuse(f"{arriving} is not in the plan. Add it first with add-node, then `node add`")
        if _is_member(state, service, arriving):
            return refuse(f"{arriving} is already a {service} member")
        if installed is not None and arriving not in installed:
            return refuse(f"{arriving} is not installed yet. Run `node add --node {arriving}` first")
    where = region_of(state, name) if service == "prometheus" and action != "add" else region or node.get("region")
    if action == "add":
        value = changed(state, service, add=name, region=where)
    elif action == "remove":
        if service == "prometheus" and len(regions(state).get(where or "", [])) <= 1:
            return refuse(f"{name} is the last Prometheus of the region {where}. Add another member first, or run `monitoring disable --service prometheus --region {where}`, "
                          "which gives the region back to the central Prometheus")
        if service == "alertmanager" and len(alertmanagers(state)) - 1 < MINIMUM_ALERTMANAGERS:
            return refuse(f"Removing {name} leaves one Alertmanager; a cluster keeps at least {MINIMUM_ALERTMANAGERS}. Add a member first, "
                          "or run `monitoring disable --service alertmanager` to go back to one")
        value = changed(state, service, remove=name, region=where)
    else:
        if service == "prometheus" and state["nodes"][other]["region"] != where:
            return refuse(f"{other} is not in the region {where}")
        value = changed(state, service, add=other, remove=name, region=where)
    if action == "add" and service == "prometheus" and region and node["region"] != region:
        return refuse(f"{name} is in the region {node['region']}, not {region}")
    if reason := _candidate_refusal(state, value):
        return refuse(reason)
    if action == "add":
        result.steps = [PlanStep(f"start {service} on {name}", "nothing depends on it yet"), PlanStep(f"wait until {name} answers"),
                        PlanStep("apply the configuration to the other hosts", "targets, alert destinations, federation and firewall rules")]
    elif action == "remove":
        result.steps = [PlanStep("check that the members that stay answer", "Fleet refuses the removal otherwise"),
                        PlanStep("apply the configuration without it", "the others stop using it"), PlanStep(f"stop {service} on {name}", "named volumes stay")]
    else:
        result.steps = [PlanStep(f"start {service} on {other}", f"{name} serves meanwhile"), PlanStep(f"wait until {other} answers"),
                        PlanStep("apply the configuration to the other hosts", f"they move from {name} to {other}"), PlanStep(f"stop {service} on {name}", "named volumes stay")]
    return result


# -- Prometheus ------------------------------------------------------------------------------------------

def _selector(metric: str) -> str:
    return metric + FEDERATED[metric][1]


def federation_groups() -> list[dict[str, Any]]:
    """The recording rules of a regional pair."""
    rules: list[dict[str, Any]] = []
    for metric, (labels, _) in FEDERATED.items():
        by = ", ".join(dict.fromkeys((*TARGET_LABELS, *labels)))
        rules.append({"record": f"fed:{metric}", "expr": f"sum by ({by}) ({_selector(metric)})"})
    # What fires in the region, so the central dashboards show it too.
    rules.append({"record": "fed:ALERTS", "expr": 'ALERTS{alertstate="firing"}'})
    return [{"name": "cdnfoundry-federation", "interval": "15s", "rules": rules}]


def dedup_groups() -> list[dict[str, Any]]:
    """Central: one series of the usual name from the two members of a region's pair. The larger value of two counters of one source never goes back."""
    rules = [{"record": metric, "expr": f"max without (replica) (fed:{metric})"} for metric in (*FEDERATED, "ALERTS")]
    return [{"name": "cdnfoundry-regions", "interval": "15s", "rules": rules}]


def _restrict(expr: str) -> str:
    """The same expression over the hosts this Prometheus scrapes itself: series read from a region carry `federated`."""
    for metric in sorted(HOST_METRICS, key=len, reverse=True):
        expr = re.sub(rf'(?<![A-Za-z0-9_:"]){metric}(?![A-Za-z0-9_:"=])(\{{)?', lambda m, name=metric: f'{name}{{federated="",' if m.group(1) else f'{name}{{federated=""}}', expr)
    return expr


def central_rules(document: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(document)
    for group in result["groups"]:
        for rule in group["rules"]:
            if rule.get("alert") in HOST_ALERTS:
                rule["expr"] = _restrict(rule["expr"])
    return result


def regional_alerts(documents: list[dict[str, Any]]) -> dict[str, Any]:
    rules = [copy.deepcopy(rule) for document in documents for group in document["groups"] for rule in group["rules"] if rule.get("alert") in HOST_ALERTS]
    missing = HOST_ALERTS - {rule["alert"] for rule in rules}
    if missing:
        raise ValidationError(f"Unknown regional alerts: {', '.join(sorted(missing))}")
    return {"groups": [{"name": "cdnfoundry-regional", "rules": rules}]}


def rule_documents(source: Path) -> dict[str, dict[str, Any]]:
    """Every rule file of a layout, from the repository's rule files: `central/...` and `regional/...`."""
    loaded = {name: yaml.safe_load((source / name).read_text(encoding="utf-8")) for name in (*CENTRAL_RULE_FILES, "cluster-alerts.yml")}
    documents = {f"central/{name}": central_rules(document) for name, document in loaded.items()}
    documents["central/federation-rules.yml"] = {"groups": dedup_groups()}
    alerts = regional_alerts(list(loaded.values()))
    documents["regional/rules.yml"] = {"groups": [*alerts["groups"], *federation_groups()]}
    return documents


def dump(document: Any) -> str:
    return "# Rendered by cdnfoundry-fleet. Do not edit.\n" + yaml.safe_dump(document, sort_keys=False, width=1000)


def _static(targets: list[str], instance: str | None = None) -> dict[str, Any]:
    return {"targets": targets, **({"labels": {"instance": instance}} if instance else {})}


def alerting(targets: list[str]) -> dict[str, Any]:
    return {"alertmanagers": [{"static_configs": [{"targets": targets}]}]}


def central_config(state: dict[str, Any], base: dict[str, Any], node: str) -> dict[str, Any]:
    """prometheus.yml of the monitoring host or its pair member, from the single-host file.

    Both members must produce the same labels, or one alert would be notified twice: a member reaches the services of
    the monitoring host on its private address and keeps the instance label the monitoring host itself would give them.
    """
    host = monitoring_host(state)
    config = copy.deepcopy(base)
    local = node == host
    config["rule_files"] = [f"/etc/prometheus/rules/{name}" for name in (*CENTRAL_RULE_FILES, "cluster-alerts.yml", "federation-rules.yml")]
    config["alerting"] = alerting([("alertmanager:9093" if local and name == host else at(state, name, 9093)) for name in alertmanagers(state)])
    # Samples of the two members of a region arrive with their own timestamps, a little out of order.
    config.setdefault("storage", {}).setdefault("tsdb", {})["out_of_order_time_window"] = "49h"
    jobs = []
    for job in config["scrape_configs"]:
        name = job["job_name"]
        if name == "prometheus":
            job["static_configs"] = [_static(["prometheus:9090" if member == node else at(state, member, 9090)], f"{member}:9090") for member in centrals(state)]
        elif name == "alertmanager":
            job["static_configs"] = [_static(["alertmanager:9093" if member == node else at(state, member, 9093)], f"{member}:9093") for member in alertmanagers(state)]
        elif name == "blackbox":
            job["static_configs"] = [_static(["blackbox:9115"], "blackbox:9115")]
        elif "static_configs" in job and host is not None:
            # Services that only the monitoring host runs.
            for entry in job["static_configs"]:
                usual = entry["targets"][0]
                if not local:
                    entry["targets"] = [at(state, host, int(usual.rsplit(":", 1)[1]))]
                entry["labels"] = {"instance": usual}
        jobs.append(job)
    for region, pair in regions(state).items():
        jobs.append({
            "job_name": f"federate-{region}", "honor_labels": True, "metrics_path": "/federate",
            "params": {"match[]": ['{__name__=~"fed:.*"}']}, "scrape_interval": "15s", "scrape_timeout": "10s", "sample_limit": 500000,
            "static_configs": [{"targets": [at(state, member, 9090)], "labels": {"federated": region, "replica": member}} for member in pair],
            "relabel_configs": [{"target_label": "job", "replacement": "federate"}],
        })
    if members(state, "loki"):
        jobs.append({"job_name": "loki-member", "static_configs": [_static([at(state, member, 3100)], f"{member}:3100") for member in members(state, "loki")]})
    config["scrape_configs"] = jobs
    return config


def regional_config(state: dict[str, Any], base: dict[str, Any], node: str) -> dict[str, Any]:
    region = state["nodes"][node]["region"]
    wanted = {"node", "operational-log-collector-remote", "dnsdist", "dns-lightning", "edge-gateway", "vector-pop",
              "blackbox-http", "blackbox-tcp", "blackbox-dns-udp", "blackbox-dns-tcp", "blackbox"}
    pair = regions(state)[region]
    jobs = [{"job_name": "prometheus", "static_configs": [_static(["prometheus:9090" if member == node else at(state, member, 9090)], f"{member}:9090") for member in pair]}]
    jobs += [copy.deepcopy(job) for job in base["scrape_configs"] if job["job_name"] in wanted]
    return {
        "global": {"scrape_interval": "15s", "evaluation_interval": "1m"},
        "rule_files": ["/etc/prometheus/rules/rules.yml"],
        "alerting": alerting([("alertmanager:9093" if name == node else at(state, name, 9093)) for name in alertmanagers(state)]),
        "scrape_configs": jobs,
    }


# -- Alertmanager ----------------------------------------------------------------------------------------

def alertmanager_config(base: dict[str, Any], *, fallback: bool) -> dict[str, Any]:
    """The same routing; with a fallback address every alert but the heartbeat also goes there, so it arrives without the control plane."""
    config = copy.deepcopy(base)
    if fallback:
        config["route"]["routes"] = [{"receiver": "independent", "continue": True, "matchers": ["alertname != Watchdog"]}, *config["route"]["routes"]]
        config["receivers"].append({"name": "independent", "webhook_configs": [{"url_file": "/run/secrets/alert-fallback-url", "send_resolved": True, "max_alerts": 200}]})
    return config


def cluster_arguments(state: dict[str, Any], node: str) -> list[str]:
    peers = [name for name in alertmanagers(state) if name != node]
    if not peers:
        return ["--cluster.listen-address="]
    return [f"--cluster.listen-address=0.0.0.0:{GOSSIP_PORT}", f"--cluster.advertise-address={at(state, node, GOSSIP_PORT)}",
            *(f"--cluster.peer={at(state, name, GOSSIP_PORT)}" for name in peers)]


def alertmanager_start(state: dict[str, Any], node: str) -> str:
    arguments = " \\\n    ".join(f"'{argument}'" for argument in cluster_arguments(state, node))
    return f"""#!/bin/sh
# Rendered by cdnfoundry-fleet. Do not edit.
set -eu
url="${{ALERT_RECEIVER_URL:?ALERT_RECEIVER_URL is required}}"
umask 077
printf '%s' "$url" > /tmp/alert-receiver-url
exec /bin/alertmanager --config.file=/etc/alertmanager/alertmanager.yml --storage.path=/alertmanager \\
    {arguments}
"""


def receiver_url(state: dict[str, Any], node: str) -> str:
    if state["nodes"][node]["role"] == "control":
        return "http://web:8080/internal/alertmanager"
    return f"https://control.{state['global']['operator_domain']}/internal/alertmanager"


# -- Loki, Grafana ---------------------------------------------------------------------------------------

def loki_peers(state: dict[str, Any], base: dict[str, Any], node: str) -> dict[str, Any] | None:
    """A second sink for every Loki copy: each collector writes every line to each of them."""
    sinks: dict[str, Any] = {}
    for member in members(state, "loki"):
        sink = copy.deepcopy(base["sinks"]["loki"])
        if member == node:
            sink["endpoint"] = "http://loki:3100"
        else:
            sink["endpoint"] = f"https://{state['nodes'][member]['hostname']}:{LOKI_GATEWAY_PORT}"
            sink["tls"] = {"ca_file": "/etc/vector/fleet-ca.crt"}
        sinks[f"loki_{member.replace('-', '_')}"] = sink
    return {"sinks": sinks} if sinks else None


def loki_gateway_config(key_exchange: str = "") -> str:
    return f"""# Rendered by cdnfoundry-fleet. Do not edit.
{{
    admin off
    auto_https off
}}

:{LOKI_GATEWAY_PORT} {{
    tls /etc/caddy/node.crt /etc/caddy/node.key
{key_exchange}    @push {{
        path /loki/api/v1/push
        header Authorization "Bearer {{$LOG_AUTH_TOKEN}}"
    }}
    handle @push {{
        reverse_proxy loki:3100
    }}
    respond 403
}}

http://127.0.0.1:2019 {{
    respond /healthz 200
}}
"""


def grafana_datasources(state: dict[str, Any], base: dict[str, Any], node: str) -> dict[str, Any]:
    document = copy.deepcopy(base)
    host = monitoring_host(state)
    assert host is not None
    for source in document["datasources"]:
        if node != host and source["uid"] == "prometheus":
            source["url"] = f"http://{at(state, host, 9090)}"
        if node != host and source["uid"] == "alertmanager":
            source["url"] = f"http://{at(state, host, 9093)}"
    for member in members(state, "loki"):
        url = "http://loki:3100" if member == node else f"http://{at(state, member, 3100)}"
        copy_of = copy.deepcopy(next(source for source in document["datasources"] if source["uid"] == "loki"))
        copy_of.update({"name": f"Loki on {member}", "uid": f"loki-{member}", "url": url})
        document["datasources"].append(copy_of)
        document["deleteDatasources"].append({"name": copy_of["name"], "orgId": 1})
    return document


def grafana_contact_points(state: dict[str, Any], base: dict[str, Any], node: str) -> dict[str, Any]:
    """Grafana posts its alerts to every Alertmanager, as Prometheus does."""
    document = copy.deepcopy(base)
    urls = ",".join(f"http://{'alertmanager:9093' if name == node else at(state, name, 9093)}" for name in alertmanagers(state))
    for point in document["contactPoints"]:
        for receiver in point["receivers"]:
            receiver["settings"]["url"] = urls
    return document


# -- firewall --------------------------------------------------------------------------------------------

def published(state: dict[str, Any], node: str) -> dict[tuple[str, int, str], list[str]]:
    """(service, port, protocol) this node publishes on its private address -> the nodes admitted to it."""
    if not enabled(state):
        return {}
    host = monitoring_host(state)
    ams = alertmanagers(state)
    pair_nodes = {name for names in regions(state).values() for name in names}
    senders = sorted({*centrals(state), *pair_nodes, *members(state, "grafana")})
    ports: dict[tuple[str, int, str], set[str]] = {}

    def admit(service: str, port: int, sources: list[str], protocol: str = "tcp") -> None:
        others = {source for source in sources if source != node}
        if others:
            ports.setdefault((service, port, protocol), set()).update(others)

    region_of = state["nodes"][node]["region"]
    if node in regions(state).get(region_of, []):
        admit("prometheus", 9090, [*centrals(state), *regions(state)[region_of]])
    if node in centrals(state):
        admit("prometheus", 9090, [*centrals(state), *members(state, "grafana")])
    if node in ams and len(ams) > 1:
        admit("alertmanager", 9093, [*senders, *ams])
        admit("alertmanager", GOSSIP_PORT, ams)
        admit("alertmanager", GOSSIP_PORT, ams, "udp")
    elif node == host:
        admit("alertmanager", 9093, senders)
    if node == host:
        others = members(state, "central")
        readers = members(state, "grafana")
        admit("loki", 3100, [*others, *readers])
        admit("clickhouse", 9363, others)
        admit("clickhouse", 9000, readers)
        admit("grafana", 3000, others)
        admit("vector", 9598, others)
        admit("log-collector", 9599, others)
    if node in members(state, "loki"):
        admit("loki", 3100, [*centrals(state), *members(state, "grafana")])
    return {key: sorted(value) for key, value in sorted(ports.items())}


def firewall_rules(state: dict[str, Any], node: str) -> list[tuple[int, str, str]]:
    rules = [(port, address(state, source), protocol)
             for (service, port, protocol), sources in published(state, node).items()
             # Vector and the log collector already publish their metrics to the whole fleet.
             if service not in {"vector", "log-collector"}
             for source in sources]
    return [(port, str(ipaddress.ip_address(source)), protocol) for port, source, protocol in rules]
