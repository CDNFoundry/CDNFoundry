from __future__ import annotations

import argparse
import copy
import re
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import control_cli, design_cli, octane, rollout
from .rollout import ROLLOUT_MODES
from .vault import Vault, VaultError
from .common import FleetError, StateError, ValidationError, load_json, utc_now
from .database_cluster import MEMBERS as DATABASE_MEMBERS
from .databases import TARGETS as DATABASE_TARGETS
from .render import Renderer
from .monitoring_cluster import SERVICES as MONITORING_SERVICES
from .state import (
    BACKUP_MODES,
    ORIGIN_PROBE_MODES,
    DNS_DISTRIBUTION_MODES,
    OBJECT_STORE_MODES,
    UPLOAD_SCANNER_MODES,
    GLOBAL_SECRET_NAMES,
    OPTIONAL_GLOBAL_SECRET_NAMES,
    LOG_MODES,
    MONITORING_MODES,
    NODE_SECRET_NAMES,
    NULLABLE_NODE_ADDRESSES,
    FleetState,
    ROLES,
)

DEFAULT_VAULT = Path.home() / ".config" / "cdnfoundry-fleet" / "fleet.db"
PASSPHRASE_ENV = "CDNF_FLEET_PASSPHRASE"
PASSPHRASE_FILE_ENV = "CDNF_FLEET_PASSPHRASE_FILE"

ENGINE_COMMANDS = {"test-connection", "ssh-defaults", "dns-names", "management-tls", "deploy", "set-release", "public-key", "node-ssh", "trust-release-key", "bootstrap", "upgrade", "rollout", "updates", "apply-config", "reconcile-origin-probe", "rollback", "recover", "security", "backup-now", "backup-list", "restore", "move-control-database", "vault-backup", "inventory", "watch", "management-networks", "patches", "object-store", "node", "topology", "packet-filter", "host-network", "database", "database-recovery", "monitoring", "clickhouse", "network"}
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_VALIDATION = 3
EXIT_STATE = 4
EXIT_RENDER = 5
EXIT_EXTERNAL = 6
EXIT_FINDINGS = 7

SETUP_GLOBAL_FIELDS = {"operator_domain", "platform_domain", "release", "acme_email", "management_networks", "ipv6"}
SETUP_TOP_LEVEL_FIELDS = {"preset", "global", "nodes", "features"} | SETUP_GLOBAL_FIELDS
SETUP_FEATURE_FIELDS = {
    "monitoring": {"mode", "host"},
    "logs": {"mode", "host", "endpoint"},
    "backups": {"mode", "repository", "region"},
    "origin_probe": {"mode"},
    "upload_scanner": {"mode"},
    "object_store": {"mode", "endpoint", "bucket", "region", "path_style"},
    "dns_distribution": {"mode", "packet_cache_entries", "packet_cache_max_ttl"},
    "databases": {"control", "usage"},
}
SETUP_DATABASE_FIELDS = {"mode", "host", "port", "database", "username", "sslmode", "ca_file"}
SETUP_NODE_FIELDS = {
    "name", "role", "region", "location", "pop", "provider", "hostname", "public_ipv4", "public_ipv6",
    "bind_ipv4", "bind_ipv6", "monitor_ipv4", "monitor_ipv6", "log_ipv4", "log_ipv6", "private_address", "database_member", "application_server", "release", "extra_env",
    "enabled", "draining", "health",
}


