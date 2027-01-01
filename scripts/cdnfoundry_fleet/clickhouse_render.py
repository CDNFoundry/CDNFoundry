"""The bundles of a fleet with a ClickHouse cluster or hub telemetry. Every function is a no-op while the fleet has neither."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from . import clickhouse_cluster as cluster
from . import hub_telemetry as hubs
from .common import ValidationError, atomic_write

GENERATED = "generated/clickhouse"
TELEMETRY = "generated/telemetry"
CERTIFICATES = "pki/telemetry"
ROUTER = "clickhouse-router"
ROUTER_PROFILE = "clickhouse-router"
KEEPER = "clickhouse-keeper"
RELAY = "telemetry-relay"
HUB_COLLECTOR = "telemetry-hub"
SERVER_ENVIRONMENT = {
    "CLICKHOUSE_CLUSTER_SECRET": "${CLICKHOUSE_CLUSTER_SECRET:?CLICKHOUSE_CLUSTER_SECRET is required}",
    "CLICKHOUSE_INTERSERVER_PASSWORD": "${CLICKHOUSE_INTERSERVER_PASSWORD:?CLICKHOUSE_INTERSERVER_PASSWORD is required}",
}
COLD_ENVIRONMENT = {
    "CLICKHOUSE_COLD_ACCESS_KEY": "${CLICKHOUSE_COLD_ACCESS_KEY:?CLICKHOUSE_COLD_ACCESS_KEY is required}",
    "CLICKHOUSE_COLD_SECRET_KEY": "${CLICKHOUSE_COLD_SECRET_KEY:?CLICKHOUSE_COLD_SECRET_KEY is required}",
}
_USERS = "./docker/clickhouse/users.d/"


def _network(service: dict[str, Any], name: str) -> None:
    networks = service.setdefault("networks", [])
    if isinstance(networks, list) and name not in networks:
        networks.append(name)


def _hosts(state: dict[str, Any], node: str, monitoring_host: str | None, *, own: bool = False) -> list[str]:
    """The members' names as `node` reaches them. A member's own name is a network alias, so it resolves to its container;
    `own` lists it too, for a container that does not share that network with it."""
    entries = []
    for name in cluster.member_names(state):
        if name == node and not own:
            continue
        address = next(iter(cluster.listen_addresses(state, name, monitoring_host)), "") if name == node else cluster.address(state, name, node)
        if not address:
            raise ValidationError(f"{node}: no path to {name} yet; run `network apply`")
        if name in cluster.servers(state):
            entries.append(f"{cluster.server_name(name)}:{address}")
        if name in cluster.keeper_nodes(state):
            entries.append(f"{cluster.keeper_name(name)}:{address}")
    return entries


def _alias(service: dict[str, Any], alias: str) -> None:
    networks = service.get("networks") or []
    if isinstance(networks, list):
        networks = {name: {} for name in networks}
    networks.setdefault("telemetry", {})
    networks["telemetry"] = {**(networks["telemetry"] or {}), "aliases": [alias]}
    service["networks"] = networks


def _publish(state: dict[str, Any], node: str, service: dict[str, Any], ports: tuple[int, ...], monitoring_host: str | None) -> None:
    for value in cluster.listen_addresses(state, node, monitoring_host):
        service.setdefault("ports", []).extend(f"{cluster.bracketed(value)}:{port}:{port}/tcp" for port in ports)


def _server(state: dict[str, Any], node: str, service: dict[str, Any], monitoring_host: str | None) -> None:
    volumes = []
    for volume in service.get("volumes", []):
        if volume.startswith(_USERS):
            volume = f"./{GENERATED}/users.d/{volume[len(_USERS):]}"
        volumes.append(volume)
    volumes += [f"./{GENERATED}/users.d/zz-cluster.xml:/etc/clickhouse-server/users.d/zz-cluster.xml:ro",
                f"./{GENERATED}/cluster.xml:/etc/clickhouse-server/config.d/cluster.xml:ro",
                "./docker/clickhouse/cluster.sh:/cluster.sh:ro"]
    service["volumes"] = volumes
    environment = service["environment"]
    environment.update(SERVER_ENVIRONMENT)
    environment["CLICKHOUSE_ZK_ROOT"] = cluster.zk_root(state)
    if cluster.cold(state):
        environment.update(COLD_ENVIRONMENT)
    service["mem_limit"] = f"{cluster.memory_mb(state)}m"
    service["extra_hosts"] = _hosts(state, node, monitoring_host)
    _alias(service, cluster.server_name(node))
    _network(service, "egress") if isinstance(service["networks"], list) else service["networks"].setdefault("egress", {})
    _publish(state, node, service, (cluster.HTTP_PORT, cluster.NATIVE_PORT, cluster.INTERSERVER_PORT, cluster.METRICS_PORT), monitoring_host)


def _keeper(state: dict[str, Any], node: str, base: dict[str, Any], monitoring_host: str | None) -> dict[str, Any]:
    server = base["clickhouse"]
    service = {key: copy.deepcopy(server[key]) for key in ("logging", "security_opt", "cap_drop", "image", "restart") if key in server}
    service.update({
        "profiles": [cluster.KEEPER_PROFILE], "user": "101:101", "mem_limit": "1g", "pids_limit": 1024, "read_only": True, "tmpfs": ["/tmp"],
        "entrypoint": ["clickhouse", "keeper"], "command": ["--config-file=/etc/clickhouse-keeper/keeper.xml"],
        "volumes": [f"./{GENERATED}/keeper.xml:/etc/clickhouse-keeper/keeper.xml:ro", f"clickhouse-keeper-{cluster.generation(state)}-{cluster.keeper_ids(state)[node]}:/var/lib/clickhouse"],
        "networks": {"telemetry": {"aliases": [cluster.keeper_name(node)]}, "egress": {}},
        "extra_hosts": _hosts(state, node, monitoring_host),
        # The member listens for the others. It answers clients only once two of the three run, so waiting for that here would
        # stop the first one from ever being started; Fleet asks for the quorum itself.
        "healthcheck": {"test": ["CMD-SHELL", f"grep -qE ':{cluster.RAFT_PORT:04X} 0+:0000 0A' /proc/net/tcp /proc/net/tcp6"],
                        "interval": "10s", "timeout": "5s", "retries": 12, "start_period": "20s"},
    })
    _publish(state, node, service, (cluster.KEEPER_PORT, cluster.RAFT_PORT, cluster.METRICS_PORT), monitoring_host)
    return service


def _sidecar(base: dict[str, Any], config: str, profile: str, networks: list[str]) -> dict[str, Any]:
    """A small TCP relay from the web image, the way the application listeners run."""
    service = copy.deepcopy(base["application-listeners"])
    service.update({
        "profiles": [profile], "entrypoint": ["nginx", "-c", "/etc/nginx/relay.conf", "-g", "daemon off;"],
        "volumes": [f"./{config}:/etc/nginx/relay.conf:ro"], "networks": networks,
        "healthcheck": {"test": ["CMD", "pgrep", "nginx"], "interval": "10s", "timeout": "5s", "retries": 3},
    })
    return service


def _environment_of(service: dict[str, Any]) -> dict[str, Any]:
    value = service.get("environment")
    return value if isinstance(value, dict) else {}


def _reads_telemetry(name: str, service: dict[str, Any]) -> bool:
    keys = _environment_of(service)
    return name == "telemetry-gateway" or name == "caddy" or any(key in keys for key in ("CLICKHOUSE_URL", "CLICKHOUSE_ENDPOINT", "GRAFANA_CLICKHOUSE_HOST"))


def apply_compose(state: dict[str, Any], node: dict[str, Any], base: dict[str, Any], compose: dict[str, Any], *, monitoring_host: str | None) -> None:
    services = compose["services"]
    name = node["name"]
    source = base["services"]
    if hubs.present(state):
        _apply_hubs(state, node, source, services)
    if cluster.enabled(state):
        _apply_cluster(state, node, source, services, monitoring_host)
    if hubs.present(state) or cluster.enabled(state):
        _declare(base, compose)


def _declare(base: dict[str, Any], compose: dict[str, Any]) -> None:
    volumes = compose.setdefault("volumes", {})
    networks = compose.setdefault("networks", {})
    for service in compose["services"].values():
        for volume in service.get("volumes", []):
            source = str(volume.get("source", "")) if isinstance(volume, dict) else volume.split(":", 1)[0]
            if source and not source.startswith((".", "/", "$")):
                volumes.setdefault(source, copy.deepcopy(base.get("volumes", {}).get(source, {})))
        for network in service.get("networks", []):
            networks.setdefault(network, copy.deepcopy(base.get("networks", {}).get(network, {})))


def _apply_hubs(state: dict[str, Any], node: dict[str, Any], source: dict[str, Any], services: dict[str, Any]) -> None:
    if hubs.enabled(state) and node["role"] in hubs.SENDER_ROLES and "vector" in services:
        vector = services["vector"]
        vector["volumes"] = [f"./{TELEMETRY}/vector.yaml:/etc/vector/vector.yaml:ro" if v.startswith("./docker/vector/vector.yaml:") else v
                             for v in vector["volumes"]]
        vector["depends_on"] = {RELAY: {"condition": "service_started"}}
        profiles = list(vector.get("profiles", []))
        relay = _sidecar(source, f"{TELEMETRY}/relay.conf", profiles[0] if profiles else "edge", ["telemetry", "egress"])
        relay["profiles"] = [p for p in profiles if p != "telemetry"] or ["edge"]
        relay["volumes"].append(f"./{CERTIFICATES}:{hubs.CERTIFICATES}:ro")
        services[RELAY] = relay
        _network(vector, "telemetry")
    binds = hubs.listen_addresses(state, node["name"]) if node["role"] == "hub" else []
    if binds:
        collector = copy.deepcopy(source["vector"])
        collector["profiles"] = ["hub"]
        collector["mem_limit"] = "2g"
        # Only what the hub's sinks read; it has no edge identity and serves no live counters.
        collector["environment"] = {key: value for key, value in collector["environment"].items()
                                    if key.startswith(("VECTOR_", "CLICKHOUSE_"))}
        collector.pop("depends_on", None)
        collector["volumes"] = [f"./{TELEMETRY}/hub.yaml:/etc/vector/vector.yaml:ro", "telemetry-hub-data:/vector-data-dir",
                                f"./{CERTIFICATES}:{hubs.CERTIFICATES}:ro"]
        published = [f"{cluster.bracketed(bind)}:{port}:{port}/tcp" for bind in binds for port in hubs.PORTS.values()]
        collector["ports"] = published + list(collector.get("ports", []))
        collector["networks"] = ["telemetry", "egress"]
        services[HUB_COLLECTOR] = collector


def _apply_cluster(state: dict[str, Any], node: dict[str, Any], source: dict[str, Any], services: dict[str, Any], monitoring_host: str | None) -> None:
    name = node["name"]
    member = name in cluster.servers(state)
    if name == monitoring_host and not member:
        services.pop("clickhouse", None)
    if member:
        if "clickhouse" not in services:
            server = copy.deepcopy(source["clickhouse"])
            server["profiles"] = [cluster.NODE_PROFILE]
            server["volumes"] = [volume for volume in server["volumes"] if "init.sql" not in volume]
            services["clickhouse"] = server
        _server(state, name, services["clickhouse"], monitoring_host)
    if name in cluster.keeper_nodes(state):
        services[KEEPER] = _keeper(state, name, source, monitoring_host)
    if name in cluster.client_nodes(state, monitoring_host):
        consumers = {key: value for key, value in services.items() if key not in {"clickhouse", "clickhouse-migrate"} and _reads_telemetry(key, value)}
        networks = {"telemetry", "egress"}
        for service in consumers.values():
            networks.update(service.get("networks", []))
        networks.discard("ingress")
        profile = "hub" if node["role"] == "hub" else ROUTER_PROFILE
        services[ROUTER] = _sidecar(source, f"{GENERATED}/router.conf", profile, sorted(networks))
        for service in services.values():
            environment = _environment_of(service)
            if "CLICKHOUSE_URL" in environment:
                environment["CLICKHOUSE_CLUSTER"] = cluster.CLUSTER
    if name == monitoring_host:
        services["clickhouse-migrate"] = {
            **copy.deepcopy(source["clickhouse-migrate"]),
            "entrypoint": ["sh", "/cluster.sh", "migrate"],
            "volumes": ["./docker/clickhouse/cluster.sh:/cluster.sh:ro", "./docker/clickhouse/migrations:/migrations:ro"],
            "networks": ["telemetry", "egress"],
            "extra_hosts": _hosts(state, name, monitoring_host, own=True),
        }
        services["clickhouse-migrate"]["environment"].update({
            "CLICKHOUSE_NODES": cluster.client_list(state),
            "CLICKHOUSE_ZK_ROOT": cluster.zk_root(state),
            "CLICKHOUSE_SEED_HOST": cluster.client_list(state).split()[0].split(":", 1)[1],
        })
        services["clickhouse-migrate"].pop("depends_on", None)
    for service in services.values():
        depends = service.get("depends_on")
        if "clickhouse" not in services and isinstance(depends, dict):
            depends.pop("clickhouse", None)
    for key in ("telemetry-gateway", "caddy"):
        if key in services and name == monitoring_host:
            services[key]["volumes"] = [f"./{GENERATED}/Caddyfile:/etc/caddy/Caddyfile:ro" if ":/etc/caddy/Caddyfile:" in v else v
                                        for v in services[key]["volumes"]]


def write_files(renderer: Any, state: dict[str, Any], node: dict[str, Any], services: dict[str, Any], destination: Path, *, monitoring_host: str | None) -> None:
    if not (cluster.enabled(state) or hubs.present(state)):
        return
    root = renderer.repo_root
    name = node["name"]

    def directory(relative: str) -> Path:
        path = destination / relative
        path.mkdir(parents=True, exist_ok=True, mode=0o755)
        for part in (destination / "generated", path):
            if part.exists():
                part.chmod(0o755)
        return path

    def write(path: Path, text: str, mode: int = 0o644) -> None:
        atomic_write(path, text, mode)

    if hubs.present(state):
        base = yaml.safe_load((root / "docker/vector/vector.yaml").read_text(encoding="utf-8"))
        base.pop("tests", None)
        if RELAY in services:
            target = directory(TELEMETRY)
            write(target / "vector.yaml", _yaml(hubs.sender_config(base)))
            write(target / "relay.conf", hubs.relay_config(state, node))
            _certificates(renderer, destination, name, server=False)
        if HUB_COLLECTOR in services:
            write(directory(TELEMETRY) / "hub.yaml", _yaml(hubs.hub_config(base)))
            _certificates(renderer, destination, name, server=True)
    if cluster.enabled(state):
        target = None
        if "clickhouse" in services:
            target = directory(f"{GENERATED}/users.d")
            for file in ("telemetry.xml", "grafana.xml"):
                write(target / file, cluster.cluster_users((root / "docker/clickhouse/users.d" / file).read_text(encoding="utf-8")))
            write(target / "zz-cluster.xml", cluster.CLUSTER_PROFILES)
            write(directory(GENERATED) / "cluster.xml", cluster.server_config(state, name))
        if KEEPER in services:
            write(directory(GENERATED) / "keeper.xml", cluster.keeper_config(state, name))
        if ROUTER in services:
            write(directory(GENERATED) / "router.conf", cluster.router_config(state, name, monitoring_host))
        if name == monitoring_host:
            for key in ("telemetry-gateway", "caddy"):
                if key in services:
                    source = "Caddyfile.telemetry" if key == "telemetry-gateway" else "Caddyfile"
                    text = (root / "deploy/production" / source).read_text(encoding="utf-8")
                    write(directory(GENERATED) / "Caddyfile", text.replace("reverse_proxy clickhouse:8123", f"reverse_proxy {ROUTER}:8123"))
        # A node whose collector stays direct still needs ids, or two equal counts would pass for a retry.
        if "vector" in services and RELAY not in services:
            base = yaml.safe_load((root / "docker/vector/vector.yaml").read_text(encoding="utf-8"))
            base.pop("tests", None)
            write(directory(TELEMETRY) / "vector.yaml", _yaml(hubs.with_ids(base)))
            services["vector"]["volumes"] = [f"./{TELEMETRY}/vector.yaml:/etc/vector/vector.yaml:ro" if v.startswith("./docker/vector/vector.yaml:") else v
                                             for v in services["vector"]["volumes"]]


def prometheus_config(state: dict[str, Any], destination: Path, monitoring_host: str | None, node: str) -> None:
    """Point the ClickHouse scrape job at every server and Keeper member instead of the one local server."""
    if not cluster.enabled(state) or node != monitoring_host:
        return
    for path in (destination / "generated/monitoring/prometheus.yml", destination / "docker/prometheus/prometheus.yml"):
        if not path.exists():
            continue
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        targets = []
        for name in cluster.member_names(state):
            address = "clickhouse" if name == node and name in cluster.servers(state) else cluster.bracketed(cluster.address(state, name, node))
            targets.append({"targets": [f"{address}:{cluster.METRICS_PORT}"], "labels": {"instance": f"{name}:{cluster.METRICS_PORT}"}})
        for job in config["scrape_configs"]:
            if job["job_name"] == "clickhouse":
                job["static_configs"] = targets
        atomic_write(path, _yaml(config), 0o644)


def _yaml(document: Any) -> str:
    return "# Rendered by cdnfoundry-fleet. Do not edit.\n" + yaml.safe_dump(document, sort_keys=False, width=1000)


def _certificates(renderer: Any, destination: Path, name: str, *, server: bool) -> None:
    ca, certificate, key = renderer.pki.ensure_telemetry_certificate(name, server_name=hubs.SERVER_NAME if server else None)
    if renderer.dry_run:
        return
    target = destination / CERTIFICATES
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    stem = "server" if server else "client"
    for source, file, mode in ((ca, "ca.crt", 0o644), (certificate, f"{stem}.crt", 0o644), (key, f"{stem}.key", 0o600)):
        atomic_write(target / file, source.read_bytes(), mode)
