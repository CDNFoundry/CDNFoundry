"""The bundles of a fleet with monitoring members. Every function is a no-op while the fleet has none."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from . import application, key_exchange, monitoring_cluster as cluster
from .common import RenderError, atomic_write

RULES_SOURCE = Path("docker/prometheus")
TARGET_FILES = ("control", "node", "dns", "dns-lightning", "edge", "vector", "probe", "log")
_PORTS = {"node": 9100, "edge": 9105, "dns": 8083, "vector": 9598, "log": 9599, "dns-lightning": 8500}


def _network(service: dict[str, Any], name: str) -> None:
    networks = service.setdefault("networks", [])
    if isinstance(networks, list) and name not in networks:
        networks.append(name)


def _publish(state: dict[str, Any], node: str, services: dict[str, Any]) -> None:
    """The private listeners other monitoring members use. The listeners of application nodes already serve their ports."""
    bind = cluster.bracketed(cluster.address(state, node))
    relayed = {port for _, (port, _) in application.LISTENERS.items()} if "application-listeners" in services else set()
    for (name, port, protocol) in cluster.published(state, node):
        # Vector and the log collector publish their metrics on their own bind address already.
        if name in {"vector", "log-collector"} or port in relayed or name not in services:
            continue
        ports = services[name].setdefault("ports", [])
        entry = f"{bind}:{port}:{port}/{protocol}"
        if entry not in ports:
            ports.append(entry)
        _network(services[name], "egress")


def _prometheus(state: dict[str, Any], node: str, service: dict[str, Any]) -> None:
    host = cluster.monitoring_host(state)
    central = node in cluster.centrals(state)
    days = 30 if central else cluster.setting(state, "regional_retention_days")
    command = ["--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.path=/prometheus", f"--storage.tsdb.retention.time={days}d"]
    if not central:
        command.append(f"--storage.tsdb.retention.size={cluster.setting(state, 'regional_retention_gb')}GB")
    service["command"] = command
    service["mem_limit"] = f"{cluster.setting(state, 'central_memory_mb' if central else 'regional_memory_mb')}m"
    keep = [volume for volume in service.get("volumes", []) if "-targets.yml" in volume or volume.startswith(("prometheus:", "${METRICS_TOKEN_FILE"))]
    service["volumes"] = [f"./{cluster.GENERATED}/prometheus.yml:/etc/prometheus/prometheus.yml:ro", f"./{cluster.GENERATED}/rules:/etc/prometheus/rules:ro", *keep]
    if node != host:
        service["networks"] = ["telemetry"]
    _network(service, "egress")


def _alertmanager(state: dict[str, Any], node: str, service: dict[str, Any]) -> None:
    if node != cluster.monitoring_host(state):
        service["networks"] = ["telemetry"]
    _network(service, "egress")
    service["entrypoint"] = ["/bin/sh", "/usr/local/bin/alertmanager-start"]
    service["environment"] = {"ALERT_RECEIVER_URL": cluster.receiver_url(state, node)}
    volumes = [f"./{cluster.GENERATED}/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro",
               f"./{cluster.GENERATED}/alertmanager-start.sh:/usr/local/bin/alertmanager-start:ro",
               "${METRICS_TOKEN_FILE:?METRICS_TOKEN_FILE is required}:/run/secrets/metrics-token:ro"]
    service["volumes"] = volumes


def _loki_gateway(base: dict[str, Any]) -> dict[str, Any]:
    service = copy.deepcopy(base["telemetry-gateway"])
    service.pop("depends_on", None)
    service["environment"] = {"XDG_CONFIG_HOME": "/config", "XDG_DATA_HOME": "/data", "LOG_AUTH_TOKEN": "${LOG_AUTH_TOKEN:?LOG_AUTH_TOKEN is required}"}
    service["ports"] = [f"${{HOST_BIND_IPV4}}:{cluster.LOKI_GATEWAY_PORT}:{cluster.LOKI_GATEWAY_PORT}/tcp"]
    service["volumes"] = [f"./{cluster.GENERATED}/Caddyfile.loki:/etc/caddy/Caddyfile:ro", "./pki/node.crt:/etc/caddy/node.crt:ro", "./pki/node.key:/etc/caddy/node.key:ro"]
    service["networks"] = ["ingress", "telemetry"]
    return service


def apply_compose(state: dict[str, Any], node: dict[str, Any], base: dict[str, Any], compose: dict[str, Any], *, fallback: bool = False) -> None:
    if not cluster.enabled(state):
        return
    name = node["name"]
    host = cluster.monitoring_host(state)
    services = compose["services"]
    source = base["services"]
    duties = cluster.duties(state, name)

    def add(service: str) -> dict[str, Any]:
        if service not in services:
            services[service] = copy.deepcopy(source[service])
            services[service]["profiles"] = [cluster.PROFILE]
        return services[service]

    if duties:
        if "prometheus" in duties or "central" in duties:
            add("prometheus")
            add("blackbox")
        if "alertmanager" in duties:
            add("alertmanager")
        if "loki" in duties:
            add("loki-data-init")
            add("loki")
            services["loki-gateway"] = {**_loki_gateway(source), "profiles": [cluster.PROFILE]}
        if "grafana" in duties:
            add("grafana-plugins-init")
            grafana = add("grafana")
            grafana["depends_on"] = {"grafana-plugins-init": {"condition": "service_completed_successfully"}}
            grafana["networks"] = ["telemetry", "egress"]
    if "prometheus" in services and (name == host or duties):
        _prometheus(state, name, services["prometheus"])
    if "alertmanager" in services and (name == host or "alertmanager" in duties):
        _alertmanager(state, name, services["alertmanager"])
        if fallback:
            services["alertmanager"]["volumes"].append("./secrets/alert-fallback-url:/run/secrets/alert-fallback-url:ro")
    if "grafana" in services and (name == host or "grafana" in duties):
        grafana = services["grafana"]
        grafana["volumes"] = [volume for volume in grafana.get("volumes", [])] + [
            f"./{cluster.GENERATED}/grafana-datasources.yml:/etc/grafana/provisioning/datasources/datasources.yml:ro",
            f"./{cluster.GENERATED}/grafana-contact-points.yml:/etc/grafana/provisioning/alerting/contact-points.yml:ro"]
    if "log-collector" in services and cluster.members(state, "loki"):
        collector = services["log-collector"]
        collector["command"] = ["--config", "/etc/vector/operational.yaml", "--config", "/etc/vector/loki-copies.yaml"]
        collector["healthcheck"]["test"] = ["CMD", "vector", "validate", "--no-environment", "/etc/vector/operational.yaml", "/etc/vector/loki-copies.yaml"]
        collector["volumes"] = [*collector["volumes"], f"./{cluster.GENERATED}/loki-copies.yaml:/etc/vector/loki-copies.yaml:ro", "./pki/fleet-ca.crt:/etc/vector/fleet-ca.crt:ro"]
    _publish(state, name, services)
    volumes = compose.setdefault("volumes", {})
    for service in services.values():
        for volume in service.get("volumes", []):
            source_name = str(volume.get("source", "")) if isinstance(volume, dict) else volume.split(":", 1)[0]
            if source_name and not source_name.startswith((".", "/", "$")):
                volumes.setdefault(source_name, copy.deepcopy(base.get("volumes", {}).get(source_name, {})))
    networks = compose.setdefault("networks", {})
    for service in services.values():
        for network in service.get("networks", []):
            networks.setdefault(network, copy.deepcopy(base.get("networks", {}).get(network, {})))


def environment(state: dict[str, Any], node: dict[str, Any], env: dict[str, str], host_environment: dict[str, str]) -> dict[str, str]:
    """A Grafana copy reads the same stores as the Grafana of the monitoring host, over the private network."""
    name = node["name"]
    host = cluster.monitoring_host(state)
    if "grafana" not in cluster.duties(state, name) or host is None:
        return env
    result = {**env, **{key: value for key, value in host_environment.items() if key.startswith("GRAFANA_")}}
    result["GRAFANA_BIND"] = "127.0.0.1:3000"
    result["GRAFANA_CLICKHOUSE_HOST"] = cluster.address(state, host) if result.get("GRAFANA_CLICKHOUSE_HOST") == "clickhouse" else result.get("GRAFANA_CLICKHOUSE_HOST", "")
    result["GRAFANA_LOKI_URL"] = f"http://{cluster.at(state, host, 3100)}"
    for key in ("GRAFANA_POSTGRES_HOST", "GRAFANA_USAGE_POSTGRES_HOST"):
        if result.get(key) in {"control-db", ""}:
            raise RenderError(f"A Grafana copy on {name} needs an externally reachable PostgreSQL: {key} is control-db. "
                              "Set GRAFANA_POSTGRES_HOST on the monitoring host or DB_HOST on the control node, or remove the copy")
    return result


def _instances(text: str, port: int | str, keep: set[str] | None) -> list[dict[str, Any]]:
    groups = yaml.safe_load(text) or []
    result = []
    for group in groups:
        labels = group.get("labels", {})
        name = labels.get("node") or labels.get("pop")
        if keep is not None and name not in keep:
            continue
        # Both members of a pair, and the monitoring host, label a target the same way, so one alert stays one alert.
        if "probe" not in labels:
            group = {**group, "labels": {**labels, "instance": f"{name}:{port}"}}
        result.append(group)
    return result


def write_targets(renderer: Any, state: dict[str, Any], node: dict[str, Any], generated: Path) -> None:
    """Each Prometheus scrapes its own share of the hosts."""
    name = node["name"]
    host = cluster.monitoring_host(state)
    nodes = state["nodes"]
    if name in cluster.centrals(state):
        keep = {n for n, v in nodes.items() if cluster.scraped_by_region(state, v) is None}
    else:
        region = node["region"]
        keep = {n for n, v in nodes.items() if cluster.scraped_by_region(state, v) == region}
    # A member reaches every other host by its address; only the services of its own host by name.
    builders = {
        "control": lambda: renderer._prometheus_control_targets(state, node),
        "node": lambda: renderer._prometheus_targets(state, node),
        "dns": lambda: renderer._prometheus_service_targets(state, "dns", node),
        "dns-lightning": lambda: renderer._prometheus_dns_lightning_targets(state, node),
        "edge": lambda: renderer._prometheus_service_targets(state, "edge", node),
        "vector": lambda: renderer._prometheus_service_targets(state, "vector", node),
        "probe": lambda: renderer._prometheus_probe_targets(state),
        "log": lambda: renderer._prometheus_service_targets(state, "logs", node),
    }
    if host is None:
        raise RenderError("Monitoring members need monitoring")
    for kind in TARGET_FILES:
        groups = _instances(builders[kind](), _PORTS.get(kind, "control"), keep)
        file = f"prometheus-{kind}-targets.yml"
        atomic_write(generated / file, yaml.safe_dump(groups, sort_keys=False) if groups else "[]\n", 0o644)


def write_files(renderer: Any, state: dict[str, Any], node: dict[str, Any], services: dict[str, Any], destination: Path) -> None:
    if not cluster.enabled(state):
        return
    name = node["name"]
    host = cluster.monitoring_host(state)
    duties = cluster.duties(state, name)
    if not (duties or name == host or ("log-collector" in services and cluster.members(state, "loki"))):
        return
    root = renderer.repo_root
    generated = destination / cluster.GENERATED
    generated.mkdir(parents=True, exist_ok=True, mode=0o755)
    # The containers read these as their own users.
    for directory in (destination / "generated", generated):
        directory.chmod(0o755)

    def load(path: str) -> dict[str, Any]:
        return yaml.safe_load((root / path).read_text(encoding="utf-8"))

    def write(file: str, text: str) -> None:
        atomic_write(generated / file, text, 0o644)

    if "prometheus" in services and (duties or name == host):
        base = load("docker/prometheus/prometheus.yml")
        central = name in cluster.centrals(state)
        write("prometheus.yml", cluster.dump(cluster.central_config(state, base, name) if central else cluster.regional_config(state, base, name)))
        rules = generated / "rules"
        rules.mkdir(mode=0o755, exist_ok=True)
        rules.chmod(0o755)
        prefix = "central/" if central else "regional/"
        for key, document in cluster.rule_documents(root / RULES_SOURCE).items():
            if key.startswith(prefix):
                write(f"rules/{key[len(prefix):]}", cluster.dump(document))
        write_targets(renderer, state, node, destination / "generated")
    if "alertmanager" in services and (name == host or "alertmanager" in duties):
        fallback = renderer.store.secret_path(cluster.FALLBACK_SECRET).exists()
        write("alertmanager.yml", cluster.dump(cluster.alertmanager_config(load("docker/alertmanager/alertmanager.yml"), fallback=fallback)))
        write("alertmanager-start.sh", cluster.alertmanager_start(state, name))
        if fallback:
            atomic_write(destination / "secrets" / "alert-fallback-url", renderer.store.read_secret(cluster.FALLBACK_SECRET), 0o640)
    if "grafana" in services and (name == host or "grafana" in duties):
        write("grafana-datasources.yml", cluster.dump(cluster.grafana_datasources(state, load("docker/grafana/provisioning/datasources/datasources.yml"), name)))
        write("grafana-contact-points.yml", cluster.dump(cluster.grafana_contact_points(state, load("docker/grafana/provisioning/alerting/contact-points.yml"), name)))
    if "loki-gateway" in services:
        write("Caddyfile.loki", cluster.loki_gateway_config(key_exchange.gateway_curves(state, name)))
    if "log-collector" in services:
        copies = cluster.loki_peers(state, load("docker/vector/operational.yaml"), name)
        if copies:
            write("loki-copies.yaml", cluster.dump(copies))