def _reject_unknown_fields(value: dict[str, Any], allowed: set[str], context: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValidationError(f"Unknown {context} field(s): {', '.join(unknown)}")


def _validate_setup_config(config: dict[str, Any]) -> None:
    _reject_unknown_fields(config, SETUP_TOP_LEVEL_FIELDS, "setup config")
    global_config = config.get("global", {key: config[key] for key in SETUP_GLOBAL_FIELDS if key in config})
    if not isinstance(global_config, dict):
        raise ValidationError("setup config field 'global' must be an object")
    _reject_unknown_fields(global_config, SETUP_GLOBAL_FIELDS, "global config")
    features = config.get("features", {})
    if not isinstance(features, dict):
        raise ValidationError("setup config field 'features' must be an object")
    _reject_unknown_fields(features, set(SETUP_FEATURE_FIELDS), "feature config")
    for name, feature in features.items():
        if not isinstance(feature, dict):
            raise ValidationError(f"setup feature '{name}' must be an object")
        _reject_unknown_fields(feature, SETUP_FEATURE_FIELDS[name], f"{name} feature")
        if name == "databases":
            for target, entry in feature.items():
                if not isinstance(entry, dict):
                    raise ValidationError(f"setup databases '{target}' must be an object")
                _reject_unknown_fields(entry, SETUP_DATABASE_FIELDS, f"{target} database")
    nodes = config.get("nodes", [])
    if not isinstance(nodes, list):
        raise ValidationError("setup config field 'nodes' must be a list")
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            raise ValidationError(f"setup node at index {index} must be an object")
        _reject_unknown_fields(node, SETUP_NODE_FIELDS, f"node {index}")


def _common_parser(*, suppressed_defaults: bool) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    default = argparse.SUPPRESS if suppressed_defaults else None
    common.add_argument(
        "--vault",
        default=default if suppressed_defaults else str(DEFAULT_VAULT),
        help="encrypted SQLite fleet state (default: %(default)s)" if not suppressed_defaults else argparse.SUPPRESS,
    )
    common.add_argument(
        "--state-dir",
        default=default,
        help="unencrypted state directory for development and tests only; replaces the vault" if not suppressed_defaults else argparse.SUPPRESS,
    )
    common.add_argument(
        "--output-dir",
        default=default if suppressed_defaults else str(DEFAULT_VAULT.parent / "bundles"),
        help="Directory for the rendered host bundles",
    )
    common.add_argument(
        "--repo-root",
        default=default if suppressed_defaults else str(Path(__file__).resolve().parents[2]),
        help="Repository checkout that holds the Compose files",
    )
    common.add_argument("--config", default=default, help="Fleet configuration file to read")
    common.add_argument("--non-interactive", action="store_true", default=default if suppressed_defaults else False, help="Never prompt; fail when an answer is missing")
    common.add_argument("--dry-run", action="store_true", default=default if suppressed_defaults else False, help="Show what would change and change nothing")
    common.add_argument("--yes", action="store_true", default=default if suppressed_defaults else False, help="Answer yes to confirmations")
    return common


def parser() -> argparse.ArgumentParser:
    root_common = _common_parser(suppressed_defaults=False)
    command_common = _common_parser(suppressed_defaults=True)
    root = argparse.ArgumentParser(prog="cdnfoundry-fleet", parents=[root_common])
    sub = root.add_subparsers(dest="command", required=True)

    setup = sub.add_parser(
        "setup",
        parents=[command_common],
        help="interactive or config-driven full fleet setup, validation, and rendering",
    )
    setup.add_argument("--operator-domain", help="Domain for the control panel and API, for example ops.example.com")
    setup.add_argument("--platform-domain", help="Domain that holds the platform nameserver names")
    setup.add_argument("--release", help="Release manifest version to deploy to this node")
    setup.add_argument("--acme-email", help="Contact address for the certificate authority account")
    setup.add_argument("--dual-stack", action="store_true", help="Plan IPv4 and IPv6 on every node")
    setup.add_argument(
        "--preset",
        choices=("control-only", "control-monitoring", "dedicated-monitoring", "custom"),
        help="Starting layout for the fleet",
    )
    setup.add_argument("--control-name", default="control-1", help="Name of the first control node")
    setup.add_argument("--control-hostname", help="Public host name of the first control node")
    setup.add_argument("--control-ipv4", help="Public IPv4 address of the first control node")
    setup.add_argument("--control-region", default="global", help="Region label of the first control node")
    setup.add_argument("--control-location", default="primary", help="Location label of the first control node")
    setup.add_argument("--no-render", action="store_true", help="Save the plan without rendering the host bundles")

    init = sub.add_parser("init", parents=[command_common], help="Create the fleet state and nothing else")
    init.add_argument("--operator-domain", help="Domain for the control panel and API, for example ops.example.com")
    init.add_argument("--platform-domain", help="Domain that holds the platform nameserver names")
    init.add_argument("--release", help="Release manifest version to deploy to this node")
    init.add_argument("--acme-email", default="", help="Contact address for the certificate authority account")
    init.add_argument("--dual-stack", action="store_true", help="Plan IPv4 and IPv6 on every node")

    add = sub.add_parser("add-node", parents=[command_common], help="Add a host to the plan")
    _node_arguments(add, require_name=True)

    update = sub.add_parser("update-node", parents=[command_common], help="Change a host in the plan")
    update.add_argument("--node", required=True, help="Node name")
    _node_arguments(update, require_name=False, optional=True, include_node=False)

    edge_registration = sub.add_parser(
        "configure-edge-registration",
        parents=[command_common],
        help="store a control-plane-created edge UUID and one-time bootstrap token",
    )
    edge_registration.add_argument("--node", required=True, help="Node name")
    edge_registration.add_argument("--edge-id", required=True, help="Edge identifier shown in the admin panel")
    token_source = edge_registration.add_mutually_exclusive_group(required=True)
    token_source.add_argument("--bootstrap-token-file", help="File that holds the one-time enrollment token")
    token_source.add_argument("--bootstrap-token-stdin", action="store_true", help="Read the one-time enrollment token from standard input")

    clear_edge_token = sub.add_parser(
        "clear-edge-bootstrap-token",
        parents=[command_common],
        help="remove the one-time bootstrap token after successful mTLS enrollment",
    )
    clear_edge_token.add_argument("--node", required=True, help="Node name")

    set_secret = sub.add_parser(
        "set-secret",
        parents=[command_common],
        help="replace a supported secret from a protected file without exposing it in argv",
    )
    set_secret.add_argument("--secret", required=True, help="Name of the secret")
    set_secret.add_argument("--node", help="Node name")
    set_secret.add_argument("--from-file", required=True, help="Read the secret value from this file")

    remove = sub.add_parser("remove-node", parents=[command_common], help="Remove a host from the plan; it does not stop or clean the host")
    remove.add_argument("--node", required=True, help="Node name")

    sub.add_parser("list-nodes", parents=[command_common], help="List the hosts in the plan")
    status = sub.add_parser("status", parents=[command_common], help="Show the fleet and the state of each feature")
    status.add_argument("--json", action="store_true", help="Print the result as JSON")
    doctor = sub.add_parser("doctor", parents=[command_common], help="Check the repository and the local tools")
    doctor.add_argument("--json", action="store_true", help="Print the result as JSON")

    mon = sub.add_parser("configure-monitoring", parents=[command_common], help="Set up monitoring")
    mon.add_argument("--mode", choices=sorted(MONITORING_MODES), required=True, help="How the feature is set up")
    mon.add_argument("--host", help="Host name or address")

    logs = sub.add_parser("configure-logs", parents=[command_common], help="Set up central logs")
    logs.add_argument("--mode", choices=sorted(LOG_MODES), required=True, help="How the feature is set up")
    logs.add_argument("--host", help="Host name or address")
    logs.add_argument("--endpoint", help="Endpoint URL")

    backups = sub.add_parser("configure-backups", parents=[command_common], help="Set up backup settings")
    backups.add_argument("--mode", choices=sorted(BACKUP_MODES), required=True, help="How the feature is set up")
    backups.add_argument("--repository", help="Backup repository location")
    backups.add_argument("--region", default="us-east-1", help="Region label")

    database = sub.add_parser(
        "configure-database", parents=[command_common],
        help="Choose where the control database or the usage database runs: in the fleet, or on a PostgreSQL server you operate",
    )
    database.add_argument("--target", choices=sorted(DATABASE_TARGETS), required=True, help="control or usage")
    database.add_argument("--mode", required=True, help="control: embedded or remote. usage: auto, colocated, node or remote")
    database.add_argument("--host", help="Remote server host name or address")
    database.add_argument("--port", type=int, help="Remote server port (default 5432)")
    database.add_argument("--database", help="Remote database name")
    database.add_argument("--username", help="Remote database user")
    database.add_argument("--sslmode", help="verify-full (default) or verify-ca")
    database.add_argument("--ca-file", help="PEM file with the CA certificates that sign the server certificate; without it the system roots are used")
    database.add_argument("--clear-ca", action="store_true", help="Stop using a stored CA file and use the system roots")

    probe = sub.add_parser("configure-origin-probe", parents=[command_common], help="Run the origin health-check worker on every edge host")
    probe.add_argument("--mode", choices=sorted(ORIGIN_PROBE_MODES), required=True, help="enabled starts one worker container beside each edge agent; disabled removes it")

    scanner = sub.add_parser("configure-upload-scanner", parents=[command_common], help="Run the upload scanner on every edge host")
    scanner.add_argument("--mode", choices=sorted(UPLOAD_SCANNER_MODES), required=True, help="enabled starts one ClamAV container on each edge host (about 1 GiB of memory); disabled leaves it out of the next deploy")

    store_command = sub.add_parser("configure-object-store", parents=[command_common], help="Choose where the change log is stored: PostgreSQL only, one service on the control node, an object-store cluster, or an external S3 service")
    store_command.add_argument("--mode", choices=sorted(OBJECT_STORE_MODES), required=True, help="auto runs one service on the control node while a hub node exists; enabled always runs it; disabled never does (the log is served from PostgreSQL); distributed uses three or more object-store nodes behind one address; external uses your own S3-compatible service")
    store_command.add_argument("--endpoint", help="external mode: the https endpoint of the service, for example `https://s3.eu-central-1.amazonaws.com`")
    store_command.add_argument("--bucket", help="external mode: the bucket that holds the change log (default cdnfoundry-change-log)")
    store_command.add_argument("--region", help="external mode: the S3 region name (default us-east-1; Cloudflare R2 uses auto)")
    store_command.add_argument("--virtual-host-style", action="store_true", help="external mode: address the bucket as BUCKET.endpoint instead of endpoint/BUCKET")

    dns_command = sub.add_parser("configure-dns-distribution", parents=[command_common], help="Choose how zones reach the DNS nodes (catalog zone and transfers, or PowerDNS Lightning Stream through the object store) and size the DNSdist packet cache")
    dns_command.add_argument("--mode", choices=sorted(DNS_DISTRIBUTION_MODES), help="axfr (default) keeps the catalog zone and signed transfers; lightning_stream stores the primary in LMDB and copies it to every node through the object store, and needs a distributed or external object store")
    dns_command.add_argument("--packet-cache-entries", type=int, help="the DNSdist packet cache size in entries; 0 (default) turns it off")
    dns_command.add_argument("--packet-cache-max-ttl", type=int, help="the longest time in seconds DNSdist keeps any answer, whatever its record TTL (1 to 30, default 3)")

    lifecycle = sub.add_parser("node", parents=[command_common], help="Add, remove or re-role a node without interrupting traffic: show the plan (`plan`), run it (`add`, `remove`, `change-role`), undo an unfinished change (`rollback`), show a node (`status`), or record moved nameservers and anycast addresses (`nameservers`)")
    lifecycle.add_argument("node_action", choices=["plan", "add", "remove", "change-role", "rollback", "status", "nameservers"], help="plan shows a change and runs nothing; add, remove and change-role run it; rollback undoes the last unfinished change; status shows the node in Fleet and the control plane; nameservers records which DNS nodes answer for ns1 and ns2, or with --address which DNS nodes announce an anycast address")
    lifecycle.add_argument("--node", help="the node to change; add it to the plan with add-node first")
    lifecycle.add_argument("--change", choices=["add", "remove", "change-role"], help="plan: which change to show")
    lifecycle.add_argument("--role", choices=["edge", "dns", "dns-edge"], help="change-role: the role the node gets (edge and dns-edge, dns and dns-edge)")
    lifecycle.add_argument("--country", help="add, change-role: ISO country code of a new PoP (it places the PoP in Geo-DNS)")
    lifecycle.add_argument("--continent", help="add, change-role: continent code of a new PoP")
    lifecycle.add_argument("--drain-seconds", type=int, help="remove, change-role: wait at least this long after DNS stops publishing a PoP before it stops (default: the TTL of the routing records)")
    lifecycle.add_argument("--ns1", help="nameservers: the DNS node that answers for ns1")
    lifecycle.add_argument("--ns2", help="nameservers: the DNS node that answers for ns2")
    lifecycle.add_argument("--address", help="nameservers: a nameserver address whose routing is Anycast in the System DNS identity; pair it with --nodes or --forget")
    lifecycle.add_argument("--nodes", help="nameservers --address: the DNS nodes that announce the address, comma separated, at least two (for example dns-1,dns-2,dns-3)")
    lifecycle.add_argument("--forget", action="store_true", help="nameservers --address: drop Fleet's record of the address after it is out of the System DNS identity")
    object_store = sub.add_parser("object-store", parents=[command_common], help="Show the distributed object store (`status`), show a change first (`plan`), add, remove or replace a node (`add`, `remove`, `replace`), or restore the inventory from before the last change (`rollback`)")
    object_store.add_argument("object_store_action", choices=["status", "plan", "add", "remove", "replace", "rollback"], help="status shows masters, nodes and replication; plan shows what a change would do; add, remove and replace run it; rollback restores the inventory from before the last change")
    object_store.add_argument("--node", help="the node to add, remove or replace")
    object_store.add_argument("--with-node", help="replace: the node that takes its place; it must already be in the plan (add-node --role object-store)")
    object_store.add_argument("--failed", action="store_true", help="replace: the old node is dead; do not contact it and rebuild its copies from the others")
    object_store.add_argument("--change", choices=["add", "remove", "replace"], help="plan: which change to show")

    telemetry_hubs = sub.add_parser("configure-hub-telemetry", parents=[command_common], help="Send the telemetry of edge and DNS hosts through the hubs of their region, or straight to ClickHouse again")
    telemetry_hubs.add_argument("--mode", choices=["enabled", "draining", "disabled"], required=True, help="enabled sends through the hubs; draining sends straight to ClickHouse again while the hubs deliver what they hold; disabled then removes the hub collectors")

    columns = sub.add_parser("clickhouse", parents=[command_common], help="The optional ClickHouse cluster: show it (`status`), show a change first (`plan`), turn it on or off (`enable`, `disable`), add, remove or replace a server or Keeper member (`add`, `remove`, `replace`), move old data to an S3 service (`cold-storage`), set the server memory (`configure`), or undo an unfinished change (`rollback`)")
    columns.add_argument("clickhouse_action", choices=["status", "plan", "enable", "disable", "add", "remove", "replace", "cold-storage", "configure", "rollback"], help="status shows servers and Keeper members; plan shows what a change would do; enable converts the single server in place; disable returns to it while there is one shard")
    columns.add_argument("--change", choices=["enable", "disable", "add", "remove", "replace"], help="plan: which change to show")
    columns.add_argument("--member", help="add, remove, replace: the node")
    columns.add_argument("--with-node", help="replace: the node that takes its place; it must be installed")
    columns.add_argument("--shard", type=int, help="add: the shard the server joins (default 1; the next number starts a new shard, after which one server cannot be restored)")
    columns.add_argument("--keeper", action="append", help="enable: a clickhouse-keeper node; give it three times")
    columns.add_argument("--failed", action="store_true", help="remove, replace: the old node is dead; do not contact it")
    columns.add_argument("--cold-mode", choices=["enabled", "disabled"], help="cold-storage: turn the S3 volume on or off")
    columns.add_argument("--endpoint", help="cold-storage: the S3 URL with the bucket in its path, for example `https://s3.example.test/telemetry`")
    columns.add_argument("--region", help="cold-storage: the S3 region, when the service needs one")
    columns.add_argument("--after-days", type=int, help="cold-storage: parts older than this move to the S3 service (default 30)")
    columns.add_argument("--memory-mb", type=int, help="configure: the memory limit of each ClickHouse server (default 4096)")

    watching = sub.add_parser("monitoring", parents=[command_common], help="Optional monitoring members: a Prometheus pair per region, a second central Prometheus, an Alertmanager cluster, and copies of Loki and Grafana. Show them (`status`), show a change first (`plan`), add, remove or replace a member (`add`, `remove`, `replace`), turn a service back to one instance (`disable`), move the monitoring host and the central logs on it to another node (`move`), size them (`configure`), or restore the inventory from before an unfinished change (`rollback`)")
    watching.add_argument("monitoring_action", choices=["status", "plan", "add", "remove", "replace", "disable", "move", "configure", "rollback"], help="status shows the members; plan shows what a change would do; add, remove, replace, disable and move run it; configure sets retention and memory; rollback undoes the last unfinished change")
    watching.add_argument("--change", choices=["add", "remove", "replace", "disable", "move"], help="plan: which change to show")
    watching.add_argument("--service", choices=sorted(MONITORING_SERVICES), help="prometheus is a region's pair; central is the second central Prometheus; alertmanager, loki and grafana are extra members beside the monitoring host")
    watching.add_argument("--member", help="the node to add, remove or replace; move: the monitoring or control node that takes the monitoring stack")
    watching.add_argument("--failed", action="store_true", help="move: the old monitoring host is dead, so it is disabled and not contacted")
    watching.add_argument("--dns-ready", action="store_true", help="move: you have pointed the grafana and telemetry names at the new host, so do not check them in public DNS")
    watching.add_argument("--with-node", help="replace: the node that takes its place; it must be installed")
    watching.add_argument("--region", help="prometheus: the region of the pair (default the node's region)")
    watching.add_argument("--retention-days", type=int, help="configure: days of detail a regional Prometheus keeps (default 15)")
    watching.add_argument("--retention-gb", type=int, help="configure: the most disk a regional Prometheus uses (default 50)")
    watching.add_argument("--regional-memory-mb", type=int, help="configure: memory limit of a regional Prometheus (default 4096)")
    watching.add_argument("--central-memory-mb", type=int, help="configure: memory limit of a central Prometheus (default 2048)")

    recovery_help = ("Return the control database to any minute, off by default: show it (`status`), turn it on or off (`configure`, `disable`), take a backup "
                     "or a restore point now (`backup`, `restore-point`), try a restore (`trial`), restore into a new database and switch to it "
                     "(`restore`, `prepare`, `switch`, `publish`, `remove`), end a switch that was cut off (`finish`, `undo`), or put one domain back (`domain`)")
    recovery_parser = sub.add_parser("database-recovery", parents=[command_common], help=recovery_help, description=recovery_help)
    recovery_parser.add_argument("recovery_action", choices=["status", "configure", "disable", "backup", "restore-point", "trial", "restore", "prepare",
                                                            "switch", "finish", "undo", "publish", "remove", "domain"], help="What to do")
    recovery_parser.add_argument("--s3-endpoint", help="configure: S3 endpoint host, with an optional port")
    recovery_parser.add_argument("--s3-bucket", help="configure: S3 bucket")
    recovery_parser.add_argument("--s3-region", help="configure: S3 region (default us-east-1)")
    recovery_parser.add_argument("--s3-uri-style", choices=["host", "path"], help="configure: how the bucket is addressed (default host)")
    recovery_parser.add_argument("--repository-directory", help="configure: a directory on the database host instead of S3; it is lost with that host")
    recovery_parser.add_argument("--repository-path", help="configure: path inside the S3 bucket (default /control)")
    recovery_parser.add_argument("--keep-days", type=int, help="configure: how long backups and log are kept (default 14)")
    recovery_parser.add_argument("--full-days", type=int, help="configure: days between full backups (default 7)")
    recovery_parser.add_argument("--queue-max-mib", type=int, help="configure: most log that waits while the repository does not answer (default 4096)")
    recovery_parser.add_argument("--bandwidth-mib", type=int, help="configure: MiB a second for backups and restores, 0 for no limit (default 0)")
    recovery_parser.add_argument("--trial-hours", type=int, help="configure: hours between trial restores (default 24)")
    recovery_parser.add_argument("--type", dest="backup_type", choices=["full", "incr"], help="backup: full or only what changed (default: what is due)")
    recovery_parser.add_argument("--name", help="restore-point: its name")
    recovery_parser.add_argument("--time", dest="at", help="restore, prepare and domain: the moment, with a zone, such as 2026-12-24T14:04:00Z")
    recovery_parser.add_argument("--point", help="restore, prepare and domain: a restore point instead of a time")
    recovery_parser.add_argument("--database", help="switch, remove and domain: a database that restore, prepare or status named")
    recovery_parser.add_argument("--domain", help="domain: the domain to put back")
    recovery_parser.add_argument("--without-live", action="store_true", help="switch: the live database is damaged; take no numbers or records from it")
    recovery_parser.add_argument("--plan-only", action="store_true", help="configure and domain: show what would happen and change nothing")
    database = sub.add_parser("database", parents=[command_common], help="Automatic database failover and connection pooling: show the cluster (`status`), show a change first (`plan`), turn failover on or off (`enable`, `disable`), move the primary (`switchover`), manage members, or turn pooling on or off (`pooler`)")
    database.add_argument("database_action", choices=["status", "plan", "enable", "disable", "switchover", "add-replica", "remove-replica", "replace", "rollback", "pooler"],
                          help="status shows the members; plan shows what a change would do; rollback undoes an `enable` that did not finish")
    database.add_argument("--node", help="add-replica, remove-replica and replace: the database node")
    database.add_argument("--with-node", help="replace: the node that takes its place, added with add-node --disabled")
    database.add_argument("--change", choices=["enable", "disable", "switchover", "add-replica", "remove-replica", "replace"], help="plan: which change to show")
    database.add_argument("--mode", choices=["enabled", "disabled"], help="pooler: turn connection pooling in transaction mode on or off")

    links = sub.add_parser("network", parents=[command_common], help="The private network between nodes: show the path of every pair (`plan`), accept and apply it (`apply`), check every link (`status`), renew keys (`rotate`), undo the last change (`rollback`), or turn it off (`disable`)")
    links.add_argument("network_action", choices=("plan", "apply", "status", "rotate", "rollback", "disable"), help="What to do")
    links.add_argument("--range4", help="IPv4 range of the tunnel addresses (default 10.213.0.0/16); fixed once nodes have addresses")
    links.add_argument("--range6", help="IPv6 range of the tunnel addresses (default fd4e:c3f1:9a20::/64)")
    links.add_argument("--port", type=int, help="First UDP port of the tunnel (default 51830)")
    links.add_argument("--encrypt", choices=("on", "off"), help="plan and apply: send database, cache, queue, and application traffic between hosts through the WireGuard tunnel, also where a private path exists (on for a network that is set up for the first time; otherwise unchanged)")
    links.add_argument("--node", action="append", help="rotate: only these nodes (default every node with a tunnel)")
    links.add_argument("--json", action="store_true", help="Print the result as JSON")

    render = sub.add_parser("render", parents=[command_common], help="Generate the host bundles")
    render.add_argument("--node", help="Node name")

    validate = sub.add_parser("validate", parents=[command_common], help="Check that the bundles render, and replace nothing")
    validate.add_argument("--node", help="Node name")

    sub.add_parser("show-start-order", parents=[command_common], help="Show the order in which to start the hosts")

    adopt = sub.add_parser("adopt-existing", parents=[command_common], help="Import the credentials of an existing host")
    adopt.add_argument("--node", required=True, help="Node name")
    adopt.add_argument("--role", choices=sorted(ROLES), required=True, help="Node role")
    adopt.add_argument("--env-file", required=True, help="Existing .env file to adopt")
    adopt.add_argument("--region", required=True, help="Region label")
    adopt.add_argument("--location", required=True, help="Location label")
    adopt.add_argument("--hostname", help="Public host name of the node")
    adopt.add_argument("--public-ipv4", required=True, help="Public IPv4 address")
    adopt.add_argument("--public-ipv6", help="Public IPv6 address")
    adopt.add_argument("--bind-ipv4", default="0.0.0.0", help="IPv4 address the services bind to")

    rotate = sub.add_parser("rotate-secret", parents=[command_common], help="Rotate a supported secret")
    rotate.add_argument("--node", help="Node name")
    rotate.add_argument("--secret", required=True, help="Name of the secret")
    rotate.add_argument("--phase", choices=("prepare", "commit", "abort"), default="prepare", help="Rotation phase to run")

    sub.add_parser("public-key", parents=[command_common], help="print the Fleet SSH public key; add it to root's authorized_keys on every node")
    tc = sub.add_parser("test-connection", parents=[command_common], help="test that Fleet can log in to hosts over SSH (the same test as Fleet web)")
    tc.add_argument("--node", action="append", help="repeatable; default is every host")
    sd = sub.add_parser("ssh-defaults", parents=[command_common], help="save an SSH login (default root, port 22) for every host that has none")
    sd.add_argument("--ssh-user", default="root", help="SSH user")
    sd.add_argument("--ssh-port", type=int, default=22, help="SSH port")
    dn = sub.add_parser("dns-names", parents=[command_common], help="list the DNS names to create and the host each points to")
    dn.add_argument("--check", action="store_true", help="ask the public resolver 1.1.1.1 whether each name points to the right host")
    dn.add_argument("--json", action="store_true", help="Print the result as JSON")
    dn.add_argument("--standby-address", help="public IPv4 of a planned control standby: also list the HA records to set before `control add-standby`")
    dn.add_argument("--standby-name", default="control-2", help="name of the planned standby (default control-2)")
    mt = sub.add_parser("management-tls", parents=[command_common], help="certificates for the control, grafana, and telemetry names")
    mt.add_argument("action", choices=("list", "set", "local", "remove", "ca"), help="list; set (your own certificate); local (generate from a Fleet-local CA); remove (back to automatic); ca (print the local CA)")
    mt.add_argument("--name", action="append", choices=("control", "grafana", "telemetry"), help="repeatable; the management names to change")
    mt.add_argument("--cert-file", help="PEM certificate chain, your certificate first (set)")
    mt.add_argument("--key-file", help="PEM private key without a password (set)")
    dp = sub.add_parser("deploy", parents=[command_common], help="review, then install every host that is not installed yet, in start order")
    dp.add_argument("--plan-only", action="store_true", help="Show the plan and the DNS state and change nothing")
    dp.add_argument("--location", action="append", default=[], metavar="NODE=CC:CONTINENT", help="repeatable; country and continent of an edge, for example pop-1=DE:EU")
    nssh = sub.add_parser("node-ssh", parents=[command_common], help="record how to reach a node over SSH and pin its host key (the node must already authorise the Fleet public key)")
    nssh.add_argument("--node", required=True, help="Node name")
    nssh.add_argument("--host", required=True, help="Host name or address")
    nssh.add_argument("--ssh-port", type=int, default=22, help="SSH port of the node")
    nssh.add_argument("--ssh-user", default="root", help="SSH user for the node")
    trust = sub.add_parser("trust-release-key", parents=[command_common], help="trust the Ed25519 public key that signs release manifests")
    trust.add_argument("--key-file", required=True, help="File that holds the release public key")
    sr = sub.add_parser("set-release", parents=[command_common], help="adopt a signed release manifest for the first install (deploys nothing)")
    sr.add_argument("--manifest", help="Signed release manifest file (default: Fleet builds it for the release your checkout is on)")
    sr.add_argument("--key-file", help="verify with this key instead of the trusted one")
    sr.add_argument("--accept-unverified-release", metavar="REASON", help="accept a release published before verified releases, which lacks a signed tag or a CI-signed manifest; the reason is recorded in Fleet history")
    boot = sub.add_parser("bootstrap", parents=[command_common], help="install prerequisites on a node, deploy its bundle, and start it")
    boot.add_argument("--node", required=True, help="Node name")
    boot.add_argument("--plan-only", action="store_true", help="Show the plan and change nothing")
    boot.add_argument("--country", help="ISO country code of a PoP (Geo-DNS placement)")
    boot.add_argument("--continent", help="continent code of a PoP (Geo-DNS placement)")
    up = sub.add_parser("upgrade", parents=[command_common], help="show, then apply, a rolling upgrade to a signed release manifest")
    up.add_argument("--manifest", help="Signed release manifest file (default: Fleet builds it for the release your checkout is on)")
    up.add_argument("--key-file", help="verify with this key instead of the trusted one")
    up.add_argument("--plan-only", action="store_true", help="Show the plan and change nothing")
    up.add_argument("--accept-unverified-release", metavar="REASON", help="accept a release published before verified releases, which lacks a signed tag or a CI-signed manifest; the reason is recorded in Fleet history")
    up.add_argument("--request", help="Update request from the Admin panel that this upgrade answers; its outcome is reported back. Needs --image")
    up.add_argument("--component", choices=["managed_waf", "upload_scanner"], help="Update only this component of the running release. Needs --image")
    up.add_argument("--image", help="Digest-pinned image of the component to update (repository@sha256:...)")
    up.add_argument("--canary", help="Update only this edge host and stop; run the same command without --canary to promote the update. With --waves: the host that goes first in the rollout")
    up.add_argument("--waves", action="store_true", default=None, help="Roll the release out in waves (canary host, rest of its PoP, 5 percent, 25 percent, the rest, then the hosts that hold state) and halt on a failure or a limit. Default: the rollout mode of `configure-rollout`")
    up.add_argument("--no-waves", dest="waves", action="store_false", help="Update one host at a time even when the rollout mode is waves")
    up.add_argument("--drain", action="store_true", default=None, help="Take each PoP out of DNS before its restart and put it back afterwards, which adds about 6 minutes per PoP. Default: the setting of `configure-rollout`, which is on")
    up.add_argument("--no-drain", dest="drain", action="store_false", help="Restart each PoP while DNS still publishes it: faster, but visitors can see refused connections for about half a minute")
    up.add_argument("--image-archive", action="append", help="`docker save` archive to load on hosts that cannot reach a registry; repeatable")
    ro_cmd = sub.add_parser("rollout", parents=[command_common], help="a rollout in waves: `status`, `resume` after a halt, `rollback` to return its hosts, `groups` to list hosts by region and PoP")
    ro_cmd.add_argument("rollout_action", choices=["status", "resume", "rollback", "groups"], help="status shows the waves and why a rollout halted; resume continues it with the same release; rollback returns every host it changed; groups lists the enabled hosts by region and PoP")
    ro_cmd.add_argument("--json", action="store_true", help="Print the result as JSON")
    cr = sub.add_parser("configure-rollout", parents=[command_common], help="Set how a release rolls out: the mode and the bounds and health limits of the waves")
    cr.add_argument("--mode", choices=list(ROLLOUT_MODES), help="serial changes one host at a time (default); waves runs the waves of `upgrade --waves` for every upgrade")
    cr.add_argument("--drain", action="store_true", default=None, help="take each PoP out of DNS before an upgrade restarts it (default)")
    cr.add_argument("--no-drain", dest="drain", action="store_false", help="restart each PoP while DNS still publishes it")
    cr.add_argument("--parallel-total", type=int, help="most hosts changed at the same time (1 to 64, default 12)")
    cr.add_argument("--pop-share-percent", type=int, help="most of one role in one PoP changed at the same time, never the last of two or more (1 to 50, default 34)")
    cr.add_argument("--soak-seconds", type=int, help="wait after each wave before the health reading (0 to 3600, default 120)")
    cr.add_argument("--error-rate-percent", type=float, help="halt when the share of 5xx answers of the changed hosts passes this (0.1 to 100, default 2)")
    cr.add_argument("--p95-latency-ms", type=int, help="halt when the 95th percentile latency of the changed hosts passes this (50 to 60000, default 2000)")
    cr.add_argument("--store-lag-seconds", type=int, help="halt when the runtime store lag of the changed hosts passes this (5 to 3600, default 120)")
    patches_cmd = sub.add_parser("patches", parents=[command_common], help="security patches of the running release: check, install, and automatic installs")
    patches_cmd.add_argument("action", choices=["check", "install", "auto"], help="check for a verified patch, install it, or manage automatic installs")
    patches_cmd.add_argument("mode", nargs="?", choices=["on", "off", "status", "run", "resume"], help="for auto: turn on or off, show the state, run once (the timer does this), or resume after a failure")
    patches_cmd.add_argument("--window", help="maintenance window for auto on, HH:MM-HH:MM in this machine's local time")
    patches_cmd.add_argument("--passphrase-file", help="for auto on: file with the vault passphrase that the timer uses (mode 600)")
    patches_cmd.add_argument("--no-fetch", action="store_true", help="check without fetching tags from origin")
    updates = sub.add_parser("updates", parents=[command_common], help="update requests recorded in the Admin panel")
    updates.add_argument("action", nargs="?", choices=["list", "reject", "check"], default="list")
    updates.add_argument("request", nargs="?", help="request to reject")
    updates.add_argument("--reason", help="why it is rejected; shown to administrators")
    cfg = sub.add_parser("apply-config", parents=[command_common], help="deploy re-rendered configs to the nodes whose bundle changed")
    cfg.add_argument("--plan-only", action="store_true", help="Show the plan and change nothing")
    cfg.add_argument("--waves", action="store_true", default=None, help="Deploy in waves with the bounds and limits of `configure-rollout`, and halt on a failure or a limit. Default: the rollout mode")
    cfg.add_argument("--no-waves", dest="waves", action="store_false", help="Deploy one host at a time even when the rollout mode is waves")
    sub.add_parser("reconcile-origin-probe", parents=[command_common], help="start or stop only origin probe workers to match platform policy")
    rb = sub.add_parser("rollback", parents=[command_common], help="return nodes to the previous release and config")
    rb.add_argument("--node", action="append", help="repeatable; default is the whole fleet")
    rb.add_argument("--request", help="Update request to mark as rolled back; only with a whole-fleet rollback")
    rb.add_argument("--canary", action="store_true", help="Abandon a held canary update: return only that host")
    recovery = sub.add_parser("recover", parents=[command_common], help="restore boot material and start existing release containers; deploys no images or configs")
    recovery.add_argument("--node", action="append", help="repeatable; default is every enabled node")
    sec = sub.add_parser("security", parents=[command_common], help="known vulnerabilities in the running release")
    sec.add_argument("--available-manifest", help="a newer signed manifest to check for fixes")
    sec.add_argument("--json", action="store_true", help="Print the result as JSON")
    bk = sub.add_parser("backup-now", parents=[command_common], help="start a control backup on the active control node and wait")
    sub.add_parser('backup-list', parents=[command_common], help='list the latest 25 control backup receipts and snapshot IDs')
    rs = sub.add_parser("restore", parents=[command_common], help="restore a control backup into a control node")
    rs.add_argument("--node", required=True, help="Node name")
    rs.add_argument("--snapshot", required=True, help="Backup snapshot to restore")
    rs.add_argument("--operation", help="preflight operation UUID, needed with --overwrite-live")
    rs.add_argument("--confirm", help="type RESTORE <snapshot> to proceed")
    rs.add_argument("--overwrite-live", action="store_true", help="allow restoring over a control node that holds data")
    mv = sub.add_parser("move-control-database", parents=[command_common],
                        help="move the control database from the embedded PostgreSQL to a server you operate, through a verified backup and restore")
    mv.add_argument("--host", required=True, help="Remote server host name or address")
    mv.add_argument("--port", type=int, help="Remote server port (default 5432)")
    mv.add_argument("--database", help="Remote database name (it must be empty)")
    mv.add_argument("--username", help="Remote database user")
    mv.add_argument("--sslmode", help="verify-full (default) or verify-ca")
    mv.add_argument("--ca-file", help="PEM file with the CA certificates that sign the server certificate")
    mv.add_argument("--confirm", help="type MOVE CONTROL DATABASE to proceed")
    vb = sub.add_parser("vault-backup", parents=[command_common], help="back up the encrypted vault to the off-host restic repository")
    vr = sub.add_parser("vault-restore", parents=[command_common], help="restore the vault on a new workstation")
    vr.add_argument("--snapshot", default="latest", help="Backup snapshot to restore")
    vr.add_argument("--repository", required=True, help="Backup repository location")
    vr.add_argument("--password-file", required=True, help="File that holds the backup repository password")
    mgmt = sub.add_parser("management-networks", parents=[command_common], help="show or set the networks allowed to reach the administrator panel, the administrator API, Horizon, and Grafana (CIDRs; an empty value removes the restriction)")
    mgmt.add_argument("--networks", help="Replace the whole list with these space- or comma-separated CIDRs, or with an empty value to remove the restriction; omit to show the current ones")
    mgmt.add_argument("--add", action="append", default=[], help="Add one or more CIDRs or addresses to the list (space- or comma-separated; repeat the option as needed)")
    mgmt.add_argument("--remove", action="append", default=[], help="Remove one or more listed CIDRs or addresses (space- or comma-separated; repeat the option as needed)")
    hw = sub.add_parser("inventory", parents=[command_common], help="show the hardware and system of every host, as last read; --refresh reads them over SSH first")
    hw.add_argument("--node", action="append", default=[], help="Node name; repeat for several (default: every node)")
    hw.add_argument("--refresh", action="store_true", help="Read the hosts over SSH now and record the result")
    hw.add_argument("--json", action="store_true", help="Print the result as JSON")
    pf = sub.add_parser("packet-filter", parents=[command_common], help="the optional XDP packet filter of an edge or DNS host: attach it and keep it only if the host still answers (`enable`), detach it at once (`disable`), or show what it does (`status`)")
    pf.add_argument("packet_filter_action", choices=["enable", "disable", "status"])
    pf.add_argument("node", nargs="?", help="Node name (status without one shows every host that has the filter)")
    pf.add_argument("--syn-per-second", type=int, help="New TCP connections accepted from one IPv4 address or IPv6 /64 (default 1000)")
    pf.add_argument("--udp-per-second", type=int, help="UDP packets accepted from one IPv4 address or IPv6 /64 (default 10000)")
    pf.add_argument("--interface", action="append", default=[], help="Public interface to attach to; repeat for several (default: the interfaces of the default routes)")
    pc = sub.add_parser("peer-cache", parents=[command_common], help="one cache per PoP, off by default: turn it on or off for a PoP (`enable`, `disable`), enter a host's private address when the private network does not choose it (`address`), or show what each PoP has (`status`). `apply-config` deploys the change")
    pc.add_argument("peer_cache_action", choices=["address", "enable", "disable", "status"])
    pc.add_argument("target", nargs="?", help="Node name for `address`, PoP name for `enable` and `disable`")
    pc.add_argument("--ipv4", help="The host's private IPv4 address; `address` without --ipv4 and --ipv6 removes both")
    pc.add_argument("--ipv6", help="The host's private IPv6 address")
    ct = sub.add_parser("cache-tier", parents=[command_common], help="the regional cache tier (origin shield), off by default: make an edge host part of the tier of its region (`add`), take it out (`remove`), or show the tier of each region (`status`). `apply-config` deploys the change")
    ct.add_argument("cache_tier_action", choices=["add", "remove", "status"])
    ct.add_argument("node", nargs="?", help="Edge host for `add` and `remove`")
    kx = sub.add_parser("key-exchange", parents=[command_common], help="the post-quantum key exchange, offered beside the classic ones by default: stop or start offering it in one direction (`set`), for the fleet or one host, or show the choices (`status`). `apply-config` deploys the change")
    kx.add_argument("key_exchange_action", choices=["status", "set"])
    kx.add_argument("direction", nargs="?", help="Which connections: `visitors` to the edges, edges to the `origins`, `internal` ones between edges, hubs and the control plane, or the `panels`, API, Grafana and log delivery")
    kx.add_argument("value", nargs="?", help="`auto` offers both, `classic` only the classic ones, `inherit` removes the choice of one host")
    kx.add_argument("--node", help="Change one host instead of the fleet")
    ia = sub.add_parser("identity-authority", parents=[command_common], help="replace the authority behind edge identities without enrolling a host again: trust a next one (`start`), issue from it (`issue`), remove the old one (`finish`), undo the last step (`back`), or show who has followed (`status`). `apply-config` deploys each step")
    ia.add_argument("identity_authority_action", choices=["status", "start", "issue", "back", "finish"])
    ia.add_argument("--leave-behind", action="store_true", help="Take the step although some hosts have not followed; those have to be enrolled again")
    hn = sub.add_parser("host-network", parents=[command_common], help="the optional host network mode of an edge host: the cells listen on the pool addresses and the gateway holds no listener. `enable` and `disable` check every step; `enable-http3` and `disable-http3` add or remove HTTP/3 on a host in the mode; `status` shows where a host is")
    hn.add_argument("host_network_action", choices=["enable", "disable", "status", "enable-http3", "disable-http3"])
    hn.add_argument("node", nargs="?", help="Node name (status without one shows every host that has the mode)")
    topo = sub.add_parser("topology", parents=[command_common], help="review the fleet against the documented placement rules (`review`), compare and choose a design (`suggest`, `choose`), and fill its places (`status`, `propose`, `assign`, `skip`). Nothing is installed or removed. `review` exits 0 when every rule passes, 7 when any rule finds something")
    design_cli.add_arguments(topo)
    watch = sub.add_parser("watch", parents=[command_common], help="a live table of every host: state, load, memory, disk, and containers")
    watch.add_argument("--interval", type=int, default=10, help="Seconds between readings (minimum 5)")
    watch.add_argument("--once", action="store_true", help="Read once, print, and exit")
    watch.add_argument("--json", action="store_true", help="Print each reading as one JSON line")
    web = sub.add_parser("web", parents=[command_common], help="local fleet web on 127.0.0.1")
    web.add_argument("--host", default="127.0.0.1", help="Host name or address")
    web.add_argument("--port", type=int, default=8765, help="TCP port to listen on")
    web.add_argument("--monitor-interval", type=int, default=60, help="Seconds between read-only probes of every host for the live view; 0 turns probing off (minimum 15)")

    control_cli.add_parser(sub, command_common)

    return root


def _node_arguments(
    target: argparse.ArgumentParser,
    *,
    require_name: bool,
    optional: bool = False,
    include_node: bool = True,
) -> None:
    if include_node:
        target.add_argument("--node", required=require_name, help="Node name")
    target.add_argument("--role", choices=sorted(ROLES), required=require_name, help="Node role")
    target.add_argument("--region", required=require_name, help="Region label")
    target.add_argument("--location", required=require_name, help="Location label")
    target.add_argument("--pop", help="PoP (site) that holds this host; hosts of one PoP update together as a group. Default: the host is its own PoP")
    target.add_argument("--provider", help="Who owns the host or its network (a cloud, a data centre, or your own); the topology review compares it. An empty value clears it")
    target.add_argument("--hostname", help="Public host name of the node")
    target.add_argument("--public-ipv4", required=require_name, help="Public IPv4 address")
    target.add_argument("--public-ipv6", help="Public IPv6 address")
    target.add_argument("--bind-ipv4", default=None if optional else "0.0.0.0", help="IPv4 address the services bind to")
    target.add_argument("--bind-ipv6", help="IPv6 address the services bind to")
    target.add_argument("--monitor-ipv4", help="IPv4 address the monitoring role reaches this node on")
    target.add_argument("--monitor-ipv6", help="IPv6 address the monitoring role reaches this node on")
    target.add_argument("--log-ipv4", help="IPv4 address the log collector reaches this node on")
    target.add_argument("--log-ipv6", help="IPv6 address the log collector reaches this node on")
    target.add_argument("--private-address", help="Address on the private network or VPN that joins the control node with the application and database nodes")
    target.add_argument("--database-member", choices=DATABASE_MEMBERS, help="What a database node does: the synchronous standby, the etcd witness, or an asynchronous replica")
    target.add_argument("--application-server", choices=octane.MODES, help="What serves the panels and the API of a control or application node: PHP-FPM (default) or the optional Octane mode")
    target.add_argument("--release", help="Release manifest version to deploy to this node")
    target.add_argument("--extra-env", action="append", default=[], help="Extra KEY=VALUE environment setting for this node; repeat for more")
    target.add_argument("--disabled", action="store_true", default=None if optional else False, help="Keep the node in the plan but deploy nothing to it")
    target.add_argument("--draining", action="store_true", default=None if optional else False, help="Mark the node as draining so it receives no new traffic")


def _config(args: argparse.Namespace) -> dict[str, Any]:
    return load_json(Path(args.config)) if args.config else {}


def _read_input(prompt: str, *, secret: bool = False) -> str:
    import getpass

    try:
        return getpass.getpass(prompt) if secret else input(prompt)
    except EOFError as exc:
        raise ValidationError(
            "Interactive input is unavailable. Run in a terminal or use --non-interactive with --config."
        ) from exc


def _prompt(value: str | None, label: str, *, secret: bool = False, default: str | None = None) -> str:
    if value:
        return value
    while True:
        suffix = f" [{default}]" if default else ""
        entered = _read_input(f"{label}{suffix}: ", secret=secret).strip()
        if entered:
            return entered
        if default is not None:
            return default


def _prompt_choice(label: str, choices: list[tuple[str, str]], *, default: str | None = None) -> str:
    print(f"\n{label}")
    for index, (value, description) in enumerate(choices, 1):
        marker = " (default)" if value == default else ""
        print(f"  {index}) {description}{marker}")
    while True:
        entered = _read_input("Select an option: ").strip()
        if not entered and default is not None:
            return default
        if entered.isdigit() and 1 <= int(entered) <= len(choices):
            return choices[int(entered) - 1][0]
        for value, _ in choices:
            if entered == value:
                return value
        print("Invalid selection; enter the number or option name.")


def _prompt_yes_no(label: str, *, default: bool = False) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        entered = _read_input(f"{label} {suffix}: ").strip().lower()
        if not entered:
            return default
        if entered in {"y", "yes"}:
            return True
        if entered in {"n", "no"}:
            return False
        print("Please answer yes or no.")


def _node_payload(args: argparse.Namespace, config: dict[str, Any], *, update: bool = False) -> dict[str, Any]:
    source = config.get("node", config)
    payload: dict[str, Any] = {}
    mapping = {
        "name": "node",
        "role": "role",
        "region": "region",
        "location": "location",
        "pop": "pop",
        "provider": "provider",
        "hostname": "hostname",
        "public_ipv4": "public_ipv4",
        "public_ipv6": "public_ipv6",
        "bind_ipv4": "bind_ipv4",
        "bind_ipv6": "bind_ipv6",
        "monitor_ipv4": "monitor_ipv4",
        "monitor_ipv6": "monitor_ipv6",
        "log_ipv4": "log_ipv4",
        "log_ipv6": "log_ipv6",
        "private_address": "private_address",
        "database_member": "database_member",
        "application_server": "application_server",
        "release": "release",
    }
    for target, arg_name in mapping.items():
        value = getattr(args, arg_name, None)
        if value is None:
            value = source.get(target)
        if value is not None or (target in NULLABLE_NODE_ADDRESSES and target in source):
            payload[target] = value
    extra = dict(source.get("extra_env", {}))
    for item in getattr(args, "extra_env", []) or []:
        if "=" not in item:
            raise ValidationError("--extra-env must be KEY=VALUE")
        key, value = item.split("=", 1)
        extra[key] = value
    if extra:
        payload["extra_env"] = extra
    if getattr(args, "disabled", None) is not None:
        payload["enabled"] = not args.disabled
    # On a new node `--draining` is a switch that is off unless given, so only an explicit request is passed on and the state decides the default.
    if getattr(args, "draining", None) is not None and (update or args.draining):
        payload["draining"] = args.draining
    if not update and not args.non_interactive:
        payload["name"] = _prompt(payload.get("name"), "Node name")
        payload["role"] = _prompt(payload.get("role"), "Role")
        payload["region"] = _prompt(payload.get("region"), "Region")
        payload["location"] = _prompt(payload.get("location"), "Location")
        payload["public_ipv4"] = _prompt(payload.get("public_ipv4"), "Public IPv4")
    return payload


def _rollout(args: argparse.Namespace, engine: Any, outcome: Any) -> int:
    """`rollout status|resume|rollback|groups`: the commands around a rollout in waves."""
    if args.rollout_action == "groups":
        grouped = rollout.group_hosts(engine.state()["nodes"])
        if args.json:
            print(json.dumps(grouped, indent=2))
        else:
            for region, pops in grouped.items():
                print(f"{region}: {sum(len(h) for h in pops.values())} hosts in {len(pops)} PoPs")
                for pop, hosts in pops.items():
                    print(f"  {pop}: {', '.join(hosts)}")
        return EXIT_OK
    if args.rollout_action == "status":
        record = engine.held_rollout()
        settings = engine.rollout_settings()
        if args.json:
            print(json.dumps({"held": record, "settings": settings}, indent=2))
            return EXIT_OK
        if not record:
            print(f"No rollout in waves is held. Mode: {settings['mode']}.")
            return EXIT_OK
        what = "a configuration change" if record.get("kind") == "config" else f"release {record['manifest'][:12]}"
        print(f"Rollout of {what}, started {record['started_at']}; {len(record['changed'])} host(s) changed")
        for number, wave in enumerate(record["waves"], 1):
            print(f"  wave {number} ({wave['name']}): {wave['state']}, {len(wave['hosts'])} host(s)" + (f" - {wave['detail']}" if wave["detail"] else ""))
        if record.get("halted"):
            print(f"Halted at the {record['halted']['wave']} wave: {record['halted']['detail']}")
            print("Fix the cause and run `rollout resume`, or return the changed hosts with `rollout rollback`.")
        return EXIT_OK
    if args.rollout_action == "resume":
        _confirm(args, "Resume the held rollout")
        return outcome(engine.resume_rollout())
    _confirm(args, "Return every host the held rollout changed to the previous release")
    rolled = engine.abandon_rollout()
    print(json.dumps({"status": "rolled-back", "nodes": rolled}))
    return EXIT_OK


def _confirm(args: argparse.Namespace, message: str) -> None:
    if args.yes:
        return
    if args.non_interactive:
        raise ValidationError(f"{message}; rerun with --yes")
    answer = input(f"{message} [y/N]: ").strip().lower()
    if answer not in {"y", "yes"}:
        raise ValidationError("Operation cancelled")


def _interactive_node(state: dict[str, Any], *, role: str | None = None, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    defaults = defaults or {}
    if role is None:
        role = _prompt_choice(
            "Node role",
            [
                ("dns", "DNS only"),
                ("edge", "Edge only"),
                ("dns-edge", "Combined DNS + edge"),
                ("monitoring", "Dedicated monitoring"),
            ],
        )
    name_default = defaults.get("name") or f"{role}-1"
    name = _prompt(defaults.get("name"), "Node name", default=name_default)
    operator_domain = state["global"]["operator_domain"]
    return {
        "name": name,
        "role": role,
        "region": _prompt(defaults.get("region"), "Region", default="global"),
        "location": _prompt(defaults.get("location"), "Location", default="primary"),
        "hostname": _prompt(defaults.get("hostname"), "Hostname", default=f"{name}.{operator_domain}"),
        "public_ipv4": _prompt(defaults.get("public_ipv4"), "Public IPv4"),
        "public_ipv6": defaults.get("public_ipv6"),
        "bind_ipv4": defaults.get("bind_ipv4") or "0.0.0.0",
        "bind_ipv6": defaults.get("bind_ipv6"),
        "monitor_ipv4": defaults.get("monitor_ipv4"),
        "monitor_ipv6": defaults.get("monitor_ipv6"),
        "log_ipv4": defaults.get("log_ipv4"),
        "log_ipv6": defaults.get("log_ipv6"),
        "extra_env": defaults.get("extra_env", {}),
    }


def _apply_setup_features(store: FleetState, state: dict[str, Any], config: dict[str, Any], preset: str) -> dict[str, Any]:
    features = config.get("features", {})
    monitoring = features.get("monitoring")
    if monitoring:
        state = store.configure_feature(state, "monitoring", monitoring)
    elif preset == "control-monitoring":
        state = store.configure_feature(state, "monitoring", {"mode": "colocated", "host": None})
    elif preset == "control-only":
        state = store.configure_feature(state, "monitoring", {"mode": "disabled", "host": None})
    elif preset == "dedicated-monitoring":
        monitoring_nodes = [node for node in state["nodes"].values() if node["role"] == "monitoring"]
        if not monitoring_nodes:
            raise ValidationError("The dedicated-monitoring preset requires a monitoring-role node")
        state = store.configure_feature(
            state, "monitoring", {"mode": "dedicated", "host": monitoring_nodes[0]["name"]}
        )

    if features.get("logs"):
        state = store.configure_feature(state, "logs", features["logs"])
    elif state["features"]["monitoring"]["mode"] != "disabled":
        # Monitoring without central logs leaves Grafana's log view and the panel's live logs empty, so the presets turn them on
        # together, with Loki on the same host as monitoring.
        host = state["features"]["monitoring"].get("host") or next((n["name"] for n in state["nodes"].values() if n["role"] == "control"), None)
        if host:
            state = store.configure_feature(state, "logs", {"mode": "centralized", "host": host, "endpoint": None})
    if features.get("backups"):
        state = store.configure_feature(state, "backups", features["backups"])
    for target, entry in (features.get("databases") or {}).items():
        state = store.configure_feature(state, "databases", {**entry, "target": target})
    return state


def _setup(args: argparse.Namespace, store: FleetState, output_dir: Path, config: dict[str, Any]) -> int:
    _validate_setup_config(config)
    durable_store = store

    def say(message: str) -> None:
        # Dry runs compute the candidate in memory; never report it as written.
        print(f"Dry run, not persisted: {message}" if args.dry_run else message)
    # Assemble a complete candidate without persisting intermediate nodes.
    store = FleetState(store.state_dir, dry_run=True)
    global_cfg = config.get("global", config)
    created = not store.exists()
    if created:
        operator = args.operator_domain or global_cfg.get("operator_domain")
        platform = args.platform_domain or global_cfg.get("platform_domain")
        release = args.release or global_cfg.get("release")
        acme_email = args.acme_email or global_cfg.get("acme_email", "")
        if not args.non_interactive:
            print("CDNFoundry production fleet setup")
            print("This wizard creates fleet state, node bundles, certificates, secrets, and operator runbooks.")
            operator = _prompt(operator, "Operator domain")
            platform = _prompt(platform, "Platform domain")
            release = _prompt(release, "Exact release tag or commit")
            acme_email = _prompt(acme_email, "Admin email for Let's Encrypt certificates")
        if not all((operator, platform, release)):
            raise ValidationError("operator_domain, platform_domain, and release are required")
        state = store.init(
            {
                "operator_domain": operator,
                "platform_domain": platform,
                "release": release,
                "acme_email": acme_email,
                "management_networks": global_cfg.get("management_networks", []),
                "ipv6": args.dual_stack or global_cfg.get("ipv6", False),
            }
        )
        say(f"Initialized fleet state: {store.state_file}")
    else:
        state = store.load()
        # Setup is repeatable; it must not silently ignore conflicting identity
        # or release values in the operator's input file.
        supplied = {key: global_cfg[key] for key in SETUP_GLOBAL_FIELDS if key in global_cfg}
        for key in ('operator_domain', 'platform_domain', 'release', 'acme_email'):
            if getattr(args, key, None) is not None:
                supplied[key] = getattr(args, key)
        if args.dual_stack:
            supplied['ipv6'] = True
        for key, value in supplied.items():
            if value != state['global'].get(key):
                raise ValidationError(f"setup cannot change existing global {key}; retain the current identity and use update-node --release for a planned release change")
        print(f"Using existing fleet state: {store.state_file}")

    preset = args.preset or config.get("preset")
    if not preset and not args.non_interactive:
        preset = _prompt_choice(
            "Deployment topology",
            [
                ("control-monitoring", "Control + monitoring on the same host"),
                ("control-only", "Control plane only"),
                ("dedicated-monitoring", "Control plane + dedicated monitoring host"),
                ("custom", "Custom fleet"),
            ],
            default="control-monitoring",
        )
    preset = preset or "custom"

    configured_nodes = config.get("nodes", [])
    if configured_nodes and not isinstance(configured_nodes, list):
        raise ValidationError("setup config field 'nodes' must be a list")

    if configured_nodes:
        for payload in configured_nodes:
            if not isinstance(payload, dict):
                raise ValidationError("Every setup node must be an object")
            name = payload.get("name")
            if not name:
                raise ValidationError("Every setup node requires a name")
            current = state
            if name in current["nodes"]:
                state = store.update_node(current, name, payload)
                say("Updated a node from the setup configuration")
            else:
                state = store.add_node(current, payload)
                say("Added a node from the setup configuration")
    elif created or not state["nodes"]:
        control_payload = {
            "name": args.control_name,
            "role": "control",
            "region": args.control_region,
            "location": args.control_location,
            "hostname": args.control_hostname,
            "public_ipv4": args.control_ipv4,
            "bind_ipv4": "0.0.0.0",
        }
        if not args.non_interactive:
            control_payload = _interactive_node(state, role="control", defaults=control_payload)
        elif not args.control_ipv4:
            raise ValidationError("--control-ipv4 or a config nodes list is required in non-interactive setup")
        state = store.add_node(state, control_payload)
        say("Added the control node")

        if preset == "dedicated-monitoring":
            if args.non_interactive:
                raise ValidationError("Dedicated monitoring in non-interactive mode requires a monitoring node in --config")
            monitor_payload = _interactive_node(state, role="monitoring", defaults={"name": "monitoring-1"})
            state = store.add_node(state, monitor_payload)
            say("Added the monitoring node")

        if not args.non_interactive:
            while _prompt_yes_no("Add a DNS or edge node now?", default=False):
                payload = _interactive_node(state)
                state = store.add_node(state, payload)
                say("Added a node")

    state = _apply_setup_features(store, state, config, preset)
    store.validate(state, require_secrets=False)
    # Rendering preflight checks required role values before committing state.
    if not args.no_render:
        Renderer(Path(args.repo_root), store, output_dir, dry_run=True).render(state)
    store = durable_store
    if not args.dry_run:
        store._prepare_dirs()
        store._ensure_global_secrets()
        for candidate_node in state["nodes"].values():
            store._ensure_node_secrets(candidate_node)
        store._write(state)
    print(f"Fleet validation passed ({len(state['nodes'])} node(s)).")

    paths: list[Path] = []
    if not args.no_render:
        renderer = Renderer(Path(args.repo_root), store, output_dir, dry_run=args.dry_run)
        paths = renderer.render(state)
        if not args.dry_run:
            with store.transaction() as candidate:
                candidate["metadata"]["last_successful_validation"] = utc_now()
                candidate["metadata"]["last_successful_render"] = utc_now()
        say(f"Generated {len(paths)} node bundle(s) in {output_dir}")
        for path in paths if not args.dry_run else []:
            print(f"  - {path}")
    result = {
        "status": "validated" if args.dry_run else "configured",
        "preset": preset,
        "state_dir": str(store.state_dir),
        "output_dir": str(output_dir),
        "nodes": sorted(state["nodes"]),
        "bundles": [str(path) for path in paths] if not args.dry_run else [],
    }
    print(json.dumps(result))
    return EXIT_OK


def _status(state: dict[str, Any], output_dir: Path, *, as_json: bool) -> None:
    safe_state = copy.deepcopy(state)
    for node in safe_state["nodes"].values():
        node["extra_env"] = {key: "<redacted>" for key in node.get("extra_env", {})}
    for feature in safe_state["features"].values():
        for field in ("endpoint", "repository"):
            if feature.get(field):
                feature[field] = "<redacted>"
    payload = {
        "global": safe_state["global"],
        "features": safe_state["features"],
        "metadata": safe_state["metadata"],
        "nodes": [safe_state["nodes"][name] for name in sorted(safe_state["nodes"])],
        "output_dir": str(output_dir),
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return
    print("CDNFoundry fleet status")
    print(f"  Release: {state['global']['release']}")
    print(f"  Operator domain: {state['global']['operator_domain']}")
    print(f"  Monitoring: {state['features']['monitoring']['mode']}")
    print(f"  Logs: {state['features']['logs']['mode']}")
    print(f"  Backups: {state['features']['backups']['mode']}")
    print(f"  Bundles: {output_dir}")
    print("  Nodes:")
    if not state["nodes"]:
        print("    (none)")
    for name in sorted(state["nodes"]):
        node = state["nodes"][name]
        flags = []
        if not node["enabled"]:
            flags.append("disabled")
        if node["draining"]:
            flags.append("draining")
        suffix = f" [{', '.join(flags)}]" if flags else ""
        print(f"    - {name}: {node['role']} / {node['hostname']} / {node['public_ipv4']}{suffix}")


def _doctor(args: argparse.Namespace, store: FleetState) -> int:
    import shutil

    root = Path(args.repo_root)
    required = [
        "compose.prod.yml",
    ]
    checks: list[dict[str, Any]] = []
    for relative in required:
        checks.append({"check": relative, "ok": (root / relative).is_file()})
    for executable in ("python3", "openssl"):
        checks.append({"check": executable, "ok": shutil.which(executable) is not None})
    checks.append({"check": "docker", "ok": shutil.which("docker") is not None, "required_for_render": False})
    if store.exists():
        try:
            store.validate(store.load(), require_secrets=not args.dry_run)
            checks.append({"check": "fleet-state", "ok": True})
        except FleetError as exc:
            checks.append({"check": "fleet-state", "ok": False, "detail": str(exc)})
    else:
        checks.append({"check": "fleet-state", "ok": True, "detail": "not initialized yet"})
    if store.exists() and not args.dry_run:
        from .engine import FleetEngine

        engine = FleetEngine(store.state_dir, root, Path(args.output_dir))
        for c in engine.doctor():
            checks.append({"check": f"{c.node}: {c.name}", "ok": c.ok, "detail": c.detail})
    ok = all(item["ok"] for item in checks if item.get("required_for_render", True))
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}, indent=2))
    else:
        for item in checks:
            print(f"{'OK' if item['ok'] else 'FAIL'}  {item['check']}" + (f" — {item['detail']}" if item.get("detail") else ""))
        print("Doctor result: " + ("ready" if ok else "problems found"))
    return EXIT_OK if ok else EXIT_VALIDATION


