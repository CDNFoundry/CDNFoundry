"""Optional automatic failover of the control database, and optional connection pooling. Both are off by default.

With failover on, the control node's PostgreSQL runs as a Patroni member on the volume it already uses, a `database`
node replicates from it synchronously, a second `database` node only votes in the three-member etcd, and an optional
third one keeps an asynchronous replica that is never promoted by itself. A router takes the `control-db` name on the
control node and sends every connection to the current primary, so no application setting changes. Nothing here changes
a fleet that does not use it; the manual two-node control plane is a separate mode and the two exclude each other.
"""
from __future__ import annotations

from typing import Any

from . import network
from .common import ValidationError
from .ha import enabled as ha_enabled

ROLE = "database"
# What a database node does. `standby`: synchronous copy and etcd member. `witness`: etcd member only. `replica`:
# asynchronous copy, never promoted automatically.
MEMBERS = ("standby", "witness", "replica")
MEMBER_PORT = 5440
REST_PORT = 8008
ETCD_PORT = 2379
ETCD_PEER_PORT = 2380
CLUSTER_PORTS = (MEMBER_PORT, REST_PORT, ETCD_PORT, ETCD_PEER_PORT)
POSTGRES_UID = 70
SCOPE = "cdnfoundry-control"
PGDATA = "/var/lib/postgresql/18/docker"
# The failover timing measured by tests/e2e/control_db_failover.py; loop_wait + 2 * retry_timeout stays below ttl.
TTL, LOOP_WAIT, RETRY_TIMEOUT = 20, 2, 5
# Connections PgBouncer keeps to PostgreSQL for one application node, and the clients it accepts.
POOL_SIZE = 20
RESERVE_POOL_SIZE = 5
CLIENT_LIMIT = 1000
PASSWORD_SECRETS = ("control-replication-password", "database-restapi-password")


def section(state: dict[str, Any]) -> dict[str, Any]:
    value = (state.get("features") or {}).get("database_cluster")
    return value if isinstance(value, dict) else {}


def active(state: dict[str, Any]) -> bool:
    """Whether the control database runs as a cluster. `database enable` turns it on, `database disable` off."""
    return bool(section(state).get("active"))


def pooled(state: dict[str, Any]) -> bool:
    value = (state.get("features") or {}).get("database_pooler")
    return bool(isinstance(value, dict) and value.get("enabled"))


