from __future__ import annotations

import copy
import ipaddress
import json
import os
import shutil
import shlex
import tempfile
from pathlib import Path
from typing import Any

from . import cache_tier, databases, ha, host_network, identity_authority, key_exchange, management as mg, packet_filter, peer_cache
from .actions import ORIGIN_PROBE_ACTIVATION
from .certs import PKI
from .common import RenderError, atomic_write, quote_env, sync_tree, sync_directory, exchange_directories
from .firewall import HUB_PORT, fleet_addresses, render_firewall_script
from .compose import (
    VAR_RE,
    bind_mount_sources,
    dump_yaml,
    load_yaml,
    prune_top_level,
    required_env,
    select_services,
)
from . import dns_distribution as dns_module
from . import object_store as store_module
from . import application, clickhouse_cluster, clickhouse_render, database_cluster, database_recovery, hub_telemetry, monitoring_cluster, monitoring_render, network, octane
from .state import FleetState, object_store_enabled

HEALTH_WAIT_PY = '''import json, subprocess, sys, time
targets = set(sys.argv[1].split())
compose = ["docker", "compose", "--env-file", ".env.prod", *sys.argv[2:]]
deadline = time.monotonic() + 300
pending = sorted(targets)
while pending:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        sys.exit("Services did not become healthy within 300s: " + ", ".join(pending))
    raw = subprocess.check_output([*compose, "ps", "--all", "--format", "json", *sorted(targets)],
                                  text=True, timeout=min(20, remaining))
    rows = []
    for line in raw.splitlines():
        if line.strip():
            value = json.loads(line)
            rows.extend(value if isinstance(value, list) else [value])
    states = {name: [] for name in targets}
    for row in rows:
        name = row.get("Service")
        if name in states:
            if row.get("State") in {"exited", "dead"}:
                sys.exit("Service stopped before becoming healthy: " + name)
            states[name].append(row.get("State") == "running" and row.get("Health") == "healthy")
    pending = sorted(name for name, values in states.items() if not values or not all(values))
    if pending:
        time.sleep(min(2, max(0, deadline - time.monotonic())))
'''


# Before a start that recreates this member while it is the primary, hand the role to the synchronous standby: writes
# stop for a moment instead of for a failover. Without a healthy standby nothing is handed over and the start goes on.
DATABASE_HANDOVER = """member="$(docker compose --env-file .env.prod ps -q database-member 2>/dev/null || true)"
if [ -n "$member" ]; then
    wanted="$(docker compose --env-file .env.prod --profile database-member config --hash database-member | awk '{print $2}')"
    running="$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.config-hash" }}' "$member")"
    if [ "$wanted" != "$running" ] && docker exec "$member" wget -q -O /dev/null http://127.0.0.1:8008/primary; then
        echo "Handing the database primary over before this member restarts."
        docker exec "$member" /opt/patroni/bin/patronictl -c /etc/patroni.yml switchover --force || echo "No standby could take over; the restart continues."
    fi
fi
"""