def _peer_cache(args: argparse.Namespace, store: FleetState) -> int:
    from . import peer_cache

    state = store.load()
    if args.peer_cache_action == "status":
        print(json.dumps(peer_cache.status(state), indent=2))
        return EXIT_OK
    if not args.target:
        raise ValidationError(f"{args.peer_cache_action} needs a {'node' if args.peer_cache_action == 'address' else 'PoP'} name")
    if args.peer_cache_action == "address":
        candidate = peer_cache.set_address(state, args.target, args.ipv4, args.ipv6)
    else:
        candidate = peer_cache.set_enabled(state, args.target, args.peer_cache_action == "enable")
    store.validate(candidate, require_secrets=False)
    store._write(candidate)
    print(json.dumps(peer_cache.status(candidate), indent=2))
    print("Run `apply-config` to deploy the change.", file=sys.stderr)
    return EXIT_OK


def _key_exchange(args: argparse.Namespace, store: FleetState) -> int:
    from . import key_exchange

    state = store.load()
    if args.key_exchange_action == "status":
        print(json.dumps(key_exchange.status(state), indent=2))
        return EXIT_OK
    if not args.direction or not args.value:
        raise ValidationError("set needs a direction and a value, for example `key-exchange set visitors classic`")
    candidate = key_exchange.change(state, args.direction, args.value, args.node)
    store.validate(candidate, require_secrets=False)
    store._write(candidate)
    print(json.dumps(key_exchange.status(candidate), indent=2))
    print("Run `apply-config` to deploy the change.", file=sys.stderr)
    return EXIT_OK