def nodes(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [node for _, node in sorted(state["nodes"].items()) if node["role"] == ROLE and node.get("enabled", True)]


def member(state: dict[str, Any], kind: str) -> dict[str, Any] | None:
    return next((node for node in nodes(state) if node.get("database_member") == kind), None)


def control_node(state: dict[str, Any]) -> dict[str, Any]:
    for _, node in sorted(state["nodes"].items()):
        if node["role"] == "control" and node.get("enabled", True):
            return node
    raise ValidationError("The database cluster needs an enabled control node")


def address(state: dict[str, Any], node: dict[str, Any]) -> str:
    """The one address a member advertises: the private network's choice for the cluster, else the entered private address."""
    return network.group_address(state, node["name"], "database") or str(node.get("private_address") or "")


def bracketed(value: str) -> str:
    return f"[{value}]" if ":" in value else value


def holds_data(node: dict[str, Any]) -> bool:
    return node["role"] == "control" or (node["role"] == ROLE and node.get("database_member") in {"standby", "replica"}
                                         and not node.get("draining"))


def votes(node: dict[str, Any]) -> bool:
    return node["role"] == "control" or (node["role"] == ROLE and node.get("database_member") in {"standby", "witness"})


def voters(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The three etcd members: the control node, the standby, and the witness."""
    return [control_node(state), *[node for kind in ("standby", "witness") if (node := member(state, kind))]]


def refusal(state: dict[str, Any]) -> str | None:
    """Why the control database cannot run as a cluster, or None."""
    if ha_enabled(state):
        return ("Automatic database failover and the two-node control plane are two different ways to keep the database. "
                "Remove the standby with `control remove-standby` first")
    controls = [n for n in state["nodes"].values() if n["role"] == "control" and n.get("enabled", True)]
    if len(controls) != 1:
        return "Automatic database failover needs exactly one enabled control node"
    control = controls[0]
    external = control.get("extra_env", {})
    if external.get("DB_URL") or external.get("DB_HOST", "control-db") != "control-db":
        return "The control database is external (DB_URL or DB_HOST). Its own provider runs its failover"
    for kind in ("standby", "witness"):
        if member(state, kind) is None:
            return (f"Automatic failover needs a {kind} database node: add-node --role database --database-member {kind}")
    for node in (control, *nodes(state)):
        if not address(state, node) and not network.enabled(state):
            return f"{node['name']} has no private address. Set it with --private-address"
    used = [address(state, node) for node in (control, *nodes(state)) if address(state, node)]
    if len(used) != len(set(used)):
        return "Two database members have the same private address"
    return None


def validate(state: dict[str, Any]) -> None:
    seen: set[str] = set()
    for name, node in state.get("nodes", {}).items():
        kind = node.get("database_member")
        if node.get("role") != ROLE:
            if kind:
                raise ValidationError(f"{name}: only a database node has a database member kind")
            continue
        if kind not in MEMBERS:
            raise ValidationError(f"{name}: a database node needs --database-member {', '.join(MEMBERS)}")
        if node.get("enabled", True):
            if kind in seen:
                raise ValidationError(f"Only one database {kind} node is supported")
            seen.add(kind)
    if active(state) and (reason := refusal(state)):
        raise ValidationError(reason)
    if pooled(state):
        for node in state.get("nodes", {}).values():
            external = node.get("extra_env", {})
            if node.get("role") == "control" and (external.get("DB_URL") or external.get("DB_HOST", "control-db") != "control-db"):
                raise ValidationError("Connection pooling works with the bundled control database only")


def profiles(state: dict[str, Any], node: dict[str, Any]) -> set[str]:
    """The Compose profiles this feature adds to a node."""
    added: set[str] = set()
    if pooled(state) and node["role"] in {"control", "application"}:
        added.add("db-pooler")
    if not active(state):
        return added
    if node["role"] == "control":
        added |= {"database-etcd", "database-member", "database-router"}
    elif node["role"] == ROLE:
        if votes(node):
            added.add("database-etcd")
        if holds_data(node):
            added.add("database-member")
    return added


def _etcd_environment(state: dict[str, Any], node: dict[str, Any]) -> dict[str, str]:
    host = bracketed(address(state, node))
    return {
        "ETCD_NAME": node["name"],
        "ETCD_DATA_DIR": "/var/lib/etcd-data",
        "ETCD_INITIAL_CLUSTER": ",".join(f"{voter['name']}=http://{bracketed(address(state, voter))}:{ETCD_PEER_PORT}" for voter in voters(state)),
        # A node that replaced a dead one joins the running cluster; every other member formed it.
        "ETCD_INITIAL_CLUSTER_STATE": "existing" if node["name"] in section(state).get("joined", []) else "new",
        "ETCD_INITIAL_CLUSTER_TOKEN": SCOPE,
        # Inside the container every address; the published ports bind the private address only.
        "ETCD_LISTEN_PEER_URLS": f"http://0.0.0.0:{ETCD_PEER_PORT}",
        "ETCD_LISTEN_CLIENT_URLS": f"http://0.0.0.0:{ETCD_PORT}",
        "ETCD_INITIAL_ADVERTISE_PEER_URLS": f"http://{host}:{ETCD_PEER_PORT}",
        "ETCD_ADVERTISE_CLIENT_URLS": f"http://{host}:{ETCD_PORT}",
        "ETCD_AUTO_COMPACTION_RETENTION": "1h",
        "ETCD_QUOTA_BACKEND_BYTES": str(512 * 1024 * 1024),
    }


def apply_compose(state: dict[str, Any], node: dict[str, Any], services: dict[str, Any]) -> None:
    """Fill the cluster and pooler services of one node bundle, and point its application at the pooler."""
    bind = bracketed(address(state, node)) if address(state, node) else ""
    if etcd := services.get("etcd"):
        etcd["environment"] = _etcd_environment(state, node)
        etcd["ports"] = [f"{bind}:{port}:{port}/tcp" for port in (ETCD_PORT, ETCD_PEER_PORT)]
    if postgres := services.get("database-member"):
        postgres["ports"] = [f"{bind}:{MEMBER_PORT}:5432/tcp", f"{bind}:{REST_PORT}:{REST_PORT}/tcp"]
    if router := services.pop("database-router", None):
        # The router takes the database's name: every setting that names `control-db` keeps working. It and the pooler
        # carry the node's own profile, so a Compose command that names an application service finds them.
        services["control-db"] = {**router, "profiles": [node["role"]]}
    if "db-pooler" in services:
        services["db-pooler"]["profiles"] = [node["role"]]
    if active(state) and node["role"] == "control" and "control-db" not in services:
        raise ValidationError(f"Control node {node['name']} has no database router")
    if not pooled(state) or "db-pooler" not in services:
        return
    for name, service in services.items():
        environment = service.get("environment")
        if name == "db-pooler" or not isinstance(environment, dict) or "DB_HOST" not in environment:
            continue
        if name == "migrate":
            continue
        # Dumps and restores keep a server connection of their own.
        environment.update({"DB_HOST": "db-pooler", "DB_POOLED": "true", "DB_DIRECT_HOST": "control-db"})
        depends = service.get("depends_on")
        if isinstance(depends, dict):
            depends["db-pooler"] = {"condition": "service_healthy"}


def patroni_config(state: dict[str, Any], node: dict[str, Any]) -> str:
    """Patroni's configuration of one data member. Passwords come from its environment, never from this file."""
    host = bracketed(address(state, node))
    etcd = ", ".join("'etcd:2379'" if voter["name"] == node["name"] else f"'{bracketed(address(state, voter))}:{ETCD_PORT}'"
                     for voter in voters(state))
    tags = "tags:\n  nofailover: true\n  nosync: true\n" if node.get("database_member") == "replica" else ""
    from . import database_recovery

    # The same log storage as the single database; a promoted standby stores to the same repository.
    archive = ""
    if database_recovery.enabled(state):
        archive = (f"    archive_mode: 'on'\n    archive_command: '{database_recovery.ARCHIVE_COMMAND}'\n"
                   f"    archive_timeout: {database_recovery.ARCHIVE_TIMEOUT}\n")
    return f"""# Rendered by cdnfoundry-fleet. Do not edit.
scope: {SCOPE}
name: {node['name']}
restapi:
  listen: 0.0.0.0:{REST_PORT}
  connect_address: '{host}:{REST_PORT}'
etcd3:
  # The listed addresses only: a member on this host is reached through the Compose network.
  hosts: [{etcd}]
  use_proxies: true
bootstrap:
  dcs:
    ttl: {TTL}
    loop_wait: {LOOP_WAIT}
    retry_timeout: {RETRY_TIMEOUT}
    maximum_lag_on_failover: 1048576
    # Only a standby that holds every committed transaction may be promoted.
    synchronous_mode: true
    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
        synchronous_commit: 'on'
        max_slot_wal_keep_size: 8GB
  initdb: [data-checksums, {{encoding: UTF8}}]
postgresql:
  listen: '*:5432'
  connect_address: '{host}:{MEMBER_PORT}'
  data_dir: {PGDATA}
  pg_hba:
    - local all all trust
    - host all all 0.0.0.0/0 scram-sha-256
    - host all all ::/0 scram-sha-256
    - local replication all trust
    - host replication replicator 0.0.0.0/0 scram-sha-256
    - host replication replicator ::/0 scram-sha-256
  parameters:
    unix_socket_directories: /var/run/postgresql
{archive}watchdog:
  mode: 'off'
{tags}"""


def haproxy_config(state: dict[str, Any], node: dict[str, Any]) -> str:
    """Every connection goes to whichever member says it is the primary; the others' connections are closed."""
    servers = [("local", "database-member", 5432, REST_PORT)]
    # Listed before it holds a copy: its health check fails until then, and no reload is needed when it joins.
    if standby := member(state, "standby"):
        servers.append(("standby", bracketed(address(state, standby)), MEMBER_PORT, REST_PORT))
    lines = "".join(f"  server {name} {host}:{port} check port {check}\n" for name, host, port, check in servers)
    return f"""# Rendered by cdnfoundry-fleet. Do not edit.
global
  maxconn 4000
  log stdout format raw local0 notice
defaults
  mode tcp
  log global
  timeout connect 3s
  timeout client 1h
  timeout server 1h
  option clitcpka
  option srvtcpka
resolvers docker
  nameserver dns 127.0.0.11:53
  hold valid 5s
listen postgres
  bind *:5432
  option httpchk
  http-check send meth GET uri /primary
  http-check expect status 200
  default-server inter 1s fastinter 500ms fall 2 rise 1 on-marked-down shutdown-sessions resolvers docker init-addr libc,none
{lines}"""


def pgbouncer_config(port: int = 5432) -> str:
    return f"""; Rendered by cdnfoundry-fleet. Do not edit.
[databases]
* = host=control-db port={port}

[pgbouncer]
listen_addr = *
listen_port = {port}
unix_socket_dir =
auth_type = scram-sha-256
auth_file = /etc/pgbouncer/users.txt
pool_mode = transaction
max_client_conn = {CLIENT_LIMIT}
default_pool_size = {POOL_SIZE}
reserve_pool_size = {RESERVE_POOL_SIZE}
reserve_pool_timeout = 3
max_prepared_statements = 200
server_tls_sslmode = prefer
server_lifetime = 3600
ignore_startup_parameters = extra_float_digits
log_connections = 0
log_disconnections = 0
"""


def users_file(username: str, password: str) -> str:
    escaped = password.replace('"', '""')
    return f'"{username}" "{escaped}"\n'


def firewall_rules(state: dict[str, Any], node: dict[str, Any]) -> list[tuple[int, str]]:
    """(published port, admitted source address) of the cluster listeners of this node. Every other source is dropped."""
    if not active(state) or node["role"] not in {"control", ROLE}:
        return []
    others = [peer for peer in (control_node(state), *nodes(state)) if peer["name"] != node["name"] and address(state, peer)]
    return [(port, address(state, peer)) for port in CLUSTER_PORTS for peer in others]