class Renderer:
    def __init__(self, repo_root: Path, store: FleetState, output_dir: Path, *, dry_run: bool = False,
                 origin_probe_allowed: bool = False) -> None:
        self.repo_root = repo_root.resolve()
        self.store = store
        self.output_dir = output_dir.resolve()
        self.dry_run = dry_run
        self.origin_probe_allowed = origin_probe_allowed
        self.pki = PKI(store.pki_dir, dry_run=dry_run)

    def render(self, state: dict[str, Any], *, node_name: str | None = None) -> list[Path]:
        if self.dry_run:
            return self._render_generation(state, node_name=node_name)
        active = self.output_dir
        active.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        candidate = Path(tempfile.mkdtemp(prefix=f".{active.name}.candidate-", dir=active.parent))
        activated = False
        try:
            if active.exists():
                shutil.copytree(active, candidate, dirs_exist_ok=True, symlinks=True)
            self.output_dir = candidate
            paths = self._render_generation(state, node_name=node_name)
            sync_tree(candidate)
            if active.exists():
                exchange_directories(candidate, active)
                activated = True
                sync_directory(active.parent)
                # Keep a complete previous fleet generation, in addition to the
                # existing per-node .previous compatibility layout.
                previous = active.with_name(active.name + ".previous")
                if previous.exists():
                    shutil.rmtree(previous)
                os.replace(candidate, previous)
            else:
                os.replace(candidate, active)
                activated = True
            sync_directory(active.parent)
            return [active / path.relative_to(candidate) for path in paths]
        finally:
            self.output_dir = active
            # After exchange, candidate contains recovery material. If archival
            # failed, retain it for the operator instead of deleting it.
            if not activated and candidate.exists():
                shutil.rmtree(candidate)

    @staticmethod
    def _with_database_settings(state: dict[str, Any]) -> dict[str, Any]:
        """The fleet-wide database choice becomes environment on every control node, beneath the node's own extra_env, which still wins."""
        derived = {**databases.remote_environment(state, "control"), **(databases.remote_environment(state, "usage") if databases.effective_usage_mode(state) == "remote" else {})}
        if not derived:
            return state
        merged = {**state, "nodes": {name: ({**node, "extra_env": {**derived, **node.get("extra_env", {})}} if node["role"] == "control" else node)
                                     for name, node in state["nodes"].items()}}
        return merged

    def _render_generation(self, state: dict[str, Any], *, node_name: str | None = None) -> list[Path]:
        state = self._with_database_settings(state)
        names = [node_name] if node_name else sorted(state["nodes"])
        rendered: list[Path] = []
        for name in names:
            if name not in state["nodes"]:
                raise RenderError(f"Unknown node: {name}")
            node = state["nodes"][name]
            if not node.get("enabled", True):
                continue
            rendered.append(self._render_node(state, node))
        self._render_fleet_files(state)
        return rendered

    def _render_node(self, state: dict[str, Any], node: dict[str, Any]) -> Path:
        base = load_yaml(self.repo_root / "compose.prod.yml")
        monitoring_enabled = state["features"]["monitoring"]["mode"] != "disabled"
        monitoring_host = self._is_monitoring_host(state, node)
        retired = node["name"] in state["features"]["monitoring"].get("retired", [])
        if node["role"] == "monitoring" and state["features"]["monitoring"]["mode"] == "colocated" and not retired:
            raise RenderError(
                f"{node['name']} has the monitoring role, but monitoring is colocated on the control node. "
                f"Run configure-monitoring --mode dedicated --host {node['name']}, or remove the node"
            )
        if node["role"] == application.ROLE:
            application.apply_node(state, node, base["services"])
        watcher = ha.is_watcher(state, node)
        logs_enabled = state["features"]["logs"]["mode"] == "centralized"
        filtered = select_services(
            base,
            role=node["role"],
            monitoring_enabled=monitoring_enabled,
            logs_enabled=logs_enabled,
            monitoring_host=monitoring_host or watcher,
            origin_probe=self._origin_probe_enabled(state, node),
            upload_scanner=self._upload_scanner_enabled(state, node),
            object_store=node["role"] == "control" and object_store_enabled(state),
            object_store_balancer=node["role"] == "control" and store_module.kind(state) == "distributed",
            dns_lightning=dns_module.lightning_enabled(state),
            application_listeners=application.enabled(state),
            octane=octane.enabled(node),
            database_profiles=database_cluster.profiles(state, node) | database_recovery.profiles(state, node),
            dns_agent=dns_module.agent_runs(state, node),
            retired_monitoring=retired,
        )
        if database_cluster.active(state) and node["role"] == "control":
            filtered["services"].pop("control-db", None)
        database_cluster.apply_compose(state, node, filtered["services"])
        database_recovery.apply_compose(state, node, filtered)
        if node["role"] == application.ROLE and "db-pooler" in filtered["services"]:
            pooler = filtered["services"]["db-pooler"]
            pooler["extra_hosts"] = [f"control-db={application.peer_address(state, node, application.control_node(state))}"]
            # The node's application uses one port for the pooler and for its direct connection.
            port = str(application.published_port(state, "control-db"))
            pooler["healthcheck"] = {**pooler["healthcheck"], "test": [port if item == "5432" else item for item in pooler["healthcheck"]["test"]]}
        if node["role"] == "control":
            application.apply_control(state, node, filtered["services"])
        octane.apply_compose(node, filtered["services"])
        if watcher:
            ha.restrict_to_watcher(filtered["services"])
        self._apply_generated_overrides(state, node, filtered)
        host_network.apply_compose(state, node, base, filtered)
        packet_filter.apply_compose(state, node, base, filtered)
        monitoring_render.apply_compose(state, node, base, filtered, fallback=self.store.secret_path(monitoring_cluster.FALLBACK_SECRET).exists())
        telemetry_host = monitoring_cluster.monitoring_host(state)
        clickhouse_render.apply_compose(state, node, base, filtered, monitoring_host=telemetry_host)
        peer_cells = peer_cache.apply_compose(state, node, filtered)
        tier_cells = cache_tier.apply_compose(state, node, filtered)
        key_exchange.apply_compose(state, node, filtered)
        prune_top_level(filtered)
        member = bool(monitoring_cluster.duties(state, node["name"]))
        env = self._environment(state, node, required_env(filtered), monitoring_host=monitoring_host or watcher or member)
        if member and "grafana" in monitoring_cluster.duties(state, node["name"]):
            host = state["nodes"][monitoring_cluster.monitoring_host(state)]
            env = monitoring_render.environment(state, node, env, self._environment(state, host, set(env), monitoring_host=True))
        if node["role"] == application.ROLE:
            env = {**env, **self._shared_application_environment(state), **application.environment(state, node)}

        destination = self.output_dir / node["name"]
        if self.dry_run:
            return destination
        self.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.output_dir.chmod(0o700)
        with tempfile.TemporaryDirectory(prefix=f".{node['name']}.", dir=self.output_dir) as tmp_dir:
            tmp = Path(tmp_dir)
            self._copy_runtime_files(filtered, tmp)
            certificate_node = {**node, "additional_ips": network.addresses_of(state, node["name"])}
            if node["role"] == "control":
                certificate_node["additional_dns_names"] = [f"edge-control.{state['global']['operator_domain']}"]
            self.pki.copy_node_material(certificate_node, tmp / "pki", include_private_key=node["role"] not in {"edge", "dns-edge"})
            atomic_write(tmp / "compose.yml", dump_yaml(filtered), 0o600)
            atomic_write(tmp / ".env.prod", self._format_env(env), 0o600)
            self._write_generated_configs(state, node, tmp, monitoring_host or watcher or member)
            monitoring_render.write_files(self, state, node, filtered["services"], tmp)
            clickhouse_render.write_files(self, state, node, filtered["services"], tmp, monitoring_host=telemetry_host)
            clickhouse_render.prometheus_config(state, tmp, telemetry_host, node["name"])
            peer_cache.write_files(state, node, tmp, peer_cells, self.pki)
            cache_tier.write_files(state, node, tmp, tier_cells, self.pki)
            key_exchange.write_files(state, node, filtered["services"], tmp)
            self._write_database_cluster(state, node, filtered["services"], tmp)
            for filename, (text, mode) in self._own_tls_files(state, filtered.get("services", {})).items():
                atomic_write(tmp / "tls" / filename, text, mode)
            atomic_write(tmp / "README.md", self._node_readme(state, node, filtered), 0o600)
            atomic_write(tmp / "validate.sh", self._validate_script(node, filtered), 0o700)
            atomic_write(tmp / "firewall.sh", render_firewall_script(state, node), 0o700)
            atomic_write(tmp / "start.sh", self._start_script(state, node), 0o700)
            atomic_write(tmp / 'prepare-dns.sh', Path(__file__).with_name('host-dns.sh').read_text(), 0o700)
            atomic_write(tmp / "stop.sh", self._stop_script(), 0o700)
            previous = destination.with_name(destination.name + ".previous")
            if previous.exists():
                shutil.rmtree(previous)
            if destination.exists():
                os.replace(destination, previous)
            os.replace(tmp, destination)
        return destination

    def _apply_telemetry_path(self, state: dict[str, Any], node: dict[str, Any], services: dict[str, Any]) -> None:
        """Send this node's telemetry over the private network: its certificate name resolves to the address of that path."""
        host = self._feature_host(state, "monitoring")
        if host is None or host["name"] == node["name"]:
            return
        value = network.reach(state, node["name"], host["name"])
        if not value:
            return
        for service in services.values():
            if any(key in str(service.get("environment", "")) for key in ("CLICKHOUSE_URL", "LOKI_ENDPOINT")):
                service["extra_hosts"] = [*service.get("extra_hosts", []), f"telemetry.{state['global']['operator_domain']}={value}"]

    def _shared_application_environment(self, state: dict[str, Any]) -> dict[str, str]:
        """The application settings and secrets of the control node, which every application node uses unchanged."""
        control = application.control_node(state)
        core = {"services": {"core": load_yaml(self.repo_root / "compose.prod.yml")["services"]["core"]}}
        names = {match[0] for match in VAR_RE.findall(dump_yaml(core))}
        values = self._environment(state, control, required_env(core), monitoring_host=self._is_monitoring_host(state, control))
        return {key: value for key, value in values.items() if key in names and not key.startswith("CDNF_")}

    def _is_monitoring_host(self, state: dict[str, Any], node: dict[str, Any]) -> bool:
        feature = state["features"]["monitoring"]
        if feature["mode"] == "colocated":
            owner = ha.telemetry_owner(state)
            return node["role"] == "control" and (owner is None or owner == node["name"])
        if feature["mode"] == "dedicated":
            return feature.get("host") == node["name"]
        return False

    def _own_tls_files(self, state: dict[str, Any], services: dict[str, Any]) -> dict[str, tuple[str, int]]:
        """Operator-supplied certificates for the names this node's Caddy serves. The two-node control ingress certificate wins for `control`."""
        names = list(mg.MANAGEMENT_NAMES) if "caddy" in services else (["grafana", "telemetry"] if "telemetry-gateway" in services else [])
        if ha.section(state).get("ingress_certificate"):
            names = [n for n in names if n != "control"]
        return mg.caddy_files(self.store.state_dir, names)

    def _apply_generated_overrides(self, state: dict[str, Any], node: dict[str, Any], compose: dict[str, Any]) -> None:
        services = compose.get("services", {})
        if self._own_tls_files(state, services):
            for gateway in ("caddy", "telemetry-gateway"):
                if gateway in services:
                    services[gateway].setdefault("volumes", []).append("./tls:/etc/caddy/own-tls:ro")
        gateway_ip = node.get("extra_env", {}).get("EDGE_HOST_GATEWAY_IPV4")
        if gateway_ip and "edge-agent" in services:
            # Some Docker hosts materialize the symbolic host-gateway as the
            # literal text "invalid IP". Embed the inspected bridge address in
            # the generated bundle so later agent recreations retain it.
            services["edge-agent"]["extra_hosts"] = [f"host-gateway:{gateway_ip}"]
        if "prometheus" in services:
            # Fleet targets include other hosts; internal networks cannot route
            # those scrapes. Keep private service networks and add outbound access.
            networks = services["prometheus"].setdefault("networks", [])
            if "egress" not in networks:
                networks.append("egress")
            compose.setdefault("networks", {}).setdefault("egress", {})
        if "node-exporter" in services:
            bind = node.get("monitor_ipv4") or node["bind_ipv4"]
            ports = [f"{bind}:9100:9100/tcp"]
            if node.get("monitor_ipv6"):
                ports.append(f"[{node['monitor_ipv6']}]:9100:9100/tcp")
            services["node-exporter"]["ports"] = ports
            networks = services["node-exporter"].setdefault("networks", [])
            if "egress" not in networks:
                networks.append("egress")
        if "dnsdist" in services and state["features"]["monitoring"]["mode"] != "disabled":
            bind = node.get("monitor_ipv4") or node["bind_ipv4"]
            services["dnsdist"].setdefault("ports", []).append(f"{bind}:8083:8083/tcp")
        if "pdns-lightning-node" in services and state["features"]["monitoring"]["mode"] != "disabled":
            bind = node.get("monitor_ipv4") or node["bind_ipv4"]
            services["pdns-lightning-node"].setdefault("ports", []).append(f"{bind}:8500:8500/tcp")
        self._apply_telemetry_path(state, node, services)
        if node.get("bind_ipv6"):
            self._add_ipv6_publications(services, node["bind_ipv6"])
        if "log-collector" in services:
            service = services["log-collector"]
            service["command"] = ["--config", "/etc/vector/operational.yaml"]
            service["healthcheck"] = {
                "test": ["CMD", "vector", "validate", "--no-environment", "/etc/vector/operational.yaml"],
                "interval": "30s",
                "timeout": "5s",
                "retries": 3,
            }
        if node["role"] in {"dns", "dns-edge"}:
            # A DNS node is a PowerDNS secondary with a local SQLite store; it has no database service.
            if "pdns-auth" not in services or "pdns-db" in services:
                raise RenderError(f"DNS node {node['name']} must contain pdns-auth and no PowerDNS database")
            # The database migration belongs to the control node's primary.
            services.pop("pdns-migrate", None)
        if node["role"] == "control":
            if "pdns-db" not in services or "pdns-primary" not in services:
                raise RenderError(f"Control node {node['name']} does not contain pdns-db and pdns-primary services")
        if dns_module.lightning_enabled(state) and "pdns-primary" in services:
            # The primary stores zones in LMDB and Lightning Stream copies them: it publishes no transfer port (v4 or v6)
            # and no longer waits for the PostgreSQL store it does not use.
            primary = services["pdns-primary"]
            primary.pop("ports", None)
            primary.get("depends_on", {}).pop("pdns-db", None)
            if not primary.get("depends_on"):
                primary.pop("depends_on", None)
        for service in ("pdns-auth", "pdns-primary"):
            if service in services:
                pdns_env = services[service].setdefault("environment", {})
                # The official PowerDNS image only consumes its documented API-key
                # environment variable; arbitrary PDNS_<setting> values do not
                # override a mounted configuration. Render the credentials into the
                # node-private configuration instead.
                for setting in ("PDNS_gpgsql_password", "PDNS_api_key", "PDNS_gpgsql_host", "PDNS_gpgsql_dbname", "PDNS_gpgsql_user"):
                    pdns_env.pop(setting, None)
                # Supplementary group matches the activated secret file. Keep the
                # image's non-root service user without exposing credentials to all users.
                services[service]["group_add"] = sorted({*services[service].get("group_add", []), "82"})
        ha.apply_compose(state, node, services)
        if node["role"] == "usage":
            self._apply_usage_database(state, node, services)
        if node["role"] == "control" and self._uses_remote_control_db(node):
            # External PostgreSQL is selected with DB_URL or a DB_HOST other than the
            # Compose service name. Remove the embedded database and every dependency
            # edge to it; Valkey remains host-local unless REDIS_URL/REDIS_HOST is
            # overridden separately.
            services.pop("control-db", None)
            for service in services.values():
                depends = service.get("depends_on")
                if isinstance(depends, dict):
                    depends.pop("control-db", None)
                elif isinstance(depends, list):
                    service["depends_on"] = [name for name in depends if name != "control-db"]

        if node["role"] == "monitoring":
            # A dedicated telemetry host must not accidentally start a second control database.
            # The provisioning helper is retained and pointed at the external control database;
            # this keeps the read-only role and views deterministic on first activation.
            services.pop("control-db", None)
            for service in services.values():
                depends = service.get("depends_on")
                if isinstance(depends, dict):
                    depends.pop("control-db", None)
                elif isinstance(depends, list):
                    service["depends_on"] = [name for name in depends if name != "control-db"]

    def _cluster_secret(self, state: dict[str, Any], name: str) -> str:
        """Empty unless the control database runs as a cluster."""
        return self._secret(name) if database_cluster.active(state) else ""

    def _recovery_secret(self, state: dict[str, Any], name: str) -> str:
        """Empty unless the control database can be returned to any minute; the S3 keys are empty for a directory repository."""
        if not database_recovery.enabled(state):
            return ""
        if name != database_recovery.CIPHER_SECRET and database_recovery.section(state)["repository"]["type"] != "s3":
            return ""
        return self._secret(name)

    def _write_database_cluster(self, state: dict[str, Any], node: dict[str, Any], services: dict[str, Any], destination: Path) -> None:
        generated = destination / "generated" / "database"
        if "database-member" in services:
            atomic_write(generated / "patroni.yml", database_cluster.patroni_config(state, node), 0o644)
        if database_cluster.active(state) and node["role"] == "control":
            atomic_write(generated / "haproxy.cfg", database_cluster.haproxy_config(state, node), 0o644)
        if "db-pooler" in services:
            port = application.published_port(state, "control-db") if node["role"] == application.ROLE else 5432
            atomic_write(generated / "pgbouncer.ini", database_cluster.pgbouncer_config(port), 0o644)
            # start.sh gives the file to the container's user.
            atomic_write(destination / "secrets" / "pgbouncer-users.txt",
                         database_cluster.users_file("cdnf", self._secret("control-db-password")), 0o600)

    def _usage_password(self, state: dict[str, Any], node: dict[str, Any]) -> str:
        """The usage node holds the one password; the control nodes read the same value. Without a usage node a control node may carry its own."""
        if node["role"] == "usage":
            return self._optional_node_secret("usage-db-password", node)
        if databases.effective_usage_mode(state) == "remote":
            path = self.store.secret_path("usage-db-password")
            if self.dry_run:
                return "dry-run-usage-db-password-placeholder"
            if not path.exists():
                raise RenderError("The usage database is remote; store its password with `set-secret --secret usage-db-password --from-file <file>`")
            return self.store.read_secret("usage-db-password")
        usage = self.usage_node(state)
        return self._optional_node_secret("usage-db-password", usage if usage is not None else node)

    @staticmethod
    def usage_node(state: dict[str, Any]) -> dict[str, Any] | None:
        """The one enabled usage-role node, if the fleet has one."""
        return next((n for n in state["nodes"].values() if n["role"] == "usage" and n.get("enabled", True)), None)

    def _grafana_usage_environment(self, state: dict[str, Any], node: dict[str, Any], values: dict[str, str]) -> dict[str, str]:
        """Where Grafana's usage panels read: the control database unless usage lives on its own server."""
        if node["role"] not in {"control", "monitoring"}:
            return {}
        mode = databases.effective_usage_mode(state)
        if mode == "colocated":
            return {"GRAFANA_USAGE_POSTGRES_HOST": values["GRAFANA_POSTGRES_HOST"], "GRAFANA_USAGE_POSTGRES_PORT": values["GRAFANA_POSTGRES_PORT"],
                    "GRAFANA_USAGE_POSTGRES_DATABASE": values["GRAFANA_POSTGRES_DATABASE"], "GRAFANA_USAGE_POSTGRES_SSLMODE": values["GRAFANA_POSTGRES_SSLMODE"],
                    "GRAFANA_USAGE_POSTGRES_SSLROOTCERT": values.get("GRAFANA_POSTGRES_SSLROOTCERT", "")}
        if mode == "node":
            usage = self.usage_node(state)
            assert usage is not None
            host, port, database, user, sslmode, ca = network.reach(state, node["name"], usage["name"]) or usage["public_ipv4"], "5432", "cdnfoundry_usage", "cdnfoundry_usage", "verify-full", True
        else:
            entry = databases.settings(state, "usage")
            host, port, database, user, sslmode, ca = str(entry["host"]), str(entry["port"]), entry["database"], entry["username"], entry["sslmode"], bool(entry.get("ca"))
        root = "/run/secrets/usage-db-ca.crt" if ca else ""
        result = {"GRAFANA_USAGE_POSTGRES_HOST": host, "GRAFANA_USAGE_POSTGRES_PORT": port, "GRAFANA_USAGE_POSTGRES_DATABASE": database,
                  "GRAFANA_USAGE_POSTGRES_SSLMODE": sslmode, "GRAFANA_USAGE_POSTGRES_SSLROOTCERT": root,
                  # The provisioning step creates Grafana's read-only role on that server with the usage credentials.
                  "GRAFANA_USAGE_PROVISION_HOST": host, "GRAFANA_USAGE_PROVISION_PORT": port, "GRAFANA_USAGE_PROVISION_DATABASE": database,
                  "GRAFANA_USAGE_PROVISION_USER": user, "GRAFANA_USAGE_PROVISION_PASSWORD": self._usage_password(state, node), "GRAFANA_USAGE_PROVISION_SSLMODE": sslmode}
        if mode == "remote" and ca and node["role"] == "monitoring":
            result["USAGE_DB_CA_FILE"] = f"./{databases.CA_DIRECTORY}/usage-ca.crt"
        return result

    def _usage_hba(self, state: dict[str, Any]) -> str:
        """Only the control nodes may connect, only over TLS, only with a password; the node's own containers use the socket."""
        lines = [
            "# Rendered by cdnfoundry-fleet. The usage database accepts the control nodes over TLS with a password, and nothing else.",
            "local all all trust",
            "host all all 127.0.0.1/32 trust",
            "host all all ::1/128 trust",
        ]
        for control in sorted((n for n in state["nodes"].values() if n["role"] == "control" and n.get("enabled", True)), key=lambda n: n["name"]):
            for field in ("public_ipv4", "public_ipv6", "bind_ipv4", "bind_ipv6"):
                value = control.get(field)
                if value and value not in {"0.0.0.0", "::"}:
                    address = ipaddress.ip_address(value)
                    line = f"hostssl cdnfoundry_usage cdnfoundry_usage {address}/{32 if address.version == 4 else 128} scram-sha-256"
                    if line not in lines:
                        lines.append(line)
        # Grafana reads the usage view with its own read-only role, from the hosts that run it: a control node, or the monitoring host.
        for reader in sorted((n for n in state["nodes"].values() if n["role"] in {"control", "monitoring"} and n.get("enabled", True)), key=lambda n: n["name"]):
            for field in ("public_ipv4", "public_ipv6", "bind_ipv4", "bind_ipv6"):
                value = reader.get(field)
                if value and value not in {"0.0.0.0", "::"}:
                    address = ipaddress.ip_address(value)
                    line = f"hostssl cdnfoundry_usage cdnf_grafana {address}/{32 if address.version == 4 else 128} scram-sha-256"
                    if line not in lines:
                        lines.append(line)
        usage = self.usage_node(state)
        for client in sorted((n for n in state["nodes"].values() if n["role"] in {"control", "monitoring"} and n.get("enabled", True)), key=lambda n: n["name"]):
            value = network.reach(state, usage["name"], client["name"]) if usage else None
            if value:
                address = ipaddress.ip_address(value)
                user = "cdnfoundry_usage" if client["role"] == "control" else "cdnf_grafana"
                for role in [user, *(["cdnf_grafana"] if client["role"] == "control" else [])]:
                    lines.append(f"hostssl cdnfoundry_usage {role} {address}/{32 if address.version == 4 else 128} scram-sha-256")
        return "\n".join(lines) + "\n"

    def _apply_usage_database(self, state: dict[str, Any], node: dict[str, Any], services: dict[str, Any]) -> None:
        """TLS from the node's fleet certificate, the generated access rules, and one listener on the node's bind address."""
        service = services.get("usage-db")
        if service is None:
            raise RenderError(f"Usage node {node['name']} does not contain the usage-db service")
        bind = node.get("bind_ipv4") or "0.0.0.0"
        tls = "/var/lib/postgresql/tls"
        service["command"] = [
            "sh", "-ec",
            f"install -d -o postgres -g postgres -m 700 {tls} && "
            f"install -o postgres -g postgres -m 600 /run/usage-tls/node.key {tls}/server.key && "
            f"install -o postgres -g postgres -m 644 /run/usage-tls/node.crt {tls}/server.crt && "
            f"exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file={tls}/server.crt -c ssl_key_file={tls}/server.key "
            "-c ssl_min_protocol_version=TLSv1.2 -c password_encryption=scram-sha-256 -c hba_file=/etc/postgresql/pg_hba.conf -c listen_addresses=*",
        ]
        service["ports"] = [f"{bind}:5432:5432/tcp"]
        service.setdefault("volumes", []).extend(["./pki:/run/usage-tls:ro", "./usage/pg_hba.conf:/etc/postgresql/pg_hba.conf:ro"])

    def _environment(
        self,
        state: dict[str, Any],
        node: dict[str, Any],
        needed: set[str],
        *,
        monitoring_host: bool,
    ) -> dict[str, str]:
        operator_domain = state["global"]["operator_domain"]
        values: dict[str, str] = {
            "CDNF_RELEASE": node["release"],
            "CDNF_CORE_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-core:{node['release']}",
            "CDNF_WEB_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-web:{node['release']}",
            "CDNF_EDGE_CONTROL_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-edge-control:{node['release']}",
            "CDNF_EDGE_RUNTIME_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-edge-runtime:{node['release']}",
            "CDNF_EDGE_AGENT_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-edge-agent:{node['release']}",
            "CDNF_EDGE_GATEWAY_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-edge-gateway:{node['release']}",
            "CDNF_MMDB_UPDATER_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-mmdb-updater:{node['release']}",
            "CDNF_LIGHTNING_STREAM_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-lightning-stream:{node['release']}",
            "CDNF_CONTROL_DB_IMAGE": f"ghcr.io/cdnfoundry/cdnfoundry-control-db:{node['release']}",
            "HOST_BIND_IPV4": node["bind_ipv4"],
            "HOST_BIND_IPV6": node.get("bind_ipv6") or "::",
            "DNS_BIND_V4": node["bind_ipv4"],
            "APP_URL": f"https://control.{operator_domain}",
            "CONTROL_HOSTNAME": f"control.{operator_domain}",
            "TELEMETRY_HOSTNAME": f"telemetry.{operator_domain}",
            "GRAFANA_HOSTNAME": f"grafana.{operator_domain}",
            "APP_KEY": self._secret("app-key"),
            "EDGE_ARTIFACT_SIGNING_KEY": self._secret("artifact-signing-key"),
            "EDGE_ARTIFACT_SIGNING_NEXT_KEY": "",
            "CONTROL_DB_PASSWORD": self._secret("control-db-password"),
            "REDIS_PASSWORD": self._secret("valkey-password"),
            "CLICKHOUSE_PASSWORD": self._secret("clickhouse-password"),
            "CLICKHOUSE_INGEST_PASSWORD": self._secret("clickhouse-ingest-password"),
            "CLICKHOUSE_READER_PASSWORD": self._secret("clickhouse-reader-password"),
            "CLICKHOUSE_ZONES_PASSWORD": self._secret("clickhouse-zones-password"),
            "CLICKHOUSE_URL": self._clickhouse_url(state, node),
            "GRAFANA_ADMIN_PASSWORD": self._secret("grafana-admin-password"),
            "GRAFANA_CLICKHOUSE_PASSWORD": self._secret("grafana-clickhouse-password"),
            "GRAFANA_POSTGRES_PASSWORD": self._secret("grafana-postgres-password"),
            "METRICS_TOKEN_FILE": "./secrets/metrics-token",
            "EDGE_PROXY_SECRET_FILE": "./secrets/edge-proxy-secret.conf",
            # Production Compose PKI contract (control, edge and DNS roles).
            "EDGE_IDENTITY_CA_CERTIFICATE": "./pki/edge-identity-ca.crt",
            "EDGE_IDENTITY_CA_PRIVATE_KEY": "./pki/edge-identity-ca.key",
            "EDGE_CONTROL_SERVER_CERTIFICATE": "./pki/node.crt",
            "EDGE_CONTROL_SERVER_PRIVATE_KEY": "./pki/node.key",
            "EDGE_CONTROL_CA_CERTIFICATE": "./pki/edge-server-ca.crt",
            "EDGE_CONTROL_URL": self._edge_control_url(state),
            "EDGE_RUNTIME_TLS_CERTIFICATE": "/dev/shm/cdnfoundry/edge-runtime.crt",
            "EDGE_RUNTIME_TLS_PRIVATE_KEY": "/dev/shm/cdnfoundry/edge-runtime.key",
            "EDGE_STATE_ENCRYPTION_KEY_FILE": "/dev/shm/cdnfoundry/edge-state-encryption.key",
            # A PoP that also runs a DNS node lets its agent drive the node's local PowerDNS API.
            "EDGE_DNS_API_URL": "http://pdns-auth:8081" if node["role"] == "dns-edge" and not dns_module.lightning_enabled(state) else "",
            "EDGE_DNS_API_KEY": self._optional_node_secret("pdns-api-key", node) if node["role"] == "dns-edge" else "",
            "LOG_ROLE": node["role"],
            "LOG_HOST": node["name"],
            "LOG_COLLECTOR_ID": node["name"],
            "LOKI_ENDPOINT": self._loki_url(state, node),
            "LOG_AUTH_TOKEN": self._secret("log-auth-token"),
            "EDGE_STATUS_TOKEN": self._optional_node_secret("edge-status-token", node),
            "EDGE_NETWORK_SUBNET": host_network.DEFAULT_EDGE_SUBNET,
            "FPM_NETWORK_SUBNET": "172.31.254.0/29",
            "EDGE_ID": node.get("edge_id") or "",
            "CDNF_TELEMETRY_POP": node["name"],
            "CDNF_TELEMETRY_REGION": node["region"],
            "EDGE_BOOTSTRAP_TOKEN": self._optional_node_secret("edge-bootstrap-token", node),
            "PDNS_DB_PASSWORD": self._optional_node_secret("pdns-db-password", node),
            "USAGE_DB_PASSWORD": self._usage_password(state, node),
            "PDNS_API_KEY": self._optional_node_secret("pdns-api-key", node),
            "RESTIC_REPOSITORY": state["features"]["backups"].get("repository") or "",
            "RESTIC_PASSWORD_FILE": "./secrets/restic-password",
            "BACKUP_ACCESS_KEY_ID": self._secret("backup-access-key"),
            "BACKUP_SECRET_ACCESS_KEY": self._secret("backup-secret-key"),
            "BACKUP_DEFAULT_REGION": state["features"]["backups"].get("region") or "us-east-1",
            "ACME_CONTACT_EMAIL": state["global"].get("acme_email", ""),
            "SESSION_SECURE_COOKIE": "true",
            "CONTROL_BIND": "127.0.0.1:8080",
            "DB_URL": "",
            "CONTROL_REPLICATION_PASSWORD": self._cluster_secret(state, "control-replication-password"),
            "PATRONI_RESTAPI_PASSWORD": self._cluster_secret(state, "database-restapi-password"),
            "DATABASE_RECOVERY_CIPHER_PASS": self._recovery_secret(state, database_recovery.CIPHER_SECRET),
            "DATABASE_RECOVERY_S3_KEY": self._recovery_secret(state, database_recovery.ACCESS_SECRET),
            "DATABASE_RECOVERY_S3_SECRET": self._recovery_secret(state, database_recovery.KEY_SECRET),
            "DB_HOST": "control-db",
            "DB_PORT": "5432",
            "DB_SSLMODE": "prefer",
            "REDIS_URL": "",
            "REDIS_HOST": "redis",
            "REDIS_CACHE_HOST": "cache",
            "VALKEY_CONFIG_FILE": "./secrets/valkey.conf",
            # The private object store of the change log: a single service on the control node, a cluster of object-store
            # nodes behind a balancer, or an external service.
            # Explicit values in every mode: Compose allows no inline defaults. Off means no key exists and the log is served from PostgreSQL.
            **self._object_store_environment(state, node),
            **self._dns_distribution_environment(state, node),
            # Regional hubs: the hubs an edge host tries first, and the limits of a hub node.
            "EDGE_HUBS": self._hub_list(state, node),
            "EDGE_HUB_PORT": str(HUB_PORT),
            "EDGE_HUB_CACHE_MAX_BYTES": str(8 << 30),
            "EDGE_HUB_MEMORY": "512m",
            "EDGE_HUB_CPUS": "1",
            # Empty on a single node. The control node takes part in the scheduler election once an application node serves.
            "APPLICATION_NODE_NAME": node["name"] if node["role"] == "control" and application.clustered(state) else "",
            "APPLICATION_NODE_KIND": "control",
            # Only a two-node control plane fills these; see ha.environment.
            "CONTROL_NODE_NAME": "",
            "CONTROL_PEER_ADDRESSES": "",
            "REDIS_PORT": "6379",
            "ACME_DIRECTORY_URL": "https://acme-v02.api.letsencrypt.org/directory",
            "ACME_VERIFY_TLS": "true",
            "ACME_ZEROSSL_EAB_KID": "",
            "ACME_ZEROSSL_EAB_HMAC_KEY": "",
            "ACME_GOOGLE_EAB_KID": "",
            "ACME_GOOGLE_EAB_HMAC_KEY": "",
            "ACME_DNS_PROBE_SERVER": "",
            "TLS_UPLOAD_TRUST_FILE": "",
            "BACKUP_KEEP_DAILY": "14",
            "BACKUP_KEEP_WEEKLY": "8",
            "BACKUP_KEEP_MONTHLY": "6",
            "BACKUP_RESTORE_ALLOWED": "false",
            "VECTOR_METRICS_URL": "http://vector:9598/metrics",
            "WAF_RULESET_VERSION": "owasp-crs/4.30.0-modsecurity/3.0.17",
            "EDGE_IDENTITY_VALIDITY_DAYS": "365",
            "REDIS_CACHE_PORT": "6379",
            "REDIS_CACHE_URL": "",
            "EDGE_IDENTITY_CA_PRIVATE_KEY_PASSPHRASE": "",
            "GRAFANA_EXPLORE_URL": f"https://grafana.{operator_domain}/explore?left=%7B%22datasource%22:%22loki%22%7D",
            "EDGE_CONTROL_BIND": "0.0.0.0:8443",
            "EDGE_RUNTIME_VERSIONS": "{}",
            "EDGE_GATEWAY_METRICS_ADDRESS": "0.0.0.0:9105",
            "EDGE_GATEWAY_MAX_CONNECTIONS": "8192",
            # The runtime store stays off until an operator turns it on for a node with update-node --extra-env.
            "EDGE_RUNTIME_STORE": "false",
            "EDGE_STORE_SIZE": "2g",
            # The store is filled from the change log only on a node that turns it on with update-node --extra-env.
            "EDGE_STORE_FROM_CHANGE_LOG": "false",
            # Purges are read from the signed purge log only on a node that turns it on.
            "EDGE_PURGE_MARKERS": "false",
            # Route health for anycast stays off until an operator turns it on for a node with update-node --extra-env.
            "EDGE_ANYCAST_HEALTH": "false",
            "EDGE_ANYCAST_ADDRESSES": "",
            "EDGE_ANYCAST_STORE_LAG_SECONDS": "60",
            "EDGE_ANYCAST_HOLD_SECONDS": "30",
            "EDGE_ANYCAST_DISK_MIN_FREE_PERCENT": "5",
            "EDGE_ANYCAST_UPLINK_MBPS": "0",
            "EDGE_ANYCAST_UPLINK_SATURATED_PERCENT": "95",
            "EDGE_ANYCAST_UPLINK_SOURCE": "/dev/null",
            "EDGE_GATEWAY_MAX_CONNECTIONS_PER_ADDRESS": "256",
            "EDGE_GATEWAY_IDLE_TIMEOUT_SECONDS": "120",
            "EDGE_GATEWAY_HALF_CLOSE_TIMEOUT_SECONDS": "30",
            "EDGE_GATEWAY_STATUS_URL": "http://host-gateway:9105/metrics",
            "EDGE_GATEWAY_ADDRESS_MAP": "{}",
            "EDGE_GATEWAY_REQUIRE_ADDRESS_MAP": "false",
            "MMDB_PROVIDER": "ipfire",
            "MMDB_IPFIRE_DOWNLOAD_URL": "",
            "MMDB_TARGET_FILE": "GeoLite2-City.mmdb",
            "MMDB_DOWNLOAD_INTERVAL_SECONDS": "86400",
            "MMDB_DOWNLOAD_RETRIES": "5",
            "MMDB_EXPECTED_SHA256": "",
            "MMDB_CHECKSUM_URL": "",
            "MMDB_DOWNLOAD_URL": "",
            "MMDB_DOWNLOAD_HEADER": "",
            "MMDB_ASN_DOWNLOAD_URL": "",
            "MMDB_ASN_EXPECTED_SHA256": "",
            "MMDB_ASN_CHECKSUM_URL": "",
            "LOG_BUFFER_BYTES": "2147483648",
            # Bind only addresses configured on the local host. public_ipv4 may be
            # an advertised NAT or floating address and is not necessarily bindable.
            "LOG_METRICS_BIND": f"{node.get('monitor_ipv4') or node['bind_ipv4']}:9599",
            "LOKI_RETENTION_PERIOD": "336h",
            "LOKI_MAX_QUERY_LENGTH": "744h",
            "PROMETHEUS_EDGE_TARGETS_FILE": "./generated/prometheus-edge-targets.yml",
            "PROMETHEUS_PROBE_TARGETS_FILE": "./generated/prometheus-probe-targets.yml",
            "PROMETHEUS_VECTOR_TARGETS_FILE": "./generated/prometheus-vector-targets.yml",
            "VECTOR_METRICS_BIND": f"{node.get('monitor_ipv4') or node['bind_ipv4']}:9598",
            "PROMETHEUS_LOG_TARGETS_FILE": "./generated/prometheus-log-targets.yml",
            "PROMETHEUS_CONTROL_TARGETS_FILE": "./generated/prometheus-control-targets.yml",
            "PROMETHEUS_NODE_TARGETS_FILE": "./generated/prometheus-node-targets.yml",
            "PROMETHEUS_DNS_TARGETS_FILE": "./generated/prometheus-dns-targets.yml",
            "PROMETHEUS_DNS_LIGHTNING_TARGETS_FILE": "./generated/prometheus-dns-lightning-targets.yml",
            "GRAFANA_ADMIN_USER": "admin",
            "GRAFANA_BIND": "127.0.0.1:3000",
            "GRAFANA_COOKIE_SECURE": "true",
            "GRAFANA_LOKI_URL": "http://loki:3100",
            "GRAFANA_CLICKHOUSE_HOST": clickhouse_render.ROUTER if clickhouse_cluster.enabled(state) else "clickhouse",
            "GRAFANA_CLICKHOUSE_PORT": "9000",
            "GRAFANA_CLICKHOUSE_PROTOCOL": "native",
            "GRAFANA_CLICKHOUSE_SECURE": "false",
            "GRAFANA_CLICKHOUSE_USER": "cdnf_grafana",
            "GRAFANA_POSTGRES_HOST": "control-db",
            "GRAFANA_POSTGRES_PORT": "5432",
            "GRAFANA_POSTGRES_DATABASE": "cdnf",
            "GRAFANA_POSTGRES_USER": "cdnf_grafana",
            "GRAFANA_POSTGRES_SSLMODE": "disable",
            "GRAFANA_USAGE_POSTGRES_HOST": "control-db",
            "GRAFANA_USAGE_POSTGRES_PORT": "5432",
            "GRAFANA_USAGE_POSTGRES_DATABASE": "cdnf",
            "GRAFANA_USAGE_POSTGRES_SSLMODE": "disable",
            "GRAFANA_POSTGRES_PROVISION_HOST": "control-db",
            "GRAFANA_POSTGRES_PROVISION_PORT": "5432",
        }
        explicit_env = node.get("extra_env", {})
        derived_env: set[str] = set()
        usage = self.usage_node(state)
        if node["role"] == "control" and usage is not None and databases.effective_usage_mode(state) == "node":
            # The control plane connects to the fleet's usage node over TLS, verified against the fleet CA, at the address in its certificate.
            for key, value in {"USAGE_DB_HOST": network.reach(state, node["name"], usage["name"]) or usage["public_ipv4"], "USAGE_DB_PORT": "5432", "USAGE_DB_SSLMODE": "verify-full"}.items():
                if key not in explicit_env:
                    values[key] = value
                    derived_env.add(key)
        if node["role"] in {"control", application.ROLE}:
            values.update(identity_authority.environment(state))
            derived_env.update(identity_authority.environment(state))
        if node["role"] == "control" and cache_tier.regions(state) and "EDGE_CACHE_TIER_REGIONS" not in explicit_env:
            # The panel offers these regions to a domain that pins the tier near its origin.
            values["EDGE_CACHE_TIER_REGIONS"] = cache_tier.environment(state)
            derived_env.add("EDGE_CACHE_TIER_REGIONS")
        if clickhouse_cluster.enabled(state):
            values["CLICKHOUSE_CLUSTER_SECRET"] = self._secret("clickhouse-cluster-secret")
            values["CLICKHOUSE_INTERSERVER_PASSWORD"] = self._secret("clickhouse-interserver-password")
            if clickhouse_cluster.cold(state):
                values["CLICKHOUSE_COLD_ACCESS_KEY"] = self._secret("clickhouse-cold-access-key")
                values["CLICKHOUSE_COLD_SECRET_KEY"] = self._secret("clickhouse-cold-secret-key")
        values.update(explicit_env)
        if node["role"] in {"edge", "dns-edge", "dns", "hub"} and values.get("EDGE_BOOTSTRAP_TOKEN") and not values.get("EDGE_ID"):
            raise RenderError(
                f"Node {node['name']} has an edge bootstrap token but no EDGE_ID; configure both credentials together"
            )
        if node["role"] == "control" and self._uses_remote_control_db(node):
            # Keep Grafana's control-database provisioning and datasource pointed at
            # the same external PostgreSQL endpoint unless the operator overrides them.
            remote_host = values.get("DB_HOST", "")
            remote_port = values.get("DB_PORT", "5432")
            remote_sslmode = values.get("DB_SSLMODE", "verify-full")
            if remote_host:
                defaults = {
                    "GRAFANA_POSTGRES_PROVISION_HOST": remote_host,
                    "GRAFANA_POSTGRES_PROVISION_PORT": remote_port,
                    "GRAFANA_POSTGRES_HOST": remote_host,
                    "GRAFANA_POSTGRES_PORT": remote_port,
                    "GRAFANA_POSTGRES_SSLMODE": remote_sslmode,
                    "GRAFANA_POSTGRES_DATABASE": values.get("DB_DATABASE", "cdnf"),
                }
                for key, value in defaults.items():
                    if key not in explicit_env:
                        values[key] = value
                        derived_env.add(key)
        if node["role"] == "monitoring" and "GRAFANA_POSTGRES_HOST" in needed:
            control = next((item for item in state["nodes"].values() if item["role"] == "control"), None)
            control_env = control.get("extra_env", {}) if control else {}
            remote_host = explicit_env.get("GRAFANA_POSTGRES_HOST") or control_env.get("DB_HOST")
            if not remote_host or remote_host == "control-db":
                raise RenderError(
                    "Dedicated monitoring requires an externally reachable control PostgreSQL endpoint; "
                    "set GRAFANA_POSTGRES_HOST on the monitoring node or DB_HOST on the control node"
                )
            defaults = {
                "GRAFANA_POSTGRES_PROVISION_HOST": remote_host,
                "GRAFANA_POSTGRES_HOST": remote_host,
                "GRAFANA_POSTGRES_PROVISION_PORT": explicit_env.get("GRAFANA_POSTGRES_PORT")
                or control_env.get("DB_PORT", "5432"),
                "GRAFANA_POSTGRES_PORT": explicit_env.get("GRAFANA_POSTGRES_PORT")
                or control_env.get("DB_PORT", "5432"),
                "GRAFANA_POSTGRES_SSLMODE": explicit_env.get("GRAFANA_POSTGRES_SSLMODE")
                or control_env.get("DB_SSLMODE", "verify-full"),
                "DB_SSLMODE": control_env.get("DB_SSLMODE", "verify-full"),
                "GRAFANA_POSTGRES_SSLROOTCERT": control_env.get("GRAFANA_POSTGRES_SSLROOTCERT", ""),
                "GRAFANA_POSTGRES_DATABASE": control_env.get("DB_DATABASE", "cdnf"),
            }
            if control_env.get("DB_CA_FILE"):
                defaults["DB_CA_FILE"] = control_env["DB_CA_FILE"]
            for key, value in defaults.items():
                if key not in explicit_env:
                    values[key] = value
                    derived_env.add(key)
        for key, value in self._grafana_usage_environment(state, node, values).items():
            if key not in explicit_env:
                values[key] = value
                derived_env.add(key)
        values.update(ha.environment(state, node))
        missing = sorted(key for key in needed if key not in values)
        if missing:
            raise RenderError(
                f"Node {node['name']} is missing required environment values: {', '.join(missing)}; use extra_env"
            )
        # Minimal role environment: only variables referenced by the filtered Compose plus generated configs.
        always = {"CDNF_RELEASE", "HOST_BIND_IPV4", "HOST_BIND_IPV6", "VECTOR_METRICS_BIND"}
        if node["role"] in {"dns", "dns-edge"}:
            always |= {"PDNS_API_KEY"}
        if node["role"] == "dns-edge":
            always |= {"EDGE_DNS_API_URL", "EDGE_DNS_API_KEY"}
        if node["role"] in {"dns", "dns-edge"}:
            always |= {"DNSDIST_PACKET_CACHE_ENTRIES", "DNSDIST_PACKET_CACHE_MAX_TTL"}
        if node["role"] == "control":
            always |= {"PDNS_DB_PASSWORD", "PDNS_API_KEY", "USAGE_DB_PASSWORD"} | ha.always_variables(state, node)
        if node["role"] == "usage":
            always |= {"USAGE_DB_PASSWORD"}
        if node["role"] == store_module.STORE_ROLE:
            always |= {"OBJECT_STORE_NODE_ADDRESS", "OBJECT_STORE_NODE_NAME", "OBJECT_STORE_MASTERS", "OBJECT_STORE_RUN_MASTER", "OBJECT_STORE_VOLUME_MAX"}
        if state["features"]["logs"]["mode"] == "centralized":
            always |= {
                "LOG_ROLE", "LOG_HOST", "LOG_COLLECTOR_ID", "LOKI_ENDPOINT",
                "LOG_AUTH_TOKEN", "LOG_METRICS_BIND",
            }
        # Operator-supplied values are deliberate overrides. Include them even when
        # Compose gives the variable a default (`${VAR:-...}`), otherwise edge
        # enrollment, gateway address maps, MMDB tuning, and remote dependencies are
        # silently lost from the generated bundle.
        explicit = set(explicit_env) | derived_env
        if values.get("EDGE_BOOTSTRAP_TOKEN"):
            explicit.add("EDGE_BOOTSTRAP_TOKEN")
        return {
            key: values[key]
            for key in sorted(needed | always | explicit)
            if key in values and (values[key] != "" or key in needed)
        }

    def _secret(self, name: str, *, node: str | None = None) -> str:
        if self.dry_run:
            return f"dry-run-{name}-placeholder"
        return self.store.read_secret(name, node=node)

    def _store_secret(self, state: dict[str, Any], node: dict[str, Any], name: str) -> str:
        """An object store key, created the first time the store is on; empty while it is off and on every other role.

        The keys of an external service are the operator's: they are read, never created.
        """
        kind = store_module.kind(state)
        if node["role"] != "control" or kind == "off":
            return ""
        if kind == "external":
            external = f"{name.replace('object-store-', 'object-store-external-', 1)}"
            if self.dry_run:
                return f"dry-run-{external}-placeholder"
            if not self.store.secret_path(external).exists():
                raise RenderError(f"The object store is external; store its keys with `set-secret --secret {store_module.EXTERNAL_SECRETS[0]} --from-file <file>` and `--secret {store_module.EXTERNAL_SECRETS[1]}`")
            return self.store.read_secret(external)
        if not self.dry_run:
            self.store.ensure_secret(name)
        return self._secret(name)

    def _object_store_environment(self, state: dict[str, Any], node: dict[str, Any]) -> dict[str, str]:
        """What the control plane needs to reach the store, and what a store node needs to join the cluster."""
        kind = store_module.kind(state)
        section = store_module.entry(state)
        values = {
            "OBJECT_STORE_S3_CONFIG_FILE": "./secrets/object-store-s3.json",
            "OBJECT_STORE_TLS_CERTIFICATE": "./secrets/object-store-tls.crt",
            "OBJECT_STORE_TLS_PRIVATE_KEY": "./secrets/object-store-tls.key",
            "OBJECT_STORE_ENABLED": "true" if kind != "off" else "false",
            "OBJECT_STORE_ENDPOINT": {"single": "http://object-store:8333", "distributed": "http://object-store:8333", "external": section.get("endpoint", "")}.get(kind, ""),
            "OBJECT_STORE_ACCESS_KEY": self._store_secret(state, node, "object-store-access-key"),
            "OBJECT_STORE_SECRET_KEY": self._store_secret(state, node, "object-store-secret-key"),
            "OBJECT_STORE_BUCKET": section.get("bucket", store_module.DEFAULT_BUCKET) if kind != "off" else "",
            "OBJECT_STORE_REGION": section.get("region", store_module.DEFAULT_REGION),
            "OBJECT_STORE_PATH_STYLE": "true" if section.get("path_style", True) else "false",
        }
        if node["role"] == store_module.STORE_ROLE:
            chosen = store_module.masters(state)
            if not chosen:
                # Before the mode is distributed, a node is rendered as a master only if it will be one.
                chosen = store_module.choose_masters(state)
            by_name = {n["name"]: n for n in state["nodes"].values()}
            values.update({
                "OBJECT_STORE_NODE_ADDRESS": network.store_address(state, node),
                "OBJECT_STORE_NODE_NAME": node["name"],
                "OBJECT_STORE_MASTERS": ",".join(f"{network.store_address(state, by_name[name])}:{store_module.MASTER_PORT}" for name in chosen if name in by_name),
                "OBJECT_STORE_RUN_MASTER": "true" if node["name"] in chosen else "false",
                "OBJECT_STORE_VOLUME_MAX": "100",
            })
        return values

    def _dns_distribution_environment(self, state: dict[str, Any], node: dict[str, Any]) -> dict[str, str]:
        """How zones reach the DNS nodes, and the DNSdist packet cache. Explicit values in every mode: Compose allows no inline defaults."""
        section = dns_module.entry(state)
        lightning = dns_module.lightning_enabled(state)
        values = {
            "DNS_DISTRIBUTION": section["mode"],
            "DNSDIST_PACKET_CACHE_ENTRIES": str(section["packet_cache_entries"]),
            "DNSDIST_PACKET_CACHE_MAX_TTL": str(section["packet_cache_max_ttl"]),
            "DNS_LIGHTNING_BUCKET": dns_module.BUCKET,
            "DNS_LIGHTNING_REGION": store_module.entry(state).get("region", store_module.DEFAULT_REGION),
            "DNS_LIGHTNING_INSTANCE": node["name"],
            # Compose interpolates every service, including the ones in a profile that is off, so these never stay empty.
            "DNS_LIGHTNING_PRIMARY_ENDPOINT": dns_module.UNUSED_ENDPOINT,
            "DNS_LIGHTNING_NODE_ENDPOINT": dns_module.UNUSED_ENDPOINT,
        }
        if lightning and node["role"] == "control":
            values["DNS_LIGHTNING_PRIMARY_ENDPOINT"] = dns_module.store_endpoint_for_primary(state)
        if lightning and node["role"] in {"dns", "dns-edge"}:
            values["DNS_LIGHTNING_NODE_ENDPOINT"] = dns_module.store_endpoint_for_nodes(state)
        return values

    def _dns_lightning_keys(self, state: dict[str, Any], node: dict[str, Any]) -> tuple[str, str]:
        """The key pair the Lightning Stream container of this node holds. The primary writes with the object store's own pair; a DNS
        node holds a pair that can list and read the DNS bucket and write nothing."""
        if node["role"] == "control":
            return self._store_secret(state, node, "object-store-access-key"), self._store_secret(state, node, "object-store-secret-key")
        if self.dry_run:
            return "dry-run-dns-lightning-access-key-placeholder", "dry-run-dns-lightning-secret-key-placeholder"
        if not all(self.store.secret_path(name).exists() for name in dns_module.READER_SECRETS):
            raise RenderError(
                f"The DNS distribution is lightning_stream and the object store is external; store a key pair that can only list and read the {dns_module.BUCKET} bucket "
                f"with `set-secret --secret {dns_module.READER_SECRETS[0]} --from-file <file>` and `--secret {dns_module.READER_SECRETS[1]}`")
        return self.store.read_secret(dns_module.READER_SECRETS[0]), self.store.read_secret(dns_module.READER_SECRETS[1])

    def _optional_node_secret(self, name: str, node: dict[str, Any]) -> str:
        path = self.store.secret_path(name, node=node["name"])
        if self.dry_run:
            return f"dry-run-{name}-placeholder" if path.exists() else ""
        return self.store.read_secret(name, node=node["name"]) if path.exists() else ""

    @staticmethod
    def _uses_remote_control_db(node: dict[str, Any]) -> bool:
        extra = node.get("extra_env", {})
        if str(extra.get("DB_URL", "")).strip():
            return True
        host = str(extra.get("DB_HOST", "")).strip()
        return bool(host and host != "control-db")

    def _edge_control_url(self, state: dict[str, Any]) -> str:
        return f"https://edge-control.{state['global']['operator_domain']}:8443"

    @staticmethod
    def _add_ipv6_publications(services: dict[str, Any], bind: str) -> None:
        mappings = {
            "caddy": [(80, "tcp"), (443, "tcp"), (443, "udp"), (8444, "tcp")],
            "pdns-primary": [(5300, "tcp"), (5300, "udp")],
            "telemetry-gateway": [(80, "tcp"), (443, "tcp"), (8444, "tcp")],
            "dnsdist": [(53, "tcp"), (53, "udp")],
            "edge-gateway": [(80, "tcp"), (443, "tcp"), (443, "udp")],
            # Agents enroll and sync over mTLS; a PoP that has only IPv6 must still reach the control plane.
            "edge-control": [(8443, "tcp")],
        }
        for service_name, ports in mappings.items():
            if service_name in services:
                current = services[service_name].setdefault("ports", [])
                current.extend(f"[{bind}]:{port}:{port}/{protocol}" for port, protocol in ports)

    @staticmethod
    def _management_networks(state: dict[str, Any]) -> str:
        """Operator networks plus every fleet address, so the hosts keep probing and scraping one another. Empty when unrestricted."""
        configured = state["global"].get("management_networks") or []
        if not configured:
            return ""
        v4, v6 = fleet_addresses(state)
        for name in state["nodes"]:
            v4 = [*v4, *(a for a in network.addresses_of(state, name) if ":" not in a and a not in v4)]
        return " ".join([*configured, *(f"{a}/32" for a in v4), *(f"{a}/128" for a in v6)])

    @staticmethod
    def _addresses(state: dict[str, Any], roles: tuple[str, ...], family: int) -> str:
        """The public addresses of these nodes, then the addresses they use on the private network."""
        chosen = [node for node in state["nodes"].values() if node["enabled"] and (not roles or node["role"] in roles)]
        found = [node[f"public_ipv{family}"] for node in chosen if node.get(f"public_ipv{family}")]
        found += [value for node in chosen for value in network.addresses_of(state, node["name"])
                  if ipaddress.ip_address(value).version == family and value not in found]
        return " ".join(found)

    def _control_allowlist(self, state: dict[str, Any], *, family: int = 4) -> str:
        return self._addresses(state, ("control",), family)

    def _edge_allowlist(self, state: dict[str, Any], *, family: int = 4) -> str:
        return self._addresses(state, ("edge", "dns-edge"), family)

    def _all_public_ipv4(self, state: dict[str, Any]) -> str:
        return self._addresses(state, (), 4)

    def _all_public_ipv6(self, state: dict[str, Any]) -> str:
        return self._addresses(state, (), 6)

    def _feature_host(self, state: dict[str, Any], feature: str) -> dict[str, Any] | None:
        cfg = state["features"][feature]
        if cfg["mode"] == "disabled":
            return None
        if cfg["mode"] == "colocated":
            owner = ha.telemetry_owner(state)
            if owner is not None:
                return state["nodes"][owner]
            return next((node for node in state["nodes"].values() if node["role"] == "control"), None)
        name = cfg.get("host")
        return state["nodes"].get(name) if name else None

    def _clickhouse_url(self, state: dict[str, Any], node: dict[str, Any]) -> str:
        if clickhouse_cluster.enabled(state) and node["name"] in clickhouse_cluster.client_nodes(state, monitoring_cluster.monitoring_host(state)):
            return f"http://{clickhouse_render.ROUTER}:8123"
        host = self._feature_host(state, "monitoring")
        if host is None:
            return "http://127.0.0.1:8123"
        if host["name"] == node["name"]:
            return "http://clickhouse:8123"
        return f"https://telemetry.{state['global']['operator_domain']}:8444"

    def _loki_url(self, state: dict[str, Any], node: dict[str, Any]) -> str:
        cfg = state["features"]["logs"]
        if cfg.get("endpoint"):
            return cfg["endpoint"]
        host = state["nodes"].get(cfg.get("host")) if cfg.get("host") else None
        if host is None:
            return "http://127.0.0.1:3100"
        if host["name"] == node["name"]:
            return "http://loki:3100"
        return f"https://telemetry.{state['global']['operator_domain']}:8444"

    def _format_env(self, env: dict[str, str]) -> str:
        return "".join(f"{key}={quote_env(value)}\n" for key, value in sorted(env.items()))

    def _copy_runtime_files(self, compose: dict[str, Any], destination: Path) -> None:
        for relative in sorted(bind_mount_sources(compose)):
            if relative.parts and relative.parts[0] in {'generated', 'pki', 'secrets', 'ha', 'tls', 'usage', 'databases'}:
                continue
            source = (self.repo_root / relative).resolve()
            try:
                source.relative_to(self.repo_root)
            except ValueError as exc:
                raise RenderError(f"Compose bind mount escapes repository: {relative}") from exc
            if not source.exists():
                raise RenderError(f"Missing runtime file referenced by Compose: {relative}")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target, dirs_exist_ok=True)
            else:
                shutil.copy2(source, target)
            self._make_runtime_path_readable(target)

    @staticmethod
    def _make_runtime_path_readable(path: Path) -> None:
        """Make non-secret bind-mounted configuration readable by container users."""
        paths = [path]
        if path.is_dir():
            paths.extend(path.rglob("*"))
        for candidate in paths:
            current_mode = candidate.stat().st_mode & 0o777
            if candidate.is_dir():
                candidate.chmod(current_mode | 0o555)
            elif candidate.is_file():
                candidate.chmod(current_mode | 0o444)

    def _object_store_balancer(self, state: dict[str, Any]) -> str:
        """The one stable address of a distributed store: the first healthy node takes every request, the next one takes over on a failure."""
        upstreams = " ".join(f"https://{network.store_address(state, n)}:{store_module.S3_PORT}" for n in store_module.serving_nodes(state))
        return f"""# Rendered by cdnfoundry-fleet. Do not edit.
{{
	auto_https off
}}

:{store_module.S3_PORT} {{
	reverse_proxy {upstreams} {{
		# One node takes every request, so a read after a write meets the same filer; the others wait for it to fail.
		lb_policy first
		lb_try_duration 20s
		lb_try_interval 250ms
		fail_duration 30s
		max_fails 1
		health_uri /status
		health_interval 3s
		health_timeout 2s
		health_status 2xx
		# A request body is buffered, so a retry on the next node can send it again.
		request_buffers 32MiB
		transport http {{
			tls_trust_pool file /etc/caddy/fleet-ca.crt
			dial_timeout 3s
			response_header_timeout 60s
		}}
	}}
}}
"""

    def _object_store_config(self, state: dict[str, Any]) -> str:
        """The object store's identities: the access key and secret key the control node's workers use, and, while the DNS nodes
        copy their zones through the store, the reader that can list and read the DNS bucket and nothing else."""
        identities: list[dict[str, Any]] = [{
            "name": "cdnfoundry",
            "credentials": [{"accessKey": self.store.read_secret("object-store-access-key"), "secretKey": self.store.read_secret("object-store-secret-key")}],
            "actions": ["Admin", "Read", "Write", "List"],
        }]
        if dns_module.lightning_enabled(state) and store_module.kind(state) != "external":
            self.store.ensure_secret(dns_module.READER_SECRETS[0])
            self.store.ensure_secret(dns_module.READER_SECRETS[1])
            identities.append({
                "name": "dns-node-reader",
                "credentials": [{"accessKey": self.store.read_secret(dns_module.READER_SECRETS[0]), "secretKey": self.store.read_secret(dns_module.READER_SECRETS[1])}],
                "actions": [f"Read:{dns_module.BUCKET}", f"List:{dns_module.BUCKET}"],
            })
        return json.dumps({"identities": identities}, indent=2) + "\n"

    def _write_generated_configs(
        self, state: dict[str, Any], node: dict[str, Any], destination: Path, monitoring_host: bool
    ) -> None:
        secrets_dir = destination / "secrets"
        secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if node["role"] == "usage":
            atomic_write(destination / "usage" / "pg_hba.conf", self._usage_hba(state), 0o644)
        if node["role"] == store_module.STORE_ROLE and not self.dry_run:
            self.store.ensure_secret("object-store-access-key")
            self.store.ensure_secret("object-store-secret-key")
            atomic_write(secrets_dir / "object-store-s3.json", self._object_store_config(state), 0o640)
            # The S3 gateway reads the node certificate of the fleet CA; it runs as another user, so the pair is copied to a group-readable path.
            atomic_write(secrets_dir / "object-store-tls.crt", (destination / "pki" / "node.crt").read_bytes(), 0o644)
            atomic_write(secrets_dir / "object-store-tls.key", (destination / "pki" / "node.key").read_bytes(), 0o640)
        if dns_module.lightning_enabled(state) and node["role"] in {"control", "dns", "dns-edge"}:
            access_key, secret_key = self._dns_lightning_keys(state, node)
            atomic_write(secrets_dir / "dns-lightning-access-key", access_key, 0o640)
            atomic_write(secrets_dir / "dns-lightning-secret-key", secret_key, 0o640)
        if (node["role"] in {"control", application.ROLE} or monitoring_host) and not self.dry_run:
            databases.copy_ca_files(state, self.store.state_dir, destination)
        if node["role"] in {"control", application.ROLE} or monitoring_host:
            # The bundle directory is mode 0700. Group-read permission is required by
            # the non-root PHP and Prometheus processes after start.sh restricts the
            # file to the PHP worker group and grants Prometheus that same group.
            atomic_write(secrets_dir / "metrics-token", self.store.read_secret("metrics-token") + "\n", 0o640)
        if node["role"] in {"control", application.ROLE} or monitoring_host:
            self._write_allowlists(state, destination / "generated" / "allowlists")
        if node["role"] == application.ROLE:
            self._write_edge_proxy_secret(secrets_dir)
        if node["role"] == "control":
            atomic_write(secrets_dir / "valkey.conf", ha.valkey_config(state, node, self.store.read_secret("valkey-password")), 0o640)
            ha.write_files(self.store, self.repo_root, state, node, destination)
            if object_store_enabled(state):
                atomic_write(secrets_dir / "object-store-s3.json", self._object_store_config(state), 0o640)
            if store_module.kind(state) == "distributed":
                atomic_write(destination / "generated" / "object-store" / "Caddyfile", self._object_store_balancer(state), 0o644)
            self._write_edge_proxy_secret(secrets_dir)
            # Always present, so the last application node leaves no stale upstream list behind.
            atomic_write(destination / "generated" / "allowlists" / "application-upstreams.caddy", application.upstreams_config(state), 0o644)
            if application.enabled(state):
                atomic_write(destination / "generated" / "application" / "listeners.conf",
                             application.listeners_config(state, application.listened(load_yaml(destination / "compose.yml")["services"])), 0o644)
        if state["features"]["backups"]["mode"] != "disabled":
            atomic_write(secrets_dir / "restic-password", self.store.read_secret("backup-password") + "\n", 0o600)
        if node["role"] in {"control", "dns", "dns-edge"}:
            self._write_pdns_config(state, node, destination)
        if node["role"] == "control":
            pending = self.store.pending_secret_path("pdns-db-password", node=node["name"])
            if pending.exists():
                atomic_write(
                    secrets_dir / "pdns-db-password.next",
                    pending.read_text(encoding="utf-8"),
                    0o600,
                )
                atomic_write(
                    destination / "reconcile-pdns-password.py",
                    Path(__file__).with_name("pdns_rotation.py").read_text(encoding="utf-8"),
                    0o600,
                )
                atomic_write(
                    destination / "reconcile-pdns-password.sh",
                    self._pdns_reconciliation_script(),
                    0o700,
                )
        if monitoring_host:
            generated = destination / "generated"
            atomic_write(generated / "prometheus-control-targets.yml", self._prometheus_control_targets(state, node), 0o644)
            atomic_write(generated / "prometheus-node-targets.yml", self._prometheus_targets(state, node), 0o644)
            atomic_write(generated / "prometheus-dns-targets.yml", self._prometheus_service_targets(state, "dns", node), 0o644)
            atomic_write(generated / "prometheus-dns-lightning-targets.yml", self._prometheus_dns_lightning_targets(state, node), 0o644)
            atomic_write(generated / "prometheus-edge-targets.yml", self._prometheus_service_targets(state, "edge", node), 0o644)
            atomic_write(generated / "prometheus-vector-targets.yml", self._prometheus_service_targets(state, "vector", node), 0o644)
            atomic_write(generated / "prometheus-probe-targets.yml", self._prometheus_probe_targets(state), 0o644)
            atomic_write(generated / "prometheus-log-targets.yml", self._prometheus_service_targets(state, "logs", node), 0o644)
            atomic_write(generated / "geo-routing-policy.json", json.dumps(self._geo_policy(state), indent=2) + "\n", 0o600)

    def _write_edge_proxy_secret(self, secrets_dir: Path) -> None:
        # nginx includes this file as-is; PHP reads the secret from the same file.
        secret = self.store.read_secret("edge-proxy-secret")
        atomic_write(secrets_dir / "edge-proxy-secret.conf", f'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "{secret}";\n', 0o640)

    def _write_allowlists(self, state: dict[str, Any], directory: Path) -> None:
        """The address lists the gateways and the control plane read, one small file each in one directory that the services mount.

        A list lives in a file and not in a container environment value, because an environment value is fixed when the
        container is created: changing it means recreating the container, while a file in this directory is read again when
        the gateway reloads its configuration (and by the control plane on the next request). Each `.caddy` file holds one
        matcher line that the gateway configuration imports.
        """
        def matcher(*lists: str) -> str:
            return "remote_ip " + " ".join(item for item in lists if item) + "\n"

        management = self._management_networks(state)
        edge4, edge6 = self._edge_allowlist(state), self._edge_allowlist(state, family=6)
        control4, control6 = self._control_allowlist(state), self._control_allowlist(state, family=6)
        log4, log6 = self._all_public_ipv4(state), self._all_public_ipv6(state)
        # An empty management list restricts nothing in the gateway (it matches every address), and means "no restriction" for the control plane.
        atomic_write(directory / "management-networks.caddy", matcher(management or "0.0.0.0/0 ::/0"), 0o644)
        atomic_write(directory / "management-networks.txt", management + "\n", 0o644)
        atomic_write(directory / "log-sources.caddy", matcher(log4, log6), 0o644)
        atomic_write(directory / "telemetry-log-sources.caddy", matcher(edge4, edge6, log4, log6), 0o644)
        applications = [node[field] for node in application.nodes(state) for field in ("public_ipv4", "public_ipv6") if node.get(field)]
        if hub_telemetry.present(state):  # a hub inserts what its edges send
            applications += [node[field] for node in hub_telemetry.hubs(state) for field in ("public_ipv4", "public_ipv6", "private_address") if node.get(field)]
        atomic_write(directory / "clickhouse-sources.caddy", matcher(edge4, edge6, control4, control6, *applications), 0o644)
        directory.chmod(0o755)  # atomic_write keeps a new directory private; the gateway and the web workers run as other users

    def _write_pdns_config(self, state: dict[str, Any], node: dict[str, Any], destination: Path) -> None:
        # The control host's primary has a database; a node has only an API key. With the Lightning Stream distribution the
        # primary stores its zones in LMDB (no database password) and the node reads the copy Lightning Stream keeps up to date;
        # the bundle gets that configuration under the file name Compose mounts.
        control = node["role"] == "control"
        lightning = dns_module.lightning_enabled(state)
        path = destination / ("docker/pdns/primary.conf" if control else "docker/pdns/pdns.conf")
        if not path.exists():
            raise RenderError("PowerDNS configuration was not copied into the bundle")
        source = path
        if lightning:
            source = self.repo_root / ("docker/pdns/primary-lightning.conf" if control else "docker/pdns/pdns-lightning.conf")
        content = source.read_text(encoding="utf-8")
        replacements = {"api-key": self.store.read_secret("pdns-api-key", node=node["name"])}
        if control and not lightning:
            replacements["gpgsql-password"] = self.store.read_secret("pdns-db-password", node=node["name"])
        lines = content.splitlines()
        for setting, value in replacements.items():
            indexes = [index for index, line in enumerate(lines) if line.startswith(f"{setting}=")]
            if len(indexes) != 1:
                raise RenderError(f"PowerDNS configuration must contain exactly one {setting} setting")
            lines[indexes[0]] = f"{setting}={value}"
        atomic_write(path, "\n".join(lines) + "\n", 0o600)

    def _pdns_reconciliation_script(self) -> str:
        return '''#!/usr/bin/env sh
set -eu
umask 077
cd "$(dirname "$0")"
exec python3 ./reconcile-pdns-password.py
'''

    @staticmethod
    def _scrape_address(state: dict[str, Any], monitoring_node: dict[str, Any], node: dict[str, Any]) -> str:
        """Where a scraper reaches a node: the entered monitor address, the private network, else the public address."""
        if node.get("monitor_ipv4"):
            return str(node["monitor_ipv4"])
        # An exporter bound to one address does not listen on the network's address.
        private = network.reach(state, monitoring_node["name"], node["name"]) if node.get("bind_ipv4") in (None, "", "0.0.0.0") else None
        return private or str(node["public_ipv4"])

    def _prometheus_targets(self, state: dict[str, Any], monitoring_node: dict[str, Any]) -> str:
        groups = []
        for node in sorted(state["nodes"].values(), key=lambda item: item["name"]):
            if not node["enabled"]:
                continue
            address = "node-exporter" if node["name"] == monitoring_node["name"] else self._scrape_address(state, monitoring_node, node)
            groups.append(
                {
                    "targets": [f"{address}:9100"],
                    "labels": {
                        "node": node["name"],
                        "role": node["role"],
                        "region": node["region"],
                        "location": node["location"],
                    },
                }
            )
        import yaml

        return yaml.safe_dump(groups, sort_keys=False)

    def _prometheus_control_targets(self, state: dict[str, Any], monitoring_node: dict[str, Any]) -> str:
        """Every control node is a scrape target, so each node of a pair is watched by the other."""
        import yaml

        groups = []
        for control in ha.control_nodes(state):
            if control["name"] == monitoring_node["name"]:
                target = "web:8080"
                labels = {"node": control["name"], "role": "control", "__scheme__": "http"}
            else:
                # Each node answers on its own address under the shared control hostname.
                target = f"{control['public_ipv4']}:443"
                labels = {"node": control["name"], "role": "control", "__scheme__": "https"}
            groups.append({"targets": [target], "labels": labels})
        return yaml.safe_dump(groups, sort_keys=False) if groups else "[]\n"

    def _prometheus_dns_lightning_targets(self, state: dict[str, Any], monitoring_node: dict[str, Any]) -> str:
        """The Lightning Stream metrics of the DNS primary and of every DNS node, or an empty list with the catalog distribution."""
        import yaml

        if not dns_module.lightning_enabled(state):
            return "[]\n"
        groups = []
        for node in sorted(state["nodes"].values(), key=lambda item: item["name"]):
            if not node["enabled"] or node["role"] not in {"control", "dns", "dns-edge"}:
                continue
            same_host = node["name"] == monitoring_node["name"]
            if node["role"] == "control":
                if not same_host:
                    continue
                target, role = "pdns-lightning-primary:8500", "dns-primary"
            else:
                address = "pdns-lightning-node" if same_host else self._scrape_address(state, monitoring_node, node)
                target, role = f"{address}:8500", node["role"]
            groups.append({"targets": [target], "labels": {"node": node["name"], "role": role}})
        return yaml.safe_dump(groups, sort_keys=False) if groups else "[]\n"

    def _prometheus_service_targets(
        self, state: dict[str, Any], service: str, monitoring_node: dict[str, Any]
    ) -> str:
        groups = []
        for node in sorted(state["nodes"].values(), key=lambda item: item["name"]):
            if not node["enabled"]:
                continue
            address = self._scrape_address(state, monitoring_node, node)
            if service == "edge" and node["role"] not in {"edge", "dns-edge"}:
                continue
            if service == "dns" and node["role"] not in {"dns", "dns-edge"}:
                continue
            if service == "vector" and node["role"] not in {"edge", "dns", "dns-edge"} and not (node["role"] == "hub" and hub_telemetry.present(state)):
                continue
            if service == "logs" and state["features"]["logs"]["mode"] != "centralized":
                continue
            if node["name"] == monitoring_node["name"]:
                address = "log-collector" if service == "logs" else "dnsdist" if service == "dns" else "vector" if service == "vector" else address
            groups.append({
                "targets": [f"{address}:{'9105' if service == 'edge' else '8083' if service == 'dns' else '9598' if service == 'vector' else '9599'}"],
                "labels": {"node": node["name"], "role": node["role"]},
            })
        import yaml

        return yaml.safe_dump(groups, sort_keys=False)

    def _prometheus_probe_targets(self, state: dict[str, Any]) -> str:
        """Every PoP and nameserver address is probed from the monitoring host, over IPv4 and IPv6 separately."""
        import yaml

        groups = []
        for node in sorted(state["nodes"].values(), key=lambda item: item["name"]):
            if not node["enabled"] or node["role"] not in {"edge", "dns", "dns-edge"}:
                continue
            for version, address in (("4", node.get("public_ipv4")), ("6", node.get("public_ipv6"))):
                if not address:
                    continue
                host = f"[{address}]" if version == "6" else address
                probes = []
                if node["role"] in {"edge", "dns-edge"}:
                    probes += [("http", f"http://{host}/"), ("tcp", f"{host}:443")]
                if node["role"] in {"dns", "dns-edge"}:
                    probes += [("dns_udp", f"{host}:53"), ("dns_tcp", f"{host}:53")]
                for probe, target in probes:
                    groups.append({
                        "targets": [target],
                        "labels": {"probe": probe, "pop": node["name"], "region": node["region"], "ip_version": version},
                    })
        return yaml.safe_dump(groups, sort_keys=False) if groups else "[]\n"

    def _geo_policy(self, state: dict[str, Any]) -> dict[str, Any]:
        edges = []
        for node in state["nodes"].values():
            if node["role"] not in {"edge", "dns-edge"}:
                continue
            edges.append(
                {
                    "name": node["name"],
                    "region": node["region"],
                    "location": node["location"],
                    "ipv4": node["public_ipv4"],
                    "ipv6": node.get("public_ipv6"),
                    "enabled": node["enabled"],
                    "draining": node["draining"],
                    "failure_threshold": node["health"]["failure_threshold"],
                    "success_threshold": node["health"]["success_threshold"],
                    "stale_after_seconds": node["health"]["stale_after_seconds"],
                }
            )
        return {
            "decision_order": [
                "valid_ecs_client_subnet",
                "resolver_ip_fallback",
                "country_and_asn_policy",
                "health_filtering",
                "preferred_healthy_edge_ip",
            ],
            "selection": "deterministic",
            "address_families": "independent",
            "edges": sorted(edges, key=lambda item: item["name"]),
        }

    def _node_readme(self, state: dict[str, Any], node: dict[str, Any], compose: dict[str, Any]) -> str:
        services = ", ".join(compose.get("services", {}))
        listeners = self._listeners(state, node)
        start_order = self._node_start_order(node, state)
        database_mode = "external PostgreSQL" if self._uses_remote_control_db(node) else "embedded PostgreSQL"
        operator_domain = state["global"]["operator_domain"]
        control_bootstrap = ""
        edge_bootstrap = ""
        vector_buffers = ""
        if "vector" in compose.get("services", {}):
            vector_buffers = """
Vector reserves bounded disk buffers for billing, security, DNS and origin probes.
The security, DNS and origin probe buffers each use the Vector-supported minimum of
268435488 bytes. A config validation alone does not instantiate these buffers;
confirm that the `vector` container is healthy and logs `Vector has started`.
"""
        if node["role"] in {"edge", "dns-edge"}:
            edge_bootstrap = """
## Edge key provisioning

Before `validate.sh` or `start.sh`, use external secret storage to provision a
dedicated bootstrap listener certificate and matching private key at
`/dev/shm/cdnfoundry/edge-runtime.crt` and
`/dev/shm/cdnfoundry/edge-runtime.key`. Provision the stable edge recovery key
as 64 hex characters at `/dev/shm/cdnfoundry/edge-state-encryption.key`.
Both private files must be on tmpfs, owned by UID 10101, and mode `0400`.
Disable host swap. Fleet provisioning installs a host-encrypted systemd credential
and a Docker startup dependency that restore these files after every host boot.
For manual installation, provide an equivalent restore step before Docker starts;
see the Fleet engine operations guide. Do not copy
the node identity key into these paths: that key also identifies control or
DNS services and must remain separate from the serving listener key.

Each cell checks its local `/healthz` after a bounded startup grace period.
If Vector is unavailable at startup, the cell serves using bounded Docker
stdout logs and reports the telemetry fallback in its container log. Restart
the cell after Vector recovers to restore direct syslog delivery. Edge logs
remove query strings from paths and referrers before either output is written.
Response headers use the `X-CDNF-` prefix, including `X-CDNF-Cache`,
`X-CDNF-Origin`, and `X-CDNF-Security-Reason`. Update external probes and log
parsers when rolling out the edge image; its runtime and WAF rules use the same
prefix.
"""
            if node["role"] == "dns-edge":
                edge_bootstrap += """
This combined DNS/edge bundle deliberately excludes `pki/node.key`. Provision
the matching node certificate private key from external secret storage into
`/dev/shm/cdnfoundry/node.key` (UID 10101, mode `0400`) before starting the
DNS API listener. The public certificate remains at `pki/node.crt`.
"""
        if node["role"] == "control":
            control_bootstrap = f"""
## First administrator and public readiness

Before startup, public `A` and optional `AAAA` records for
`control.{operator_domain}`, `edge-control.{operator_domain}`,
`telemetry.{operator_domain}`, and `grafana.{operator_domain}` must point to
this control node. TCP 80, 443, and 8443 must reach their documented listeners.

After `start.sh` succeeds, verify the application and create the bootstrap
administrator. The password is prompted twice and is not stored in shell
history:

```sh
curl --fail https://control.{operator_domain}/api/health
curl --fail https://control.{operator_domain}/api/ready
docker compose --env-file .env.prod exec core php artisan cdnf:admin:create \\
  --name='Operations Administrator' --email='admin@example.com'
```

Then sign in at `https://control.{operator_domain}/admin`. Create the bootstrap
administrator only once; create later users through the authenticated panel.
The public service status page is `https://control.{operator_domain}/health`.
Its first operational snapshot appears after the scheduler's next minute tick;
the page reports an unknown state when that snapshot becomes stale.
"""
        return f"""# CDNFoundry node bundle: {node['name']}

- Role: `{node['role']}`
- Region: `{node['region']}`
- Location: `{node['location']}`
- Release: `{node['release']}`
- Services: {services}
- Control database mode: {database_mode if node['role'] == 'control' else 'not applicable'}

This bundle intentionally contains only files and credentials needed by this node. For DNS roles, `pdns-db` is the node-local PostgreSQL service and `pdns-auth` connects only to `pdns-db`; it never uses the control-plane PostgreSQL service.

## Requirements

Docker Engine, Docker Compose v2, Python 3, accurate system time, CA certificates, and sufficient disk for stateful volumes. Keep the directory mode `0700` and `.env.prod`, private keys, and secret files mode `0600`. Run activation as root. On control nodes, `start.sh` restricts the edge identity CA key to mode `0640`, owner `root`, and numeric group `82` for the PHP worker. On the control node and on DNS nodes it applies the same ownership and mode to the PowerDNS configuration (`docker/pdns/primary.conf` or `docker/pdns/pdns.conf`); the generated PowerDNS service receives group `82`. Other users must not read these credentials. Pending password rotations include a Python implementation invoked by `sudo ./reconcile-pdns-password.sh`; preserve its pending file and retry after an interruption before committing Fleet state.

## Validate and start

If this bundle contains `reconcile-pdns-password.sh`, a PowerDNS database password rotation is pending. Run that script on this control host before committing the rotation on the control plane. Normal rerenders do not rotate credentials.

Run on **{node['name']}**:

```sh
cd /opt/cdnfoundry
./validate.sh
./start.sh
docker compose --env-file .env.prod ps
```

`start.sh` activates only this bundle's configured role profiles. A combined
DNS/edge node without an edge UUID starts authoritative DNS but does not start
the edge profile. After the host operator sets its edge UUID and one-time token
in `.env.prod`, the same script reads the current Compose environment and
activates both profiles. No script edit or rerender is required.

For a planned stop, use `./stop.sh`. The bundle uses Compose profiles, so a
plain `docker compose down` selects no profiled services and does nothing.
`stop.sh` activates every profile and preserves all named volumes. Never add
`-v` or `--volumes`.

{control_bootstrap}{edge_bootstrap}{vector_buffers}

## Listeners

{listeners}

Restrict management, metrics, logging, database, and DNS API ports to their exact trusted source addresses. Databases must never be publicly reachable.

## Health checks

```sh
docker compose --env-file .env.prod ps
docker compose --env-file .env.prod logs --since 10m --no-color
```

## Upgrade and rollback

Update the bundle files in place (never rename the directory away from running containers), run `./validate.sh`, pull images, then use `./start.sh`. If validation or startup fails, restore the `.previous` bundle and rerun `./start.sh`. Never use `docker compose down -v` and never delete PostgreSQL, Valkey, ClickHouse, Loki, Prometheus, Grafana, edge-agent-state, cache, or MMDB volumes. The edge-runtime-memory volume is tmpfs; restore it from the encrypted snapshot with the external recovery key.

## Cleanup

After successful validation and the retention period, securely remove obsolete transferred archives. Do not remove the active directory, `.previous` rollback bundle, state volumes, or protected recovery copies.
"""

    def _listeners(self, state: dict[str, Any], node: dict[str, Any]) -> str:
        rows = ["| Listener | Exposure |", "| --- | --- |"]
        role = node["role"]
        if role in {"dns", "dns-edge"}:
            rows.append("| UDP/TCP 53 | Public authoritative DNS through DNSdist |")
        if role in {"edge", "dns-edge"}:
            rows.append("| TCP 80/443 | Public customer traffic on configured service addresses |")
        if node["name"] in {n["name"] for n in cache_tier.hosts(state)}:
            rows.append(f"| TCP {cache_tier.port(1)} to {cache_tier.port(8)} | Other edge hosts only: the regional cache tier, mutual TLS; the firewall admits edge addresses |")
        if role == "control":
            rows.append("| TCP 80/443 | Public operator UI/API |")
            rows.append("| TCP 8443 | Edge nodes only |")
            if not dns_module.lightning_enabled(state):
                rows.append("| TCP/UDP 5300 | DNS node addresses only (TSIG-signed zone transfers from the hidden primary) |")
        if role == "usage":
            rows.append("| TCP 5432 | Control nodes only: TLS and a password; the firewall admits fleet addresses |")
        if role == store_module.STORE_ROLE:
            rows.append("| TCP 8333, 8888, 9333, 8080 and the gRPC ports 18888, 19333, 18080 | Other object-store nodes and the control nodes only: the firewall admits fleet addresses; the S3 port speaks TLS |")
        if role == "hub":
            rows.append(f"| TCP {HUB_PORT} | Edge hosts only: mutual TLS with an edge identity certificate; the firewall admits fleet addresses |")
        if role == "clickhouse":
            rows.append("| TCP 8123, 9000, 9009, 9363 | Cluster members, the hosts that read or write telemetry, and monitoring only, on the private address |")
        if role == "clickhouse-keeper":
            rows.append("| TCP 9181, 9234, 9363 | Cluster members and monitoring only, on the private address |")
        rows.append("| TCP 9100 | Monitoring host/private monitoring network only |")
        return "\n".join(rows)

    def _hub_list(self, state: dict[str, Any], node: dict[str, Any]) -> str:
        """The hubs an edge host tries before the control region, by the address this host reaches each at."""
        entries = []
        for hub in network.hubs_for(state, node):
            host = network.reach(state, node["name"], hub["name"]) or hub["public_ipv4"]
            entries.append(f"{hub['extra_env']['EDGE_ID']}=https://{host}:{HUB_PORT}")
        return ",".join(entries)

    @staticmethod
    def _stop_script() -> str:
        return """#!/usr/bin/env sh
set -eu
docker compose --env-file .env.prod --profile '*' stop
docker compose --env-file .env.prod --profile '*' ps
"""

    def _node_start_order(self, node: dict[str, Any], state: dict[str, Any]) -> str:
        if node["role"] == "control":
            dependencies = "redis" if self._uses_remote_control_db(node) else "control-db redis"
            if database_cluster.active(state):
                # The router is ready once a primary answers, which may be on the standby.
                dependencies = "etcd database-member control-db redis"
            if database_cluster.pooled(state):
                dependencies += " db-pooler"
            # On a new volume the image first runs a temporary server that listens on its socket only, so the
            # container can report healthy before the real server accepts the connections the migration makes.
            ready = (
                ""
                if self._uses_remote_control_db(node)
                else "docker compose --env-file .env.prod exec -T control-db sh -c "
                "'i=0; until pg_isready -q -h 127.0.0.1 -U cdnf -d cdnf; do i=$((i+1)); [ \"$i\" -lt 60 ] || exit 1; sleep 2; done'\n"
            )
            return (
                f"docker compose --env-file .env.prod up -d --wait --wait-timeout 180 {dependencies}\n"
                f"{ready}"
                "docker compose --env-file .env.prod --profile tools run --rm migrate\n"
                "docker compose --env-file .env.prod up -d --wait --wait-timeout 180 pdns-db\n"
                "docker compose --env-file .env.prod exec -T pdns-db "
                "sh /usr/local/bin/ensure-pdns-runtime.sh\n"
                "docker compose --env-file .env.prod --profile tools run --rm pdns-migrate"
            )
        if node["role"] in {"dns", "dns-edge"}:
            return "# A DNS node keeps no database; its SQLite store is created on first start."
        return "# No database migration is required for this role."

    def _validate_script(self, node: dict[str, Any], compose: dict[str, Any]) -> str:
        identity_key_validation = ""
        pdns_validation = ""
        edge_key_validation = ""
        if node["role"] in {"edge", "dns-edge"}:
            edge_key_validation = """test ! -e pki/node.key
for key_path in /dev/shm/cdnfoundry/edge-runtime.key /dev/shm/cdnfoundry/edge-state-encryption.key; do
    test -f "$key_path"
    test "$(stat -f -c '%T' "$key_path")" = tmpfs
    test "$(stat -c '%a:%u' "$key_path")" = 400:10101
done
test "$(wc -l < /proc/swaps)" -le 1
test -f /dev/shm/cdnfoundry/edge-runtime.crt
test "$(wc -c < /dev/shm/cdnfoundry/edge-state-encryption.key)" -ge 64
test "$(wc -c < /dev/shm/cdnfoundry/edge-state-encryption.key)" -le 65
certificate_public="$(openssl x509 -in /dev/shm/cdnfoundry/edge-runtime.crt -pubkey -noout | openssl pkey -pubin -outform DER | sha256sum)"
private_public="$(openssl pkey -in /dev/shm/cdnfoundry/edge-runtime.key -pubout -outform DER | sha256sum)"
test "$certificate_public" = "$private_public"
"""
            if node["role"] == "dns-edge":
                edge_key_validation += """test -f /dev/shm/cdnfoundry/node.key
test "$(stat -f -c '%T' /dev/shm/cdnfoundry/node.key)" = tmpfs
test "$(stat -c '%a:%u' /dev/shm/cdnfoundry/node.key)" = 400:10101
dns_certificate_public="$(openssl x509 -in pki/node.crt -pubkey -noout | openssl pkey -pubin -outform DER | sha256sum)"
dns_private_public="$(openssl pkey -in /dev/shm/cdnfoundry/node.key -pubout -outform DER | sha256sum)"
test "$dns_certificate_public" = "$dns_private_public"
"""
        if node["role"] in {"control", "dns", "dns-edge"}:
            pdns_config = "docker/pdns/primary.conf" if node["role"] == "control" else "docker/pdns/pdns.conf"
            pdns_validation = f"""pdns_mode="$(stat -c '%a' {pdns_config})"
case "$pdns_mode" in
    600) ;;
    640) test "$(stat -c '%u:%g' {pdns_config})" = "0:82" ;;
    *) echo "PowerDNS credentials must be transfer-safe mode 600 or activated as root:82 mode 640; rerun start.sh as root." >&2; exit 1 ;;
esac
"""
        if node["role"] in {"control", application.ROLE}:
            identity_key_validation = """for identity_key in pki/edge-identity-ca.key pki/edge-identity-next-ca.key; do
    [ -e "$identity_key" ] || [ "$identity_key" = pki/edge-identity-ca.key ] || continue
    case "$(stat -c '%a' "$identity_key")" in
        600) ;;
        640) test "$(stat -c '%u:%g' "$identity_key")" = "0:82" ;;
        *) echo "$identity_key must be transfer-safe mode 600 or activated as root:82 mode 640." >&2; exit 1 ;;
    esac
done
"""
        caddy_validation = ""
        metrics_validation = ""
        if "prometheus" in compose.get("services", {}) or "core" in compose.get("services", {}):
            metrics_validation = """test "$(stat -c '%a' secrets/metrics-token)" = "640"
test "$(stat -c '%u:%g' secrets/metrics-token)" = "0:82"
"""
        caddy_configs = {
            "caddy": "/etc/caddy/Caddyfile",
            "telemetry-gateway": "/etc/caddy/Caddyfile",
        }
        for service, config in caddy_configs.items():
            if service in compose.get("services", {}):
                caddy_validation += (
                    f"docker compose --env-file .env.prod run --rm --no-deps {service} "
                    f"caddy adapt --adapter caddyfile --config {config} >/dev/null\n"
                )
        node_key_validation = "test \"$(stat -c '%a' pki/node.key)\" = 600\n" if node["role"] not in {"edge", "dns-edge"} else ""
        return f"""#!/usr/bin/env sh
set -eu
umask 077
test "$(stat -c '%a' .env.prod)" = 600
{node_key_validation}
{identity_key_validation}{metrics_validation}{pdns_validation}{edge_key_validation}docker compose --env-file .env.prod config --quiet
images="$(docker compose --env-file .env.prod --profile '*' config --images)"
printf '%s\n' "$images" | while IFS= read -r image; do
    case "$image" in
        *@sha256:*) digest="${{image##*@sha256:}}" ;;
        sha256:*) digest="${{image#sha256:}}" ;;
        *)
            echo "Mutable bundle image rejected. Set CDNF_*_IMAGE in node extra_env from the verified release manifest and render again." >&2
            exit 1
            ;;
    esac
    printf '%s' "$digest" | grep -Eq '^[0-9a-f]{{64}}$' || {{ echo "Invalid image digest in bundle." >&2; exit 1; }}
done
{caddy_validation}
openssl verify -CAfile pki/edge-server-ca.crt pki/node.crt
"""

    def _start_profiles(self, state: dict[str, Any], node: dict[str, Any]) -> str:
        profiles: list[str] = []
        if node["role"] == "control":
            profiles.append("control")
            if application.enabled(state):
                profiles.append("application-listeners")
        if node["role"] == application.ROLE:
            profiles.append("application")
        if octane.enabled(node):
            profiles.append(octane.PROFILE)
        profiles += sorted(database_cluster.profiles(state, node) | database_recovery.profiles(state, node))
        if node["role"] in {"dns", "dns-edge"}:
            profiles.append("dns")
        if node["role"] == "usage":
            profiles.append("usage")
        if node["role"] == "hub":
            profiles.append("hub")
        if clickhouse_cluster.enabled(state):
            if node["role"] == clickhouse_cluster.ROLE and node["name"] in clickhouse_cluster.servers(state):
                profiles.append(clickhouse_cluster.NODE_PROFILE)
            if node["name"] in clickhouse_cluster.keeper_nodes(state):
                profiles.append(clickhouse_cluster.KEEPER_PROFILE)
            if node["role"] != "hub" and node["name"] in clickhouse_cluster.client_nodes(state, monitoring_cluster.monitoring_host(state)):
                profiles.append(clickhouse_render.ROUTER_PROFILE)
        if dns_module.lightning_enabled(state) and node["role"] == "control":
            profiles.append("dns-lightning-primary")
        if dns_module.lightning_enabled(state) and node["role"] in {"dns", "dns-edge"}:
            profiles.append("dns-lightning-node")
        if dns_module.agent_runs(state, node):
            profiles.append("dns-agent")
        if node["role"] == "control" and object_store_enabled(state):
            profiles.append("object-store")
        if node["role"] == "control" and store_module.kind(state) == "distributed":
            profiles.append("object-store-balancer")
        if node["role"] == store_module.STORE_ROLE:
            profiles.append("object-store-node")
        if self._is_monitoring_host(state, node) or ha.is_watcher(state, node):
            profiles.append("telemetry")
        if state["features"]["logs"]["mode"] == "centralized":
            profiles.append("logs")
        if monitoring_cluster.duties(state, node["name"]):
            profiles.append(monitoring_cluster.PROFILE)
        if self._upload_scanner_enabled(state, node):
            profiles.append("upload-scanner")
        if packet_filter.settings_for(state, node):
            profiles.append("packet-filter")
        return " ".join(f"--profile {profile}" for profile in profiles)

    def _upload_scanner_enabled(self, state: dict[str, Any], node: dict[str, Any]) -> bool:
        return node["role"] in {"edge", "dns-edge"} and state["features"].get("upload_scanner", {}).get("mode") == "enabled"

    def _origin_probe_enabled(self, state: dict[str, Any], node: dict[str, Any]) -> bool:
        return (self.origin_probe_allowed and node["role"] in {"edge", "dns-edge"}
                and state["features"].get("origin_probe", {}).get("mode") == "enabled")

    def _start_script(self, state: dict[str, Any], node: dict[str, Any]) -> str:
        standby_script = ha.start_script(state, node)
        if standby_script is not None:
            return standby_script
        migration = self._node_start_order(node, state)
        if database_cluster.active(state) and database_cluster.holds_data(node):
            # A restart of the primary is a planned switchover to the synchronous standby, not a failover.
            migration = f"{DATABASE_HANDOVER}{migration}"
        if self._is_monitoring_host(state, node):
            # The telemetry schema is migrated the same way as the databases: explicitly, once per version.
            clickhouse_migration = (
                "docker compose --env-file .env.prod --profile telemetry up -d --wait --wait-timeout 300 clickhouse\n"
                "docker compose --env-file .env.prod --profile telemetry --profile tools run --rm clickhouse-migrate"
            )
            if clickhouse_cluster.enabled(state) and node["name"] not in clickhouse_cluster.servers(state):
                # Its server moved to other hosts; the schema is still migrated from here, once they answer.
                clickhouse_migration = "docker compose --env-file .env.prod --profile telemetry --profile tools run --rm --no-deps clickhouse-migrate"
            migration = clickhouse_migration if migration.startswith("#") else f"{migration}\n{clickhouse_migration}"
        profiles = self._start_profiles(state, node)
        activation = (
            f"""docker compose --env-file .env.prod {profiles} up -d
# Compose --wait fails on services whose healthcheck is explicitly disabled
# (for example Loki, whose image has no probe binary). Start every service,
# then wait only for services that define an active healthcheck. An existing
# unhealthy container gets the same bounded recovery window as a new one.
healthy_services="$(docker compose --env-file .env.prod {profiles} config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
print(" ".join(sorted(
    name for name, service in services.items()
    if (service.get("healthcheck") or {{}}).get("test") and not (service.get("healthcheck") or {{}}).get("disable")
)))
')"
if [ -n "$healthy_services" ]; then
    python3 - "$healthy_services" {profiles} <<'PY'
{HEALTH_WAIT_PY}PY
fi"""
            if profiles
            else ":"
        )
        enrollment_validation = ""
        origin_probe_activation = ""
        if node["role"] in {"edge", "dns-edge"}:
            origin_probe_activation = ORIGIN_PROBE_ACTIVATION
            enrollment_validation = """# Resolve the host's current enrollment through Compose; never source env files.
edge_identity_state="$(python3 -c '
import json, subprocess, sys, uuid
try:
    result = subprocess.run(["docker", "compose", "--env-file", ".env.prod", "--profile", "edge", "config", "--format", "json"],
                            check=True, capture_output=True, text=True, timeout=30)
    value = str(json.loads(result.stdout)["services"]["edge-agent"]["environment"].get("EDGE_ID", "")).strip()
    if value:
        uuid.UUID(value)
except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
    sys.exit("Cannot read a valid EDGE_ID from Compose configuration; correct .env.prod before activation.")
print("configured" if value else "pending")
')"
"""
            activation = """if [ "$edge_identity_state" = "configured" ]; then
    """ + f"docker compose --env-file .env.prod {profiles+' ' if profiles else ''}--profile edge up -d --wait --wait-timeout 300" + """
else
    echo "Edge enrollment is pending; set EDGE_ID and its one-time bootstrap token in .env.prod, then rerun start.sh."
    """ + activation + """
fi"""
        key_permissions = ""
        if node["role"] in {"dns", "dns-edge"}:
            key_permissions = """if [ "$(id -u)" != "0" ]; then
    echo "DNS activation must run as root to restrict PowerDNS credentials to their container reader group." >&2
    exit 1
fi
chown 0:82 docker/pdns/pdns.conf
chmod 0640 docker/pdns/pdns.conf
"""
        if node["role"] == "control":
            key_permissions = """if [ "$(id -u)" != "0" ]; then
    echo "Control activation must run as root so the edge identity CA key and the PowerDNS credentials can be restricted to their container reader groups." >&2
    exit 1
fi
chown 0:82 pki/edge-identity-ca.key docker/pdns/primary.conf
chmod 0640 pki/edge-identity-ca.key docker/pdns/primary.conf
if [ -e pki/edge-identity-next-ca.key ]; then
    chown 0:82 pki/edge-identity-next-ca.key
    chmod 0640 pki/edge-identity-next-ca.key
fi
"""
        if node["role"] == application.ROLE:
            key_permissions = """if [ "$(id -u)" != "0" ]; then
    echo "Application activation must run as root so the edge identity CA key can be restricted to its container reader group." >&2
    exit 1
fi
chown 0:82 pki/edge-identity-ca.key secrets/metrics-token secrets/edge-proxy-secret.conf
chmod 0640 pki/edge-identity-ca.key secrets/metrics-token secrets/edge-proxy-secret.conf
if [ -e pki/edge-identity-next-ca.key ]; then
    chown 0:82 pki/edge-identity-next-ca.key
    chmod 0640 pki/edge-identity-next-ca.key
fi
"""
            if state['features']['backups']['mode'] != 'disabled':
                key_permissions += """chown 0:82 secrets/restic-password
chmod 0640 secrets/restic-password
"""
        if self._is_monitoring_host(state, node) or node["role"] == "control" or monitoring_cluster.duties(state, node["name"]):
            key_permissions += """if [ "$(id -u)" != "0" ]; then
    echo "Monitoring activation must run as root so the metrics token remains restricted and readable by its consumers." >&2
    exit 1
fi
chown 0:82 secrets/metrics-token
chmod 0640 secrets/metrics-token
"""
        if monitoring_cluster.enabled(state):
            # The second address Alertmanager notifies, readable by the group Alertmanager joins.
            key_permissions += """if [ -f secrets/alert-fallback-url ]; then
    chown 0:82 secrets/alert-fallback-url
    chmod 0640 secrets/alert-fallback-url
fi
"""
        if node["role"] == "control":
            key_permissions += ha.permissions_snippet(state, node)
            key_permissions += """chown 0:1000 secrets/valkey.conf
chmod 0640 secrets/valkey.conf
chown 0:82 secrets/edge-proxy-secret.conf
chmod 0640 secrets/edge-proxy-secret.conf
"""
            if object_store_enabled(state):
                key_permissions += """chown 0:1000 secrets/object-store-s3.json
chmod 0640 secrets/object-store-s3.json
"""
            if state['features']['backups']['mode'] != 'disabled':
                key_permissions += """chown 0:82 secrets/restic-password
chmod 0640 secrets/restic-password
"""
        if database_cluster.pooled(state) and node["role"] in {"control", application.ROLE}:
            key_permissions += f"""chown {database_cluster.POSTGRES_UID}:{database_cluster.POSTGRES_UID} secrets/pgbouncer-users.txt
chmod 0400 secrets/pgbouncer-users.txt
"""
        if node["role"] == store_module.STORE_ROLE:
            key_permissions += """chown 0:1000 secrets/object-store-s3.json secrets/object-store-tls.key secrets/object-store-tls.crt
chmod 0640 secrets/object-store-s3.json secrets/object-store-tls.key
chmod 0644 secrets/object-store-tls.crt
"""
        dns_preparation = shlex.join(['./prepare-dns.sh', node['role'], node.get('bind_ipv4') or '0.0.0.0', node.get('bind_ipv6') or '']) if node['role'] in {'dns', 'dns-edge'} else ''
        return f"""#!/usr/bin/env sh
set -eu
{key_permissions}
# Restore read/traverse access for non-secret bind-mounted configuration in case
# transfer or extraction narrowed its permissions. Private material under pki/
# and secrets/, and the credential-bearing pdns.conf, are handled above.
for runtime_path in docker generated; do
    if [ -e "$runtime_path" ]; then
        find "$runtime_path" -type d -exec chmod a+rx {{}} +
        find "$runtime_path" -type f ! -path 'docker/pdns/pdns.conf' ! -path 'docker/pdns/primary.conf' -exec chmod a+r {{}} +
    fi
done
./validate.sh
{dns_preparation}
./firewall.sh
{enrollment_validation}{migration}
{octane.start_script(node, profiles)}{activation}{octane.stop_script(node)}
{origin_probe_activation}
# The log collector follows containers by ID. A container Compose recreated, or a one-shot that ran and was removed, leaves an ID it keeps
# asking Docker about, so it reports delivery errors until it restarts. Restart it after activation when it runs on this node.
if docker compose --env-file .env.prod ps --status running --services 2>/dev/null | grep -qx log-collector; then
    docker compose --env-file .env.prod restart log-collector
fi
docker compose --env-file .env.prod ps
"""

    def _render_fleet_files(self, state: dict[str, Any]) -> None:
        if self.dry_run:
            return
        self.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lines = ["# CDNFoundry fleet startup order", ""]
        order = self.start_order(state)
        for index, group in enumerate(order, 1):
            lines.append(f"## {index}. {group['label']}")
            lines.append("")
            lines.append(", ".join(group["nodes"]) or "None configured")
            lines.append("")
        lines.extend(
            [
                "Validate each node bundle before startup. Start stateful databases and migrations before dependent services. Existing DNS and HTTP serving nodes keep their last valid state when the control plane is unavailable.",
                "",
            ]
        )
        atomic_write(self.output_dir / "STARTUP-ORDER.md", "\n".join(lines), 0o600)

    @staticmethod
    def start_order(state: dict[str, Any]) -> list[dict[str, Any]]:
        enabled = [node for node in state["nodes"].values() if node["enabled"]]
        groups = [
            {"label": "Dedicated monitoring data services", "nodes": [n["name"] for n in enabled if n["role"] == "monitoring"]},
            {"label": "Dedicated usage database", "nodes": [n["name"] for n in enabled if n["role"] == "usage"]},
            {"label": "Control-plane database, Valkey, migrations, and control services", "nodes": [n["name"] for n in enabled if n["role"] == "control"]},
            {"label": "Authoritative DNS: PowerDNS secondary and DNSdist", "nodes": [n["name"] for n in enabled if n["role"] in {"dns", "dns-edge"}]},
            {"label": "Edge runtime and gateways", "nodes": [n["name"] for n in enabled if n["role"] in {"edge", "dns-edge"}]},
            {"label": "Monitoring exporters and centralized log collectors", "nodes": [n["name"] for n in enabled]},
        ]
        return groups