def _cache_tier(args: argparse.Namespace, store: FleetState) -> int:
    from . import cache_tier

    state = store.load()
    if args.cache_tier_action == "status":
        print(json.dumps(cache_tier.status(state), indent=2))
        return EXIT_OK
    if not args.node:
        raise ValidationError(f"{args.cache_tier_action} needs the name of an edge host")
    candidate = cache_tier.change(state, args.node, args.cache_tier_action == "add")
    store.validate(candidate, require_secrets=False)
    store._write(candidate)
    print(json.dumps(cache_tier.status(candidate), indent=2))
    print("Run `apply-config` to deploy the change.", file=sys.stderr)
    return EXIT_OK


def execute(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    output_dir = Path(args.output_dir)
    store = FleetState(state_dir, dry_run=args.dry_run)
    config = _config(args)

    if args.command == "doctor":
        return _doctor(args, store)
    if args.command == "control":
        with store.locked(exclusive=getattr(args, "control_action", "") not in {"status"}):
            if args.control_action in {"add-standby", "refresh-ingress"} and not args.dry_run:
                from .engine import FleetEngine, ha_action

                engine = FleetEngine(state_dir, Path(args.repo_root), output_dir, say=lambda m: print(m, flush=True), transport=getattr(args, "transport", None))
                options = {k: v for k, v in vars(args).items() if k in {"name", "ssh_port", "ssh_user", "replication_address", "active_replication_address",
                                                                       "ingress_certificate", "ingress_key", "public_ipv6", "region", "bind_ipv4", "bind_ipv6"}}
                if args.control_action == "add-standby":
                    options |= {"host": args.host, "edge_wait": args.edge_timeout}
                print(json.dumps(ha_action(engine, args.control_action, **options), indent=2))
                return EXIT_OK
            runner = None
            if (state_dir / "ssh" / "targets.json").exists() and args.ssh_command == " ".join(control_cli.DEFAULT_SSH):
                from .engine import VaultRunner
                from .ssh import SshTransport, load_targets

                runner = VaultRunner(getattr(args, "transport", None) or SshTransport(state_dir), load_targets(state_dir), args.deploy_dir)
            print(json.dumps(control_cli.execute(args, store, output_dir, runner=runner), indent=2))
        return EXIT_OK

    reads = args.command in {"list-nodes", "show-start-order", "status", "security"} or (args.command == "topology" and args.topology_action in design_cli.READ_ONLY)
    with store.locked(exclusive=not reads):
        if args.command in ENGINE_COMMANDS:
            return _engine_command(args, store, output_dir)
        if args.command == "setup":
            return _setup(args, store, output_dir, config)
        if args.command == "peer-cache":
            return _peer_cache(args, store)
        if args.command == "key-exchange":
            return _key_exchange(args, store)
        if args.command == "cache-tier":
            return _cache_tier(args, store)
        if args.command == "init":
            values = config.get("global", config)
            operator = args.operator_domain or values.get("operator_domain")
            platform = args.platform_domain or values.get("platform_domain")
            release = args.release or values.get("release")
            if not args.non_interactive:
                operator = _prompt(operator, "Operator domain")
                platform = _prompt(platform, "Platform domain")
                release = _prompt(release, "Exact release tag or commit")
            if not all((operator, platform, release)):
                raise ValidationError("operator_domain, platform_domain, and release are required")
            state = store.init(
                {
                    "operator_domain": operator,
                    "platform_domain": platform,
                    "release": release,
                    "acme_email": args.acme_email or values.get("acme_email", ""),
                    "management_networks": values.get("management_networks", []),
                    "ipv6": args.dual_stack or bool(values.get("ipv6", False)),
                }
            )
            print(json.dumps({"status": "initialized", "state_dir": str(state_dir), "generation": state["metadata"]["generation"]}))
            return EXIT_OK

        state = store.load()
        if args.command == "add-node":
            state = store.add_node(state, _node_payload(args, config))
            print(json.dumps({"status": "added", "node": args.node or config.get("name")}))
        elif args.command == "update-node":
            changes = _node_payload(args, config, update=True)
            if "extra_env" in changes and args.node in state["nodes"]:
                extra = dict(state["nodes"][args.node].get("extra_env", {}))
                extra.update(changes["extra_env"])
                changes["extra_env"] = extra
            state = store.update_node(state, args.node, changes)
            print(json.dumps({"status": "updated", "node": args.node}))
        elif args.command == "configure-edge-registration":
            if args.node not in state["nodes"]:
                raise ValidationError(f"Unknown node: {args.node}")
            if state["nodes"][args.node]["role"] not in {"edge", "dns-edge", "hub"}:
                raise ValidationError("Edge registration is valid only for edge-capable nodes and hubs")
            from uuid import UUID

            try:
                edge_id = str(UUID(args.edge_id))
            except ValueError as exc:
                raise ValidationError("--edge-id must be a valid UUID") from exc
            if args.bootstrap_token_stdin:
                token = sys.stdin.read().rstrip("\r\n")
            else:
                token_path = Path(args.bootstrap_token_file)
                token = token_path.read_text(encoding="utf-8").rstrip("\r\n")
            if not token:
                raise ValidationError("Bootstrap token must not be empty")
            current = state["nodes"][args.node]
            extra = dict(current.get("extra_env", {}))
            extra.pop("EDGE_BOOTSTRAP_TOKEN", None)
            extra["EDGE_ID"] = edge_id
            state = store.update_node(state, args.node, {"extra_env": extra})
            store.write_secret("edge-bootstrap-token", token, node=args.node)
            print(json.dumps({"status": "configured", "node": args.node, "edge_id": edge_id}))
        elif args.command == "clear-edge-bootstrap-token":
            if args.node not in state["nodes"]:
                raise ValidationError(f"Unknown node: {args.node}")
            current = state["nodes"][args.node]
            extra = dict(current.get("extra_env", {}))
            if "EDGE_BOOTSTRAP_TOKEN" in extra:
                extra.pop("EDGE_BOOTSTRAP_TOKEN", None)
                state = store.update_node(state, args.node, {"extra_env": extra})
            store.delete_secret("edge-bootstrap-token", node=args.node)
            print(json.dumps({"status": "cleared", "node": args.node}))
        elif args.command == "set-secret":
            if args.node:
                if args.node not in state["nodes"]:
                    raise ValidationError(f"Unknown node: {args.node}")
                if args.secret not in NODE_SECRET_NAMES:
                    raise ValidationError(f"Unsupported node secret: {args.secret}")
            elif args.secret not in GLOBAL_SECRET_NAMES | OPTIONAL_GLOBAL_SECRET_NAMES:
                raise ValidationError(f"Unsupported global secret: {args.secret}")
            value = Path(args.from_file).read_text(encoding="utf-8").rstrip("\r\n")
            store.write_secret(args.secret, value, node=args.node)
            print(json.dumps({"status": "stored", "secret": args.secret, "node": args.node}))
        elif args.command == "remove-node":
            _confirm(args, f"Remove node {args.node} from fleet state")
            store.remove_node(state, args.node)
            print(json.dumps({"status": "removed", "node": args.node}))
        elif args.command == "list-nodes":
            rows = [
                {
                    "name": node["name"],
                    "role": node["role"],
                    "region": node["region"],
                    "location": node["location"],
                    "pop": node.get("pop", node["name"]),
                    "provider": node.get("provider"),
                    "hostname": node["hostname"],
                    "public_ipv4": node["public_ipv4"],
                    "enabled": node["enabled"],
                    "draining": node["draining"],
                }
                for node in sorted(state["nodes"].values(), key=lambda item: item["name"])
            ]
            print(json.dumps(rows, indent=2))
        elif args.command == "status":
            _status(state, output_dir, as_json=args.json)
        elif args.command == "configure-monitoring":
            store.configure_feature(state, "monitoring", {"mode": args.mode, "host": args.host})
            print(json.dumps({"status": "configured", "feature": "monitoring", "mode": args.mode}))
        elif args.command == "configure-hub-telemetry":
            store.configure_feature(state, "hub_telemetry", {"mode": args.mode})
            print(json.dumps({"status": "configured", "feature": "hub_telemetry", "mode": args.mode, "next": "run apply-config"}))
        elif args.command == "configure-logs":
            store.configure_feature(
                state, "logs", {"mode": args.mode, "host": args.host, "endpoint": args.endpoint}
            )
            print(json.dumps({"status": "configured", "feature": "logs", "mode": args.mode}))
        elif args.command == "configure-backups":
            store.configure_feature(
                state,
                "backups",
                {"mode": args.mode, "repository": args.repository, "region": args.region},
            )
            print(json.dumps({"status": "configured", "feature": "backups", "mode": args.mode}))
        elif args.command == "configure-database":
            store.configure_feature(state, "databases", {
                "target": args.target, "mode": args.mode, "host": args.host, "port": args.port, "database": args.database,
                "username": args.username, "sslmode": args.sslmode, "ca_file": args.ca_file, "clear_ca": args.clear_ca,
            })
            print(json.dumps({"status": "configured", "feature": "databases", "target": args.target, "mode": args.mode,
                              "next": "set-secret the password if the database is remote, then render and upgrade the control node"
                              if args.mode == "remote" else "render and upgrade the control node"}))
        elif args.command == "configure-rollout":
            changes = {k: getattr(args, k) for k in ("mode", "drain", "parallel_total", "pop_share_percent", "soak_seconds", "error_rate_percent", "p95_latency_ms", "store_lag_seconds")
                       if getattr(args, k) is not None}
            settings = rollout.normalize_settings({**state["features"].get("rollout", {}), **changes})
            store.configure_feature(state, "rollout", settings)
            print(json.dumps({"status": "configured", "feature": "rollout", "settings": settings}))
        elif args.command == "configure-origin-probe":
            store.configure_feature(state, "origin_probe", {"mode": args.mode})
            print(json.dumps({"status": "configured", "feature": "origin_probe", "mode": args.mode}))
        elif args.command == "configure-upload-scanner":
            store.configure_feature(state, "upload_scanner", {"mode": args.mode})
            print(json.dumps({"status": "configured", "feature": "upload_scanner", "mode": args.mode}))
        elif args.command == "configure-object-store":
            settings = {"mode": args.mode}
            for field in ("endpoint", "bucket", "region"):
                if getattr(args, field):
                    settings[field] = getattr(args, field)
            if args.virtual_host_style:
                settings["path_style"] = False
            state = store.configure_feature(state, "object_store", settings)
            note = "render and upgrade the control node"
            if args.mode == "external":
                note = "store the service keys with set-secret (object-store-external-access-key and object-store-external-secret-key), then apply-config"
            elif args.mode == "distributed":
                note = "run apply-config: the object-store nodes start first, then the control nodes get the balancer"
            print(json.dumps({"status": "configured", "feature": "object_store", "mode": args.mode, "masters": state["features"]["object_store"].get("masters"), "next": note}))
        elif args.command == "configure-dns-distribution":
            settings = {}
            if args.mode:
                settings["mode"] = args.mode
            if args.packet_cache_entries is not None:
                settings["packet_cache_entries"] = args.packet_cache_entries
            if args.packet_cache_max_ttl is not None:
                settings["packet_cache_max_ttl"] = args.packet_cache_max_ttl
            if not settings:
                raise ValidationError("Give --mode, --packet-cache-entries or --packet-cache-max-ttl")
            state = store.configure_feature(state, "dns_distribution", settings)
            section = state["features"]["dns_distribution"]
            note = "run apply-config: the control node and every DNS node are redeployed"
            if section["mode"] == "lightning_stream":
                note = ("run apply-config. Then run a global DNS reconcile (Infrastructure, DNS primary) so the zones are written to the LMDB primary. "
                        "For an external object store, first store the read-only node key pair with set-secret (dns-lightning-reader-access-key and dns-lightning-reader-secret-key)")
            print(json.dumps({"status": "configured", "feature": "dns_distribution", **section, "next": note}))
        elif args.command in {"render", "validate"}:
            renderer = Renderer(Path(args.repo_root), store, output_dir, dry_run=args.dry_run)
            store.validate(state, require_secrets=not args.dry_run)
            if args.command == "render":
                paths = renderer.render(state, node_name=args.node)
                if not args.dry_run:
                    with store.transaction() as candidate:
                        candidate["metadata"]["last_successful_render"] = utc_now()
                print(json.dumps({"status": "rendered", "bundles": [str(path) for path in paths]}))
            else:
                # Render to a disposable directory to exercise Compose filtering and minimal environments.
                if args.dry_run:
                    renderer.render(state, node_name=args.node)
                else:
                    import tempfile

                    with tempfile.TemporaryDirectory(dir=state_dir) as tmp:
                        Renderer(Path(args.repo_root), store, Path(tmp), dry_run=False).render(state, node_name=args.node)
                with store.transaction() as candidate:
                    candidate["metadata"]["last_successful_validation"] = utc_now()
                print(json.dumps({"status": "valid"}))
        elif args.command == "show-start-order":
            print(json.dumps(Renderer.start_order(state), indent=2))
        elif args.command == "adopt-existing":
            env = parse_env(Path(args.env_file))
            if not store.exists():
                raise StateError("Initialize fleet state before adopting an existing node")
            payload = {
                "name": args.node,
                "role": args.role,
                "region": args.region,
                "location": args.location,
                "hostname": args.hostname,
                "public_ipv4": args.public_ipv4,
                "public_ipv6": args.public_ipv6,
                "bind_ipv4": args.bind_ipv4,
                "bind_ipv6": args.bind_ipv6,
                "monitor_ipv4": args.monitor_ipv4,
                "monitor_ipv6": args.monitor_ipv6,
                "log_ipv4": args.log_ipv4,
                "log_ipv6": args.log_ipv6,
                "extra_env": {k: v for k, v in env.items() if k not in secret_env_names()},
            }
            state = store.add_node(state, payload)
            import_secret_env(store, args.node, args.role, env)
            print(json.dumps({"status": "adopted", "node": args.node}))
        elif args.command == "rotate-secret":
            if args.node:
                if args.secret not in NODE_SECRET_NAMES:
                    raise ValidationError(f"Unsupported node secret: {args.secret}")
                if args.node not in state["nodes"]:
                    raise ValidationError(f"Unknown node: {args.node}")
                if args.secret == "pdns-db-password":
                    if state["nodes"][args.node]["role"] != "control":
                        raise ValidationError("pdns-db-password is valid only for the control node, which runs the DNS primary")
                    if args.phase == "prepare":
                        _confirm(args, f"Prepare a local PowerDNS PostgreSQL password rotation for {args.node}")
                        store.prepare_secret_rotation(args.secret, node=args.node)
                    elif args.phase == "commit":
                        _confirm(
                            args,
                            f"Commit the PowerDNS PostgreSQL password after reconcile-pdns-password.sh succeeded on {args.node}",
                        )
                        store.commit_secret_rotation(args.secret, node=args.node)
                    else:
                        _confirm(args, f"Abort the pending PowerDNS PostgreSQL password rotation for {args.node}")
                        store.abort_secret_rotation(args.secret, node=args.node)
                else:
                    if args.phase != "prepare":
                        raise ValidationError("commit and abort phases are used only for pdns-db-password")
                    _confirm(args, f"Rotate {args.secret} for {args.node}")
                    store.rotate_secret(args.secret, node=args.node)
            else:
                if args.phase != "prepare":
                    raise ValidationError("commit and abort phases require --node and pdns-db-password")
                _confirm(args, f"Rotate global secret {args.secret}")
                store.rotate_secret(args.secret)
            print(
                json.dumps(
                    {
                        "status": args.phase if args.secret == "pdns-db-password" and args.node else "rotated",
                        "secret": args.secret,
                        "node": args.node,
                    }
                )
            )
        else:  # pragma: no cover
            raise ValidationError(f"Unsupported command: {args.command}")
    return EXIT_OK


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise ValidationError(f"Invalid env line {number} in {path}")
        key, value = stripped.split("=", 1)
        value = value.strip()
        if value.startswith("'"):
            if not re.fullmatch(r"'(?:\\'|[^'])*'", value):
                raise ValidationError(f"Invalid single-quoted env value on line {number}")
            value = value[1:-1].replace("\\'", "'")
        elif value.startswith('"'):
            if not re.fullmatch(r'"(?:\\.|[^"\\])*"', value):
                raise ValidationError(f"Invalid double-quoted env value on line {number}")
            value = re.sub(r'\\([\\"nrt$])', lambda match: {"n": "\n", "r": "\r", "t": "\t"}.get(match[1], match[1]), value[1:-1])
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        if key in values:
            raise ValidationError(f"Duplicate env key on line {number}")
        values[key] = value
    return values


def secret_env_names() -> set[str]:
    return {
        "APP_KEY",
        "EDGE_ARTIFACT_SIGNING_KEY",
        "CONTROL_DB_PASSWORD",
        "REDIS_PASSWORD",
        "PDNS_DB_PASSWORD",
        "PDNS_API_KEY",
        "EDGE_STATUS_TOKEN",
        "CLICKHOUSE_PASSWORD",
        "CLICKHOUSE_INGEST_PASSWORD",
        "CLICKHOUSE_READER_PASSWORD",
        "CLICKHOUSE_ZONES_PASSWORD",
        "GRAFANA_ADMIN_PASSWORD",
        "GRAFANA_CLICKHOUSE_PASSWORD",
        "GRAFANA_POSTGRES_PASSWORD",
    }


def import_secret_env(store: FleetState, node: str, role: str, env: dict[str, str]) -> None:
    global_map = {
        "APP_KEY": "app-key",
        "EDGE_ARTIFACT_SIGNING_KEY": "artifact-signing-key",
        "CONTROL_DB_PASSWORD": "control-db-password",
        "REDIS_PASSWORD": "valkey-password",
        "CLICKHOUSE_PASSWORD": "clickhouse-password",
        "CLICKHOUSE_INGEST_PASSWORD": "clickhouse-ingest-password",
        "CLICKHOUSE_READER_PASSWORD": "clickhouse-reader-password",
        "CLICKHOUSE_ZONES_PASSWORD": "clickhouse-zones-password",
        "GRAFANA_ADMIN_PASSWORD": "grafana-admin-password",
        "GRAFANA_CLICKHOUSE_PASSWORD": "grafana-clickhouse-password",
        "GRAFANA_POSTGRES_PASSWORD": "grafana-postgres-password",
    }
    node_map = {
        "PDNS_DB_PASSWORD": "pdns-db-password",
        "PDNS_API_KEY": "pdns-api-key",
        "EDGE_STATUS_TOKEN": "edge-status-token",
    }
    if env.get("APP_KEY") and not env.get("EDGE_ARTIFACT_SIGNING_KEY"):
        # Without a key of its own the installation signs with APP_KEY, and its edges trust only that. A new value would make them refuse updates.
        env = {**env, "EDGE_ARTIFACT_SIGNING_KEY": env["APP_KEY"]}
        print(f"{node}: this installation signs artifacts with APP_KEY. Fleet keeps that, so the edges go on. Give the signing key a value of its own with docs/operations/signing-key-rotation.md.", file=sys.stderr)
    for key, name in global_map.items():
        if env.get(key):
            path = store.secret_path(name)
            from .common import atomic_write

            atomic_write(path, env[key] + "\n", 0o600)
    for key, name in node_map.items():
        if env.get(key):
            path = store.secret_path(name, node=node)
            from .common import atomic_write

            atomic_write(path, env[key] + "\n", 0o600)


def _passphrase(*, confirm: bool) -> str:
    import getpass
    import os

    if os.environ.get(PASSPHRASE_ENV):
        return os.environ[PASSPHRASE_ENV]
    if os.environ.get(PASSPHRASE_FILE_ENV):
        return Path(os.environ[PASSPHRASE_FILE_ENV]).read_text(encoding="utf-8").rstrip("\r\n")
    if not sys.stdin.isatty():
        raise StateError(f"Set {PASSPHRASE_ENV} or {PASSPHRASE_FILE_ENV} to unlock the fleet vault")
    value = getpass.getpass("Fleet vault passphrase: ")
    if confirm and getpass.getpass("Repeat passphrase: ") != value:
        raise ValidationError("The passphrases do not match")
    return value


def _vault_restore(args: argparse.Namespace, vault_path: Path) -> int:
    from .vault_backup import restic_env, restore_vault

    password = Path(args.password_file).read_text(encoding="utf-8").rstrip("\r\n")
    restore_vault(vault_path, restic_env(args.repository, password), args.snapshot)
    Vault(vault_path, _passphrase(confirm=False)).unlock()
    print(json.dumps({"status": "restored", "vault": str(vault_path)}))
    return EXIT_OK


def _engine_command(args: argparse.Namespace, store: FleetState, output_dir: Path) -> int:
    """Run an engine command with a step bar on a terminal (plain step lines elsewhere); the first Ctrl+C stops after the current step."""
    import contextlib

    from .progress import BarWriter, TerminalBar, Tracker, graceful_stop

    if getattr(args, "tracker", None) is not None:  # Fleet web: the job page draws the steps and collects the output
        return _engine_command_body(args, store, output_dir, args.tracker)
    tracker = Tracker()
    bar = TerminalBar(sys.stdout, sys.stdout.isatty())
    tracker.listeners.append(bar)
    with contextlib.redirect_stdout(BarWriter(bar, sys.stdout)), graceful_stop(tracker):  # type: ignore[type-var]
        try:
            return _engine_command_body(args, store, output_dir, tracker)
        finally:
            bar.close()


def _node_lifecycle(args: argparse.Namespace, engine: Any) -> int:
    from . import management

    ops = engine.node_lifecycle_ops()
    action = args.node_action
    if action == "rollback":
        _confirm(args, "Undo the last unfinished node change and activate the inventory from before it")
        print(json.dumps(ops.rollback()))
        return EXIT_OK
    if action == "nameservers" and args.address:
        if args.ns1 or args.ns2:
            raise ValidationError("nameservers takes --ns1 and --ns2, or --address with --nodes or --forget, not both")
        if bool(args.nodes) == bool(args.forget):
            raise ValidationError("nameservers --address needs --nodes a,b to record the DNS nodes that serve it, or --forget to drop it")
        names = [n.strip() for n in args.nodes.split(",") if n.strip()] if args.nodes else None
        _confirm(args, f"Forget the anycast address {args.address}" if args.forget else f"Record that {', '.join(names or [])} serve the anycast address {args.address}")
        print(json.dumps(ops.set_shared_address(args.address, names, forget=args.forget)))
        return EXIT_OK
    if action == "nameservers":
        if not (args.ns1 and args.ns2):
            raise ValidationError("nameservers needs --ns1 and --ns2")
        _confirm(args, f"Record ns1 at {args.ns1} and ns2 at {args.ns2}")
        print(json.dumps(ops.set_nameservers(args.ns1, args.ns2, check=management.check_name)))
        return EXIT_OK
    if not args.node:
        raise ValidationError(f"node {action} needs --node")
    if action == "status":
        print(json.dumps(ops.status(args.node), indent=2))
        return EXIT_OK
    change = args.change if action == "plan" else action
    if not change:
        raise ValidationError("node plan needs --change add, remove or change-role")
    if args.drain_seconds is not None and not 0 <= args.drain_seconds <= 86400:
        raise ValidationError("--drain-seconds must be between 0 and 86400")
    plan = ops.plan(change, args.node, args.role)
    print("\n".join(plan.describe()))
    if plan.refusal:
        return EXIT_VALIDATION
    if action == "plan":
        return EXIT_OK
    _confirm(args, f"{change.capitalize()} node {args.node}" + (f" to {args.role}" if change == "change-role" else ""))
    if change == "add":
        result = ops.add(args.node, country=args.country, continent=args.continent)
    elif change == "remove":
        result = ops.remove(args.node, drain_seconds=args.drain_seconds)
    else:
        result = ops.change_role(args.node, args.role, country=args.country, continent=args.continent, drain_seconds=args.drain_seconds)
    print(json.dumps(result))
    return EXIT_OK


def _clickhouse(args: argparse.Namespace, engine: Any) -> int:
    ops = engine.clickhouse_ops()
    action = args.clickhouse_action
    if action == "status":
        print(json.dumps(ops.status(), sort_keys=True))
        return EXIT_OK
    if action == "rollback":
        _confirm(args, "Roll back the last ClickHouse change")
        print(json.dumps(ops.rollback(), sort_keys=True))
        return EXIT_OK
    if action == "configure":
        if args.memory_mb is None:
            raise ValidationError("clickhouse configure needs --memory-mb")
        print(json.dumps({"status": "configured", "memory_mb": ops.configure(args.memory_mb), "next": "run apply-config"}, sort_keys=True))
        return EXIT_OK
    if action == "cold-storage":
        if not args.cold_mode:
            raise ValidationError("clickhouse cold-storage needs --cold-mode enabled or disabled")
        settings = None
        if args.cold_mode == "enabled":
            settings = {name: value for name, value in (("endpoint", args.endpoint), ("region", args.region), ("after_days", args.after_days)) if value is not None}
        _confirm(args, f"Turn ClickHouse cold storage {'on' if settings is not None else 'off'}")
        print(json.dumps(ops.cold_storage(settings), sort_keys=True))
        return EXIT_OK
    change = args.change if action == "plan" else action
    if not change:
        raise ValidationError("clickhouse plan needs --change")
    plan = ops.plan(change, args.member, other=args.with_node, shard=args.shard, keeper_nodes=args.keeper, failed=args.failed)
    for line in plan.describe():
        print(line, file=sys.stderr if action != "plan" else sys.stdout)
    if action == "plan":
        return EXIT_OK if not plan.refusal else EXIT_VALIDATION
    if plan.refusal:
        raise ValidationError(plan.refusal)
    _confirm(args, f"ClickHouse {action} {args.member or ''}".strip())
    if action == "enable":
        result = ops.enable(args.keeper)
    elif action == "disable":
        result = ops.disable()
    elif action == "add":
        result = ops.add(args.member, shard=args.shard)
    elif action == "remove":
        result = ops.remove(args.member, failed=args.failed)
    else:
        result = ops.replace(args.member, args.with_node, failed=args.failed)
    print(json.dumps(result, sort_keys=True))
    return EXIT_OK


def _monitoring(args: argparse.Namespace, engine: Any) -> int:
    ops = engine.monitoring_ops()
    action = args.monitoring_action
    if action == "status":
        print(json.dumps(ops.status(), sort_keys=True))
        return EXIT_OK
    if action == "configure":
        chosen = {name: value for name, value in (("regional_retention_days", args.retention_days), ("regional_retention_gb", args.retention_gb),
                                                  ("regional_memory_mb", args.regional_memory_mb), ("central_memory_mb", args.central_memory_mb)) if value is not None}
        if not chosen:
            raise ValidationError("monitoring configure needs --retention-days, --retention-gb, --regional-memory-mb or --central-memory-mb")
        print(json.dumps({"status": "configured", "settings": ops.configure(chosen), "next": "run apply-config"}, sort_keys=True))
        return EXIT_OK
    if action == "rollback":
        _confirm(args, "Roll back the last monitoring change")
        print(json.dumps(ops.rollback(), sort_keys=True))
        return EXIT_OK
    change = args.change if action == "plan" else action
    if change == "move":
        return _monitoring_move(args, ops, show_only=action == "plan")
    if not change or not args.service:
        raise ValidationError(f"monitoring {action} needs --service" + (" and --change" if action == "plan" else ""))
    if change != "disable" and not args.member:
        raise ValidationError(f"monitoring {action} needs --member")
    plan = ops.plan(change, args.service, args.member, other=args.with_node, region=args.region)
    for line in plan.describe():
        print(line, file=sys.stderr if action != "plan" else sys.stdout)
    if action == "plan":
        return EXIT_OK if not plan.refusal else EXIT_VALIDATION
    if plan.refusal:
        raise ValidationError(plan.refusal)
    _confirm(args, f"{change.capitalize()} the {args.service} monitoring member {args.member or args.region or ''}".rstrip())
    if change == "add":
        result = ops.add(args.service, args.member, region=args.region)
    elif change == "remove":
        result = ops.remove(args.service, args.member)
    elif change == "replace":
        result = ops.replace(args.service, args.member, args.with_node)
    else:
        result = ops.disable(args.service, region=args.region)
    print(json.dumps(result, sort_keys=True))
    return EXIT_OK


def _monitoring_move(args: argparse.Namespace, ops: Any, *, show_only: bool) -> int:
    if not args.member:
        raise ValidationError("monitoring move needs --member, the node that takes the monitoring stack")
    plan = ops.plan_move(args.member, failed=args.failed)
    for line in plan.describe():
        print(line, file=sys.stdout if show_only else sys.stderr)
    if show_only:
        return EXIT_OK if not plan.refusal else EXIT_VALIDATION
    if plan.refusal:
        raise ValidationError(plan.refusal)
    _confirm(args, f"Move monitoring to {args.member}; its history is not copied")
    print(json.dumps(ops.move(args.member, failed=args.failed, dns_ready=args.dns_ready), sort_keys=True))
    return EXIT_OK


def _object_store(args: argparse.Namespace, engine: Any) -> int:
    ops = engine.object_store_ops()
    action = args.object_store_action
    if action == "status":
        print(json.dumps(ops.status(), indent=2))
        return EXIT_OK
    if action == "rollback":
        _confirm(args, "Restore the inventory from before the last object store change and activate it")
        print(json.dumps(ops.rollback()))
        return EXIT_OK
    change = args.change if action == "plan" else action
    if not args.node:
        raise ValidationError(f"object-store {action} needs --node")
    if change == "replace" and not args.with_node:
        raise ValidationError("replace needs --with-node, the node that takes its place")
    plan = ops.plan(change, args.node, args.with_node)
    print("\n".join(plan.describe()))
    if plan.refusal:
        return EXIT_VALIDATION
    if action == "plan":
        return EXIT_OK
    _confirm(args, f"{change.capitalize()} object-store node {args.node}" + (f" with {args.with_node}" if change == "replace" else ""))
    if change == "add":
        result = ops.add(args.node)
    elif change == "remove":
        result = ops.remove(args.node)
    else:
        result = ops.replace(args.node, args.with_node, failed=args.failed)
    print(json.dumps(result))
    return EXIT_OK


def _network(args: argparse.Namespace, engine: Any) -> int:
    ops = engine.network_ops()
    action = args.network_action
    options = {"range4": args.range4, "range6": args.range6, "port": args.port,
               "encrypt": None if args.encrypt is None else args.encrypt == "on"}
    if action == "status":
        result = ops.status()
        if args.json:
            print(json.dumps(result, indent=2))
        elif not result["enabled"]:
            print("The private network is off. `network plan` shows what it would do.")
        else:
            for link in result["links"]:
                seen = f", last handshake {link['handshake']} s ago" if link["handshake"] is not None else ""
                print(f"{'FAIL' if link['problem'] else 'OK'}  {' <-> '.join(link['nodes'])}: {link['path'] or 'no path'}{seen}" + (f". {link['problem']}" if link["problem"] else ""))
        return EXIT_EXTERNAL if any(link["problem"] for link in result["links"]) else EXIT_OK
    if action in {"plan", "apply"}:
        plan, _ = ops.plan(**options)
        print("\n".join(plan.describe()))
        if plan.refusals:
            return EXIT_VALIDATION
        if action == "plan":
            return EXIT_OK
        _confirm(args, "Set up these paths and move the services onto them")
        print(json.dumps(ops.apply(**options)))
        return EXIT_OK
    if action == "rotate":
        _confirm(args, "Give the tunnels new keys, one node at a time")
        print(json.dumps(ops.rotate(args.node)))
    elif action == "rollback":
        _confirm(args, "Return to the network configuration from before the last change")
        print(json.dumps(ops.rollback()))
    else:
        _confirm(args, "Turn the private network off and move the services back")
        print(json.dumps(ops.disable()))
    return EXIT_OK


def _database(args: argparse.Namespace, engine: Any) -> int:
    ops = engine.database_ops()
    action = args.database_action
    if action == "status":
        print(json.dumps(ops.status(), indent=2))
        return EXIT_OK
    if action == "rollback":
        _confirm(args, "Undo the database change that did not finish")
        print(json.dumps(ops.rollback()))
        return EXIT_OK
    if action == "pooler":
        if not args.mode:
            raise ValidationError("database pooler needs --mode enabled or disabled")
        _confirm(args, f"Turn connection pooling {'on' if args.mode == 'enabled' else 'off'}; the application services restart")
        print(json.dumps(ops.set_pooler(args.mode == "enabled")))
        return EXIT_OK
    change = args.change if action == "plan" else action
    if not change:
        raise ValidationError("database plan needs --change")
    if change in {"add-replica", "remove-replica", "replace"} and not args.node:
        raise ValidationError(f"database {change} needs --node")
    if change == "replace" and not args.with_node:
        raise ValidationError("replace needs --with-node, the node that takes its place")
    plan = ops.plan(change, args.node, args.with_node)
    print("\n".join(plan.describe()))
    if plan.refusal:
        return EXIT_VALIDATION
    if action == "plan":
        return EXIT_OK
    _confirm(args, f"Run the database change {change}")
    engine.sync_network()
    if change == "replace":
        result = ops.replace(args.node, args.with_node)
    elif change in {"add-replica", "remove-replica"}:
        result = getattr(ops, change.replace("-", "_"))(args.node)
    else:
        result = getattr(ops, change)()
    print(json.dumps(result))
    return EXIT_OK


def _database_recovery(args: argparse.Namespace, engine: Any) -> int:
    ops = engine.recovery_ops()
    action = args.recovery_action

    def done(result: Any) -> int:
        print(json.dumps(result, indent=2))
        return EXIT_OK

    def required(option: str, value: Any) -> Any:
        if not value:
            raise ValidationError(f"database-recovery {action} needs {option}")
        return value

    if action == "status":
        return done(ops.status())
    if action == "configure":
        kind = "path" if args.repository_directory else ("s3" if args.s3_endpoint or args.s3_bucket else None)
        repository = {"type": kind, "endpoint": args.s3_endpoint, "bucket": args.s3_bucket, "region": args.s3_region,
                      "uri_style": args.s3_uri_style, "path": args.repository_directory or args.repository_path}
        entry = ops.settings({"repository": repository, "keep_days": args.keep_days, "full_days": args.full_days,
                              "queue_max_mib": args.queue_max_mib, "bandwidth_mib": args.bandwidth_mib, "trial_hours": args.trial_hours})
        print("\n".join(ops.plan_configure(entry)))
        if args.plan_only:
            return EXIT_OK
        _confirm(args, "Turn database recovery on")
        return done(ops.configure(entry))
    if action == "disable":
        _confirm(args, "Turn database recovery off; PostgreSQL restarts once and no further log is stored")
        return done(ops.disable())
    if action == "backup":
        return done(ops.backup(args.backup_type))
    if action == "restore-point":
        return done(ops.restore_point(required("--name", args.name)))
    if action == "trial":
        return done(ops.trial())
    if action == "publish":
        return done(ops.publish())
    if action == "finish":
        _confirm(args, "Finish the switch that was cut off")
        return done(ops.finish())
    if action == "undo":
        _confirm(args, "Return to the database as it was before the switch")
        return done(ops.undo())
    if action == "remove":
        database = required("--database", args.database)
        _confirm(args, f"Remove the database {database}")
        return done(ops.remove(database))
    if args.at and args.point:
        raise ValidationError("Give --time or --point, not both")
    if action == "prepare":
        plan = ops.prepare(at=args.at, point=args.point)
        print("\n".join(ops.describe(plan)))
        return EXIT_OK
    if action == "restore":
        plan = ops.prepare(at=args.at, point=args.point)
        print("\n".join(ops.describe(plan)))
        if args.non_interactive and not args.yes:
            print(f"Nothing is switched. To switch: database-recovery switch --database {plan['database']}")
            return EXIT_OK
        try:
            _confirm(args, "Switch the control database to this restored copy")
        except ValidationError:
            ops.remove(plan["database"])
            raise
        return done(ops.switch(plan["database"]))
    if action == "switch":
        database = required("--database", args.database)
        _confirm(args, f"Switch the control database to {database}; the current one is kept")
        return done(ops.switch(database, without_live=args.without_live))
    name = required("--domain", args.domain)
    database, prepared = args.database, None
    if not database:
        if not (args.at or args.point):
            raise ValidationError("database-recovery domain needs --time, --point or --database")
        database = prepared = ops.prepare(at=args.at, point=args.point)["database"]
    try:
        preview = ops.domain(name, database)
        print(json.dumps(preview, indent=2))
        if args.plan_only:
            return EXIT_OK
        _confirm(args, f"Put {name} back from {database}; nothing else changes")
        return done(ops.domain(name, database, apply=True))
    finally:
        if prepared:
            ops.remove(prepared)


def _engine_command_body(args: argparse.Namespace, store: FleetState, output_dir: Path, tracker: Any) -> int:
    from . import management
    from .engine import ControlActions, FleetEngine

    engine = FleetEngine(store.state_dir, Path(args.repo_root), output_dir, say=tracker.line, progress=tracker, transport=getattr(args, "transport", None))

    def outcome(out: Any) -> int:
        report = {"ok": out.ok, "failed": out.failed, "detail": out.detail, "rolled_back": out.rolled_back, "steps_done": len(out.done)}
        if getattr(out, "halted", False):
            report |= {"halted": True, "next": "see `rollout status`; fix the cause and run `rollout resume`, or run `rollout rollback`"}
        print(json.dumps(report))
        return EXIT_OK if out.ok else EXIT_EXTERNAL

    if args.command == "test-connection":
        names = args.node or sorted(engine.state()["nodes"])
        failed = 0
        for name in names:
            try:
                engine.test_connection(name)
                print(json.dumps({"node": name, "connected": True}))
            except FleetError as exc:
                from .web import explain_ssh

                failed += 1
                title, advice = explain_ssh(str(exc), name, name)
                print(json.dumps({"node": name, "connected": False, "problem": title, "fix": advice}))
        return EXIT_OK if not failed else EXIT_EXTERNAL
    if args.command == "ssh-defaults":
        print(json.dumps({"saved": engine.ensure_targets(user=args.ssh_user, port=args.ssh_port)}))
        return EXIT_OK
    if args.command == "dns-names":
        records, glue = engine.dns_names()
        if args.standby_address:
            records = management.ha_records(engine.state(), args.standby_name, args.standby_address)
            glue = []
        results = {r["name"]: management.check_name(r["name"], r["ips"]) for r in records} if args.check and args.standby_address else (engine.check_dns() if args.check else {})
        rows = [{"name": r["name"], "type": "AAAA" if ":" in ip else "A", "address": ip, "host": r["node"], "use": r["use"],
                 **({"ok": results[r["name"]][0], "detail": results[r["name"]][1]} if args.check else {})}
                for group, kind in ((records, "operator-domain dns"), (glue, "registrar glue")) for r in group for ip in r["ips"]]
        for row, kind in zip(rows, [k for group, k in ((records, "operator-domain dns"), (glue, "registrar glue")) for r in group for _ in r["ips"]]):
            row["where"] = kind
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for row in rows:
                print(f"{row['type']:<4} {row['name']:<40} -> {row['address']:<16} ({row['host']}; {row['where']}) " + (("OK" if row["ok"] else "NOT READY: " + row["detail"]) if args.check else ""))
        return EXIT_OK if all(r.get("ok", True) for r in rows) else EXIT_EXTERNAL
    if args.command == "management-tls":
        if args.action == "list":
            print(json.dumps(engine.management_certificates(), indent=2))
        elif args.action == "ca":
            ca = engine.local_ca()
            if ca is None:
                raise ValidationError("No local CA has been generated")
            print(ca, end="")
        else:
            if not args.name:
                raise ValidationError("Choose at least one --name")
            if args.action == "set":
                if not (args.cert_file and args.key_file):
                    raise ValidationError("--cert-file and --key-file are required")
                info = engine.set_management_certificate(args.name, Path(args.cert_file).read_text(encoding="utf-8"), Path(args.key_file).read_text(encoding="utf-8"))
                print(json.dumps({"status": "saved", "names": args.name, **info}))
            elif args.action == "local":
                engine.generate_local_certificates(args.name)
                print(json.dumps({"status": "generated", "names": args.name}))
            else:
                print(json.dumps({"status": "removed", "removed": [n for n in args.name if engine.remove_management_certificate(n)]}))
            print("Deploy the change with `apply-config` (hosts already installed) or `deploy` (new hosts).", file=sys.stderr)
        return EXIT_OK
    if args.command == "deploy":
        state = engine.state()
        pending = engine.pending_nodes(state)
        results = engine.check_dns()
        problems = engine.deploy_blockers(pending)
        waiting = management.unready(state, engine.work, results)
        print("Hosts to install, in order: " + (", ".join(pending) or "none"))
        for _key, reason in waiting:
            print(f"DNS not ready (1.1.1.1): {reason}  -> a local certificate will be generated for it")
        for problem in problems:
            print(f"Blocked: {problem}")
        if args.plan_only or problems:
            return EXIT_OK if not problems else EXIT_VALIDATION
        locations: dict[str, tuple[str | None, str | None]] = {}
        for item in args.location:
            node, _, place = item.partition("=")
            country, _, continent = place.partition(":")
            if not (node and country and continent):
                raise ValidationError(f"--location {item!r}: write NODE=CC:CONTINENT, for example pop-1=DE:EU")
            locations[node] = (country.upper(), continent.upper())
        _confirm(args, f"Install {len(pending)} host(s)")
        failed = engine.deploy(locations)
        if failed is not None:
            return outcome(failed)
        print(json.dumps({"ok": True, "installed": pending}))
        return EXIT_OK

    if args.command == "management-networks":
        if args.networks is not None and (args.add or args.remove):
            raise ValidationError("Use --networks to replace the list, or --add and --remove to change it, not both")
        if args.networks is not None:
            engine.set_management_networks(args.networks)
        elif args.add or args.remove:
            engine.change_management_networks(" ".join(args.add), " ".join(args.remove))
        print(json.dumps({"management_networks": engine.management_networks()}))
        return EXIT_OK
    if args.command == "inventory":
        from . import inventory as inv_mod
        from .terminal import inventory_table

        state = engine.state()
        names = args.node or sorted(state["nodes"])
        unknown = [n for n in names if n not in state["nodes"]]
        if unknown:
            raise ValidationError(f"Unknown node: {', '.join(unknown)}")
        if args.refresh:
            engine.collect_inventory(names)
        recorded = {n: v for n, v in engine.inventory().items() if n in names}
        if args.json:
            print(json.dumps({n: {"location": state["nodes"][n].get("location"), "provider": state["nodes"][n].get("provider"), **recorded.get(n, {}), "findings": inv_mod.findings(state["nodes"][n], recorded.get(n, {}))} for n in names}, indent=2, sort_keys=True))
        else:
            print(inventory_table({n: state["nodes"][n] for n in names}, recorded))
            found = [f"{n}: {f['text']}" for n in names for f in inv_mod.findings(state["nodes"][n], recorded.get(n, {}))] + [f["text"] for f in inv_mod.fleet_findings(recorded)]
            print("\nNeeds attention:" + ("".join("\n  - " + f for f in found) if found else " nothing"))
            if len(recorded) < len(names):
                print(f"\n{len(names) - len(recorded)} host(s) have not been read. Run with --refresh.")
        return EXIT_OK
    if args.command == "identity-authority":
        from . import identity_authority

        if args.identity_authority_action == "status":
            print(json.dumps(identity_authority.status(engine), indent=2))
            return EXIT_OK
        print(json.dumps(identity_authority.change(engine, args.identity_authority_action, args.leave_behind)))
        return EXIT_OK
    if args.command == "host-network":
        from . import host_network

        if args.host_network_action == "status":
            print(json.dumps(host_network.status(engine, args.node), indent=2))
            return EXIT_OK
        if not args.node:
            raise ValidationError(f"{args.host_network_action} needs a node name")
        action = {"enable": host_network.enable, "disable": host_network.disable, "enable-http3": host_network.enable_http3,
                  "disable-http3": host_network.disable_http3}[args.host_network_action]
        print(json.dumps(action(engine, args.node)))
        return EXIT_OK
    if args.command == "packet-filter":
        from . import packet_filter

        if args.packet_filter_action == "status":
            print(json.dumps(packet_filter.status(engine, args.node), indent=2))
            return EXIT_OK
        if not args.node:
            raise ValidationError(f"{args.packet_filter_action} needs a node name")
        if args.packet_filter_action == "disable":
            print(json.dumps(packet_filter.disable(engine, args.node)))
            return EXIT_OK
        changes = {name: value for name, value in (("syn_per_second", args.syn_per_second), ("udp_per_second", args.udp_per_second)) if value is not None}
        if args.interface:
            changes["interfaces"] = args.interface
        print(json.dumps(packet_filter.enable(engine, args.node, changes)))
        return EXIT_OK
    if args.command == "network":
        return _network(args, engine)
    if args.command == "topology" and args.topology_action != "review":
        return design_cli.run(args, engine, _confirm)
    if args.command == "topology":
        from . import topology

        result = engine.topology_review(control_plane=not args.offline)
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print("\n".join(topology.render_text(result)))
        return topology.exit_code(result)
    if args.command == "watch":
        import time as time_mod

        from .terminal import watch_table

        state = engine.state()
        interval = max(5, args.interval)
        try:
            while True:
                probes = engine.probe_nodes()
                if args.json:
                    from .monitor import summarize

                    print(json.dumps({"at": time_mod.strftime("%Y-%m-%dT%H:%M:%SZ", time_mod.gmtime()), "nodes": {n: summarize(p) for n, p in probes.items()}}, sort_keys=True), flush=True)
                else:
                    if sys.stdout.isatty() and not args.once:
                        sys.stdout.write("\x1b[2J\x1b[H")
                    print(f"CDNFoundry fleet, {time_mod.strftime('%H:%M:%S')}" + ("" if args.once else f", every {interval} s, Ctrl+C to leave") + "\n")
                    print(watch_table(state["nodes"], probes), flush=True)
                if args.once:
                    return EXIT_OK if all(p.get("ok") for p in probes.values()) else EXIT_EXTERNAL
                time_mod.sleep(interval)
        except KeyboardInterrupt:
            return EXIT_OK

    if args.command == "public-key":
        print(engine.public_key())
    elif args.command == "node-ssh":
        marker = engine.set_node_ssh(args.node, args.host, args.ssh_port, args.ssh_user)
        print(json.dumps({"status": "stored", "node": args.node, "host_key_pinned": marker}))
    elif args.command == "trust-release-key":
        engine.trust_release_key(Path(args.key_file).read_text(encoding="utf-8"))
        print(json.dumps({"status": "trusted"}))
    elif args.command == "set-release":
        document = json.loads(Path(args.manifest).read_text(encoding="utf-8")) if args.manifest else engine.automatic_release(accept_unverified=args.accept_unverified_release)
        manifest = engine.set_release(document, key_pem=Path(args.key_file).read_text(encoding="utf-8") if args.key_file else None)
        print(json.dumps({"status": "release-set", "release": manifest["release"], "profile": manifest["profile"]}))
    elif args.command == "bootstrap":
        plan = engine.bootstrap_plan(args.node)
        print("\n".join(plan.describe()))
        if args.plan_only:
            return EXIT_OK
        _confirm(args, f"Install and start {args.node}")
        return outcome(engine.bootstrap(args.node, country=args.country, continent=args.continent))
    elif args.command == "upgrade":
        component = args.component
        if args.request:
            wanted = ControlActions(engine).request_component(args.request)
            if component and component != wanted:
                raise ValidationError(f"Request {args.request} asks for {wanted}, not {component}")
            component = wanted
        if bool(component) != bool(args.image):
            raise ValidationError("A component update needs both the component (or its request) and --image")
        if component:
            if args.manifest:
                raise ValidationError("--manifest upgrades the whole platform; leave it out for a component update")
            document = engine.component_release(component, args.image)
        else:
            document = json.loads(Path(args.manifest).read_text(encoding="utf-8")) if args.manifest else engine.automatic_release(accept_unverified=args.accept_unverified_release)
        key = Path(args.key_file).read_text(encoding="utf-8") if args.key_file else None
        archives = [Path(name) for name in args.image_archive or []]
        waves = args.waves if args.waves is not None else (engine.rollout_settings()["mode"] == "waves" and not args.canary)
        plan, manifest, diff = engine.upgrade_plan(document, key_pem=key, canary=args.canary, archives=archives, waves=waves, drain=args.drain)
        held = engine.held_canary()
        print(f"Profile: {manifest['profile']}; irreversible migration: {'yes' if diff.migrations else 'no'}")
        for name, (old, new) in diff.images.items():
            print(f"  image {name}: {old or 'new'} -> {new or 'removed'}")
        for path in diff.configs:
            print(f"  config {path} changes")
        print("\n".join(plan.describe()))
        if waves and plan.steps:
            wave_state = engine.state()
            print("\n".join(rollout.describe_waves(engine.wave_plan(plan, wave_state, args.canary), wave_state["nodes"], engine.rollout_settings(wave_state))))
        if diff.empty:
            print("Nothing changes between the running release and the target.")
        if args.plan_only or not (plan.steps or args.request):
            return EXIT_OK
        action = f"Update only {component} on release {manifest['release']}" if component else f"Upgrade the fleet to {manifest['release']}"
        if waves:
            action += " in waves"
        if args.canary and not waves:
            action += f", on {args.canary} only"
        elif held:
            action += f", promoting the canary on {held['node']}"
        _confirm(args, action + (f" for update request {args.request}" if args.request else ""))
        if args.request:
            result = ControlActions(engine).upgrade_for_request(args.request, document, key_pem=key, canary=args.canary, archives=archives, waves=waves, drain=args.drain)
        else:
            result = engine.upgrade(document, key_pem=key, canary=args.canary, archives=archives, waves=waves, drain=args.drain)
        # Stopping after the canary is what was asked for, not a failure.
        if result.held and not result.halted:
            print(json.dumps({"ok": True, "held": True, "detail": result.detail}))
            return EXIT_OK
        return outcome(result)
    elif args.command == "patches":
        return _patches(args, engine)
    elif args.command == "updates":
        if args.action == "check":
            from . import components

            releases = components.upstream_releases()
            print(json.dumps(releases, indent=2))
            ControlActions(engine).report_upstream(releases)
            print("The Admin panel now shows these releases.")
            return EXIT_OK
        if args.action == "reject":
            if not args.request or not args.reason:
                raise ValidationError("updates reject needs the request and --reason")
            _confirm(args, f"Reject update request {args.request}")
            ControlActions(engine).report_update(args.request, "rejected", detail=args.reason)
        print(json.dumps(ControlActions(engine).update_requests(), indent=2))
    elif args.command == "reconcile-origin-probe":
        return outcome(engine.reconcile_origin_probe())
    elif args.command == "object-store":
        return _object_store(args, engine)
    elif args.command == "database":
        return _database(args, engine)
    elif args.command == "database-recovery":
        return _database_recovery(args, engine)
    elif args.command == "monitoring":
        return _monitoring(args, engine)
    elif args.command == "clickhouse":
        return _clickhouse(args, engine)
    elif args.command == "node":
        return _node_lifecycle(args, engine)
    elif args.command == "rollout":
        return _rollout(args, engine, outcome)
    elif args.command == "apply-config":
        plan, digests = engine.config_plan()
        print("\n".join(plan.describe()))
        rows = engine.service_plan({n for n, (old, new) in digests.items() if old != new or n in {s.node for s in plan.steps}})
        if rows:
            print("Service-level impact")
            print("\n".join(f"  {r.line()}" for r in rows))
        waves = args.waves if args.waves is not None else engine.rollout_settings()["mode"] == "waves"
        if waves and plan.steps:
            wave_state = engine.state()
            print("\n".join(rollout.describe_waves(engine.wave_plan(plan, wave_state), wave_state["nodes"], engine.rollout_settings(wave_state))))
        if args.plan_only or not plan.steps:
            return EXIT_OK
        _confirm(args, "Deploy the changed configs" + (" in waves" if waves else ""))
        return outcome(engine.apply_config(waves=waves))
    elif args.command == "recover":
        _confirm(args, "Restore boot prerequisites and start existing containers on " + (", ".join(args.node) if args.node else "every enabled node"))
        return outcome(engine.recover(args.node))
    elif args.command == "rollback":
        if engine.held_rollout() and not args.node:
            raise ValidationError("A rollout in waves is held; use `rollout rollback` to return its hosts, or `rollout resume`")
        if args.canary and args.node:
            raise ValidationError("--canary returns the held host; leave out --node")
        _confirm(args, "Abandon the held canary" if args.canary else "Return " + (", ".join(args.node) if args.node else "the whole fleet") + " to the previous release")
        if args.request and args.node:
            raise ValidationError("--request needs a whole-fleet rollback; leave out --node")
        if args.request:
            rolled = ControlActions(engine).rollback_for_request(args.request, canary=args.canary)
        else:
            rolled = engine.abandon_canary() if args.canary else engine.rollback(args.node)
        print(json.dumps({"status": "rolled-back", "nodes": rolled}))
    elif args.command == "security":
        available = json.loads(Path(args.available_manifest).read_text(encoding="utf-8"))["manifest"] if args.available_manifest else None
        from .security import classify

        rows = classify(engine.release_manifest(), Path(args.repo_root), available)
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                print(f"{r['severity']:9} {r['id']}  {r['image']}  {r['detail']}")
            print(f"{len(rows)} finding(s)")
    elif args.command == "backup-now":
        print(ControlActions(engine).backup_now())
    elif args.command == 'backup-list':
        print(json.dumps(ControlActions(engine).backups(), indent=2))
    elif args.command == "restore":
        control = ControlActions(engine)
        plan = control.restore_plan(args.node, args.snapshot, args.overwrite_live)
        print(f"Restore snapshot {plan['snapshot']} into {plan['node']}; this replaces {plan['replaces']}.")
        print(control.restore(args.node, args.snapshot, args.confirm, overwrite_live=args.overwrite_live, operation=args.operation))
    elif args.command == "move-control-database":
        from .engine import ControlDatabaseMove

        mover = ControlDatabaseMove(engine)
        settings = {"host": args.host, "port": args.port, "database": args.database, "username": args.username, "sslmode": args.sslmode, "ca_file": args.ca_file}
        plan = mover.plan(settings)
        print("Move the control database to " + f"{plan['target']['host']}:{plan['target']['port']}/{plan['target']['database']} on {plan['node']}:")
        for number, step in enumerate(plan["steps"], 1):
            print(f"  {number}. {step}")
        print(json.dumps(mover.move(settings, args.confirm)))
    elif args.command == "vault-backup":
        from .vault_backup import backup_vault, restic_env

        state = store.load()
        feature = state["features"]["backups"]
        if feature["mode"] == "disabled" or not feature.get("repository"):
            raise ValidationError("Configure backups first: the vault goes to the same restic repository")
        env = restic_env(feature["repository"], store.read_secret("backup-password"), store.read_secret("backup-access-key"), store.read_secret("backup-secret-key"), feature.get("region"))
        print(json.dumps({"status": "backed-up", "snapshot": backup_vault(Path(args.vault), env)}))
    return EXIT_OK


def run(args: argparse.Namespace) -> int:
    """Run one command against the vault, or against --state-dir when given."""
    if args.command == "web" and args.host != "127.0.0.1":
        raise ValidationError("The fleet web binds to 127.0.0.1 only")
    if args.command != "web" and (args.state_dir or args.dry_run or (args.command == "doctor" and not Path(args.vault).exists())):
        args.state_dir = args.state_dir or "/nonexistent-dry-run-state"
        return execute(args)
    vault_path = Path(args.vault)
    if args.command == "web":
        import os

        from .web import make_server, require_loopback
        from .web_setup import WebGate

        require_loopback(args.host)
        gate = WebGate(vault_path, Path(args.repo_root), Path(args.output_dir), args.monitor_interval)
        if vault_path.exists() and (os.environ.get(PASSPHRASE_ENV) or os.environ.get(PASSPHRASE_FILE_ENV)):
            gate.open(_passphrase(confirm=False))
        server = make_server(gate, args.host, args.port)
        print(f"Fleet web on http://{args.host}:{args.port}/ (Ctrl+C to stop)")
        try:
            server.serve_forever()
        finally:
            server.server_close()
        return EXIT_OK
    if args.command == "vault-restore":
        return _vault_restore(args, vault_path)
    vault = Vault(vault_path, "")
    creating = not vault.exists()
    vault = Vault(vault_path, _passphrase(confirm=creating))
    if creating:
        if args.command not in {"setup", "init"}:
            raise StateError(f"No fleet vault at {vault_path}; run setup first")
        vault.create()
    from .patches import fleet_lock

    # One Fleet action at a time: the unattended patch run takes the same lock, so it never overlaps a manual action.
    with fleet_lock(vault_path), vault.session() as work:
        args.state_dir = str(work)
        code = execute(args)
        # A failed engine action keeps its journal and state so the same command can resume.
        if code not in (EXIT_OK, EXIT_EXTERNAL):
            raise _Unsealed(code)
    vault.record("command", args.command if code == EXIT_OK else f"{args.command} (failed)")
    if getattr(args, "history", None):
        vault.record("security-patch", args.history)
    if getattr(args, "accept_unverified_release", None):
        vault.record("unverified-release", json.dumps({"command": args.command, "reason": args.accept_unverified_release[:500], "ok": code == EXIT_OK}))
    return code


def _patches(args: argparse.Namespace, engine: Any) -> int:
    import datetime as dt

    from . import patches
    from .engine import ControlActions

    def schedule_parts() -> tuple[Any, Any]:
        fleet = [str((Path(args.repo_root) / "scripts" / "cdnfoundry-fleet").resolve())]
        vault, repo = Path(args.vault).resolve(), Path(args.repo_root).resolve()
        passphrase = Path(args.passphrase_file).resolve() if args.passphrase_file else Path(".")
        return (lambda window: patches.unit_files(fleet, vault, repo, passphrase, window),
                lambda window: patches.cron_line(fleet, vault, repo, passphrase, window))

    if args.action == "check":
        found = engine.patch_check(fetch=not args.no_fetch)
        print(json.dumps(found.as_dict(), indent=2))
        return EXIT_OK
    if args.action == "install":
        found = engine.patch_check(fetch=not args.no_fetch)
        if not found.installable:
            raise ValidationError(found.refused or f"There is no verified security patch of {found.running} to install")
        _confirm(args, f"Install security patch {found.patch} over {found.running}")
        outcome = patches.install(engine, found, log=lambda m: print(m, flush=True))
        patches.record_run(engine.work, {"mode": "manual", **outcome})
        args.history = json.dumps({"mode": "manual", **outcome})
        ControlActions(engine).report_patch({"mode": "manual", **outcome})
        print(json.dumps(outcome))
        return EXIT_OK if outcome["result"] == "installed" else EXIT_EXTERNAL
    schedule = patches.Schedule()
    if args.mode in (None, "status"):
        config = patches.load_config(engine.work)
        allowed, reason = patches.can_sign(engine.work)
        print(json.dumps({"auto": config["auto"], "window": config["window"], "paused": config["paused"], "timer": schedule.state(),
                          "available": allowed, "unavailable_reason": reason or None, "runs": config["runs"][-5:]}, indent=2))
        return EXIT_OK
    if args.mode == "on":
        if not args.window or not args.passphrase_file:
            raise ValidationError("patches auto on needs --window HH:MM-HH:MM and --passphrase-file FILE")
        units, cron = schedule_parts()
        print(patches.turn_on(engine.work, args.window, Path(args.passphrase_file).resolve(), schedule, units, cron))
        args.history = json.dumps({"auto": "on", "window": args.window})
        return EXIT_OK
    if args.mode == "off":
        print(patches.turn_off(engine.work, schedule))
        args.history = json.dumps({"auto": "off"})
        return EXIT_OK
    if args.mode == "resume":
        patches.resume(engine.work)
        args.history = json.dumps({"auto": "resumed"})
        print("Automatic security patches resume at the next window.")
        return EXIT_OK
    outcome = patches.auto_run(engine, now=dt.datetime.now(), find=lambda: engine.patch_check(), log=lambda m: print(m, flush=True))
    args.history = json.dumps(outcome)
    if outcome["result"] in ("installed", "rolled-back", "not-installed", "refused"):
        ControlActions(engine).report_patch(outcome)
    print(json.dumps(outcome))
    return EXIT_OK if outcome["result"] not in ("rolled-back", "not-installed") else EXIT_EXTERNAL


class _Unsealed(Exception):
    def __init__(self, code: int) -> None:
        self.code = code


def main(argv: list[str] | None = None) -> int:
    try:
        effective = list(sys.argv[1:] if argv is None else argv)
        if not effective:
            if sys.stdin.isatty():
                choice = _prompt_choice(
                    "CDNFoundry Fleet: what do you want to do?",
                    [
                        ("web", "Open Fleet web in the browser (recommended; sets everything up there)"),
                        ("setup", "Run the setup wizard in this terminal"),
                        ("help", "Show the commands"),
                    ],
                    default="web",
                )
                if choice == "help":
                    parser().print_help()
                    return EXIT_OK
                effective = [choice]
            else:
                parser().print_help()
                return EXIT_OK
        return run(parser().parse_args(effective))
    except _Unsealed as exc:
        return exc.code
    except ValidationError as exc:
        print(f"validation error: {exc}", file=sys.stderr)
        return EXIT_VALIDATION
    except StateError as exc:
        print(f"state error: {exc}", file=sys.stderr)
        return EXIT_STATE
    except FleetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_RENDER
    except KeyboardInterrupt:
        print("cancelled", file=sys.stderr)
        return 130
    except OSError as exc:
        # A path the operator typed that cannot be read or written: say which and why, never a traceback.
        target = exc.filename if exc.filename is not None else ""
        print(f"error: {exc.strerror or exc}: {str(target)[:200]}", file=sys.stderr)
        return EXIT_VALIDATION
    except Exception as exc:  # noqa: BLE001 - the last line of defence for an operator-facing tool
        if os.environ.get("CDNF_FLEET_DEBUG"):
            raise
        print(f"internal error: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        print("Nothing further was changed. Run again with CDNF_FLEET_DEBUG=1 for the full trace and report it.", file=sys.stderr)
        return EXIT_EXTERNAL


if __name__ == "__main__":
    raise SystemExit(main())
