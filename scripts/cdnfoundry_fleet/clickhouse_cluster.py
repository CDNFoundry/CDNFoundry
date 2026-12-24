"""The optional ClickHouse cluster: shards of replicas, three Keeper members, and cold storage.

Without the `clickhouse_cluster` section nothing here applies and the fleet renders as before: one ClickHouse server on
the monitoring host. With it:

- The server that holds the data becomes the first replica of shard 1. Its tables are converted in place, so every row
  stays where it is (`docker/clickhouse/cluster.sh`).
- Further servers run on `clickhouse` nodes, as more replicas of a shard or as new shards. Three `clickhouse-keeper`
  nodes coordinate replication.
- Every host that reads or writes telemetry talks to a small TCP router that skips a server that does not answer.

The rollback to one server stays possible while there is one shard and the first server is still a member. A second
shard takes rows of its own, which the single server would not have.
"""
from __future__ import annotations

import copy
import ipaddress
import re
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from . import monitoring_cluster, network
from .common import ValidationError
from .object_store import LifecyclePlan, PlanStep

FEATURE = "clickhouse_cluster"
ROLE = "clickhouse"
KEEPER_ROLE = "clickhouse-keeper"
NODE_PROFILE = "clickhouse-node"
KEEPER_PROFILE = "clickhouse-keeper-node"
CLUSTER = "cdnf"
KEEPERS = 3
MAXIMUM_SHARDS = 16
MAXIMUM_REPLICAS = 3
HTTP_PORT, NATIVE_PORT, INTERSERVER_PORT, METRICS_PORT = 8123, 9000, 9009, 9363
KEEPER_PORT, RAFT_PORT = 9181, 9234
SECRET_NAMES = ("clickhouse-cluster-secret", "clickhouse-interserver-password")
COLD_SECRETS = ("clickhouse-cold-access-key", "clickhouse-cold-secret-key")
COLD_DAYS = 30
DEFAULT_MEMORY_MB = 4096
MEMORY_BOUNDS = (1024, 524288)
# Hosts that read or write telemetry and therefore run a router.
CLIENT_ROLES = frozenset({"control", "application", "hub"})
GLOBAL_TABLES = frozenset({"served_zones", "assistant_usage_daily", "edge_usage_hourly_start", "schema_migrations"})


def section(state: dict[str, Any]) -> dict[str, Any]:
    value = (state.get("features") or {}).get(FEATURE)
    return value if isinstance(value, dict) else {}


def enabled(state: dict[str, Any]) -> bool:
    return bool(section(state).get("replicas"))


def replicas(state: dict[str, Any]) -> dict[str, int]:
    return {str(name): int(shard) for name, shard in (section(state).get("replicas") or {}).items()}


def keepers(state: dict[str, Any]) -> dict[str, int]:
    """Keeper node -> its Raft server id. An id is never used again."""
    return {str(name): int(number) for name, number in (section(state).get("keepers") or {}).items()}


def ordered_replicas(state: dict[str, Any]) -> list[tuple[int, str]]:
    """(shard, node) with the first server first: migrations and schema copies start from it."""
    seed = section(state).get("seed")
    return sorted(((shard, name) for name, shard in replicas(state).items()), key=lambda item: (item[1] != seed, item[0], item[1]))


def shards(state: dict[str, Any]) -> dict[int, list[str]]:
    result: dict[int, list[str]] = {}
    for name, shard in sorted(replicas(state).items()):
        result.setdefault(shard, []).append(name)
    return dict(sorted(result.items()))


def joining(state: dict[str, Any]) -> dict[str, int]:
    """Members being brought up: admitted by the firewalls and resolvable, but not yet listed as servers. A Keeper has 0."""
    return {str(name): int(shard) for name, shard in (section(state).get("joining") or {}).items()}


def servers(state: dict[str, Any]) -> dict[str, int]:
    """Every ClickHouse server, listed or joining, with its shard."""
    return {**replicas(state), **{name: shard for name, shard in joining(state).items() if shard}}


def keeper_nodes(state: dict[str, Any]) -> list[str]:
    return sorted({*keepers(state), *(name for name, shard in joining(state).items() if not shard)})


def member_names(state: dict[str, Any]) -> list[str]:
    return sorted({*servers(state), *keeper_nodes(state)})


def address(state: dict[str, Any], name: str, source: str = "") -> str:
    """The address `source` uses for a member: the private network's path between the two, or the entered private address."""
    entered = str(state["nodes"][name].get("private_address") or "")
    path = network.reach(state, source, name) if source and source != name else None
    return path or entered


def listen_addresses(state: dict[str, Any], name: str, monitoring_host: str | None) -> list[str]:
    """Every address the others use for a member, which it therefore listens on. Without the private network there is one."""
    peers = {*member_names(state), *client_nodes(state, monitoring_host), monitoring_host} - {name, None}
    return sorted({address(state, name, str(peer)) for peer in peers} - {""})


def bracketed(value: str) -> str:
    return f"[{value}]" if ":" in value else value


def server_name(name: str) -> str:
    """The name the servers of the cluster know each other by. Compose resolves it on every node."""
    return f"{name}.clickhouse.internal"


def keeper_name(name: str) -> str:
    return f"{name}.keeper.internal"


def memory_mb(state: dict[str, Any]) -> int:
    return int(section(state).get("memory_mb", DEFAULT_MEMORY_MB))


def generation(state: dict[str, Any]) -> int:
    return int(section(state).get("generation", 1))


def zk_root(state: dict[str, Any]) -> str:
    return f"/clickhouse/g{generation(state)}"


def cold(state: dict[str, Any]) -> dict[str, Any] | None:
    value = section(state).get("cold_storage")
    return value if isinstance(value, dict) else None


def client_nodes(state: dict[str, Any], monitoring_host: str | None) -> list[str]:
    """The hosts that reach the cluster through a router: the application, the hubs, and the monitoring host."""
    names = {name for name, node in state["nodes"].items() if node["role"] in CLIENT_ROLES and node.get("enabled", True)}
    if monitoring_host:
        names.add(monitoring_host)
    # A Grafana copy reads the telemetry from its own host.
    names.update(monitoring_cluster.members(state, "grafana"))
    return sorted(names)


def next_keeper_id(state: dict[str, Any]) -> int:
    return int(section(state).get("next_keeper_id", max(keepers(state).values(), default=0) + 1))


def normalize(value: Any) -> dict[str, Any]:
    value = dict(value or {})
    unknown = sorted(set(value) - {"replicas", "keepers", "joining", "seed", "generation", "cold_storage", "memory_mb", "next_keeper_id", "quiesced"})
    if unknown:
        raise ValidationError(f"Unknown ClickHouse cluster setting: {', '.join(unknown)}")
    clean: dict[str, Any] = {}
    for key in ("replicas", "keepers", "joining"):
        found = {}
        for name, number in (value.get(key) or {}).items():
            if isinstance(number, bool) or not str(number).isdigit():
                raise ValidationError(f"{key} of {name} must be a number")
            found[str(name)] = int(number)
        if found:
            clean[key] = dict(sorted(found.items()))
    for key in ("seed",):
        if value.get(key):
            clean[key] = str(value[key])
    for key in ("generation", "next_keeper_id"):
        if value.get(key):
            clean[key] = int(value[key])
    if value.get("quiesced"):
        clean["quiesced"] = True
    memory = value.get("memory_mb")
    if memory is not None:
        if isinstance(memory, bool) or not str(memory).isdigit() or not MEMORY_BOUNDS[0] <= int(memory) <= MEMORY_BOUNDS[1]:
            raise ValidationError(f"memory_mb must be a whole number from {MEMORY_BOUNDS[0]} to {MEMORY_BOUNDS[1]}")
        clean["memory_mb"] = int(memory)
    if value.get("cold_storage"):
        clean["cold_storage"] = normalize_cold(value["cold_storage"])
    return clean


def normalize_cold(value: dict[str, Any]) -> dict[str, Any]:
    endpoint = str(value.get("endpoint") or "").rstrip("/")
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
        raise ValidationError("The cold storage endpoint is an http or https URL with the bucket in its path, without credentials")
    if not parsed.path.strip("/"):
        raise ValidationError("The cold storage endpoint needs a bucket in its path, for example https://s3.example.test/telemetry")
    region = str(value.get("region") or "")
    if region and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", region):
        raise ValidationError("Invalid cold storage region")
    days = value.get("after_days", COLD_DAYS)
    if isinstance(days, bool) or not str(days).isdigit() or not 3 <= int(days) <= 365:
        raise ValidationError("Cold storage takes parts older than 3 to 365 days")
    return {"endpoint": endpoint, "after_days": int(days), **({"region": region} if region else {})}


def validate(state: dict[str, Any]) -> None:
    raw = (state.get("features") or {}).get(FEATURE)
    if raw is None:
        return
    normalize(raw)
    if not enabled(state):
        return
    if state["features"].get("monitoring", {}).get("mode", "disabled") == "disabled":
        raise ValidationError("A ClickHouse cluster needs telemetry: run configure-monitoring first")
    if state["features"]["monitoring"]["mode"] == "colocated" and (state.get("ha") or {}).get("peers"):
        raise ValidationError("A ClickHouse cluster and a two-node control plane need dedicated monitoring: colocated telemetry moves with a failover")
    seed = section(state).get("seed")
    if not seed or seed not in state["nodes"]:
        raise ValidationError("The ClickHouse cluster has no first server")
    addresses: dict[str, str] = {}
    for name in member_names(state):
        node = state["nodes"].get(name)
        if node is None:
            raise ValidationError(f"The ClickHouse cluster member {name} is not in the plan")
        replaced = name in keepers(state) and any(not shard for shard in joining(state).values())
        if not node.get("enabled", True) and not replaced:  # a dead Keeper member stays listed until its successor votes
            raise ValidationError(f"The ClickHouse cluster member {name} is disabled")
        if network.enabled(state):
            continue  # the network gives every member its paths before anything is rendered
        value = address(state, name)
        if not value:
            raise ValidationError(f"{name} has no private address. Set it with update-node --node {name} --private-address <address>, "
                                  "or turn the private network on with `network apply`")
        if value in addresses:
            raise ValidationError(f"{name} and {addresses[value]} have the same private address")
        addresses[value] = name
    for name in replicas(state):
        if name != seed and state["nodes"][name]["role"] != ROLE:
            raise ValidationError(f"A ClickHouse server runs on the first server or on a {ROLE} node, not on {name}")
    for name in keepers(state):
        if state["nodes"][name]["role"] != KEEPER_ROLE:
            raise ValidationError(f"A ClickHouse Keeper runs on a {KEEPER_ROLE} node, not on {name}")
    if len(keepers(state)) != KEEPERS:
        raise ValidationError(f"A ClickHouse cluster has exactly {KEEPERS} Keeper members")
    numbers = shards(state)
    if list(numbers) != list(range(1, len(numbers) + 1)) or len(numbers) > MAXIMUM_SHARDS:
        raise ValidationError(f"Shards are numbered from 1 without gaps, at most {MAXIMUM_SHARDS}")
    for shard, names in numbers.items():
        if len(names) > MAXIMUM_REPLICAS:
            raise ValidationError(f"Shard {shard} has {len(names)} replicas; at most {MAXIMUM_REPLICAS}")


# -- plans -------------------------------------------------------------------------------------------------

def configuration(state: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(section(state))


def _candidate_refusal(state: dict[str, Any], value: dict[str, Any]) -> str | None:
    try:
        validate({**state, "features": {**state["features"], FEATURE: value}})
    except ValidationError as exc:
        return str(exc)
    return None


def enabling(state: dict[str, Any], seed: str, keeper_nodes: list[str]) -> dict[str, Any]:
    previous = section(state)
    first_id = int(previous.get("next_keeper_id", 1))
    kept = {key: value for key, value in previous.items() if key in {"cold_storage", "memory_mb"}}
    return {**kept, "seed": seed, "replicas": {seed: 1}, "keepers": {name: first_id + index for index, name in enumerate(sorted(keeper_nodes))},
            "next_keeper_id": first_id + len(keeper_nodes), "generation": int(previous.get("generation", 0)) + 1}


def with_replica(state: dict[str, Any], name: str, shard: int) -> dict[str, Any]:
    value = configuration(state)
    value["replicas"] = {**value.get("replicas", {}), name: shard}
    return value


def without_replica(state: dict[str, Any], name: str) -> dict[str, Any]:
    value = configuration(state)
    value["replicas"] = {node: shard for node, shard in value.get("replicas", {}).items() if node != name}
    return value


def with_keeper(state: dict[str, Any], name: str) -> dict[str, Any]:
    value = configuration(state)
    number = next_keeper_id(state)
    value["keepers"] = {**value.get("keepers", {}), name: number}
    value["next_keeper_id"] = number + 1
    return value


def plan(state: dict[str, Any], action: str, name: str | None, *, other: str | None = None, shard: int | None = None,
         keeper_nodes: list[str] | None = None, monitoring_host: str | None = None, installed: set[str] | frozenset[str] | None = None, failed: bool = False) -> LifecyclePlan:
    """What a change will do, or why it must not run. It reads only the inventory and changes nothing."""
    result = LifecyclePlan(f"clickhouse {action}", name or "cluster")

    def refuse(reason: str) -> LifecyclePlan:
        result.refusal = reason
        return result

    def missing(node: str) -> str | None:
        if node not in state["nodes"]:
            return f"{node} is not in the plan. Add it first with add-node, then `node add`"
        if installed is not None and node not in installed:
            return f"{node} is not installed yet. Run `node add --node {node}` first"
        return None

    if action == "enable":
        if enabled(state):
            return refuse("The ClickHouse cluster is already on")
        if monitoring_host is None:
            return refuse("There is no ClickHouse server to convert: run configure-monitoring first")
        chosen = sorted(set(keeper_nodes or []))
        if len(chosen) != KEEPERS:
            return refuse(f"Turning the cluster on needs --keeper {KEEPERS} times, one for each {KEEPER_ROLE} node")
        for node in [monitoring_host, *chosen]:
            if reason := missing(node):
                return refuse(reason)
        if reason := _candidate_refusal(state, enabling(state, monitoring_host, chosen)):
            return refuse(reason)
        result.node = monitoring_host
        result.steps = [PlanStep(f"start the Keeper members on {', '.join(chosen)}", "nothing uses them yet"),
                        PlanStep(f"close {monitoring_host}'s ClickHouse to other hosts", "events wait in the collectors; screens say analytics are unavailable"),
                        PlanStep("convert its tables in place", "every row stays; no copy"),
                        PlanStep("add the routers and apply the configuration to the other hosts")]
        return result
    if not enabled(state):
        return refuse("The ClickHouse cluster is off")
    if action == "disable":
        if len(shards(state)) > 1:
            return refuse(f"The cluster has {len(shards(state))} shards. Rows on the other shards would be lost: a second shard is the point of no return")
        seed = section(state).get("seed")
        if cold(state):
            return refuse("Turn cold storage off first, so every part is on the first server again: `clickhouse cold-storage disable`")
        if seed not in replicas(state):
            return refuse(f"{seed}, the first server, is no longer a member. The single-server layout can only return to it")
        others = sorted(set(replicas(state)) - {seed})
        result.node = str(seed)
        result.steps = [PlanStep(f"wait until {seed} holds every row"), PlanStep(f"stop {', '.join(others) or 'no other server'}", "named volumes stay"),
                        PlanStep(f"close {seed}'s ClickHouse to other hosts and convert its tables back"), PlanStep("stop the Keeper members and apply the configuration")]
        return result
    if not name:
        return refuse(f"clickhouse {action} needs --member")
    if action == "add":
        if reason := missing(name):
            return refuse(reason)
        role = state["nodes"][name]["role"]
        if role == KEEPER_ROLE:
            return refuse(f"A cluster has exactly {KEEPERS} Keeper members; use `clickhouse replace --member <keeper> --with-node {name}`")
        if name in replicas(state):
            return refuse(f"{name} is already a member")
        numbers = shards(state)
        target = shard if shard is not None else 1
        if target not in numbers and target != len(numbers) + 1:
            return refuse(f"The next new shard is {len(numbers) + 1}")
        if reason := _candidate_refusal(state, with_replica(state, name, target)):
            return refuse(reason)
        new = target not in numbers
        result.steps = [PlanStep(f"start ClickHouse on {name}", "nothing sends it anything yet"),
                        PlanStep(f"create the schema and {'start shard ' + str(target) if new else 'copy shard ' + str(target) + ' from its replica'}"),
                        PlanStep("add it to the routers and the cluster list on the other hosts",
                                 "the single server can no longer be restored" if new and target == 2 else "reads and inserts may use it")]
        return result
    if name not in replicas(state) and name not in keepers(state):
        return refuse(f"{name} is not a member")
    keeper = name in keepers(state)
    if action == "remove":
        if keeper:
            return refuse(f"A cluster needs {KEEPERS} Keeper members: with fewer, one failure stops writes. Use `clickhouse replace --member {name} --with-node <node>`")
        shard_number = replicas(state)[name]
        if len(shards(state)[shard_number]) <= 1:
            return refuse(f"{name} is the only replica of shard {shard_number}; removing it would lose its rows. Add a replica of that shard first")
        result.steps = [PlanStep(f"wait until the other replica of shard {shard_number} holds every row"),
                        PlanStep("apply the configuration without it", "routers and the cluster list drop it"),
                        PlanStep(f"stop ClickHouse on {name} and forget it in Keeper", "named volumes stay")]
        return result
    if failed and not keeper and len(shards(state)[replicas(state)[name]]) <= 1:
        return refuse(f"{name} is the only replica of its shard. Its rows exist nowhere else: repair the host, or restore the usage rollups from a backup")
    if action == "replace":
        if not other:
            return refuse("replace needs --with-node, the node that takes its place")
        if reason := missing(other):
            return refuse(reason)
        wanted = KEEPER_ROLE if keeper else ROLE
        if state["nodes"][other]["role"] != wanted:
            return refuse(f"{other} has the role {state['nodes'][other]['role']}; this needs a {wanted} node")
        if other in replicas(state) or other in keepers(state):
            return refuse(f"{other} is already a member")
        if keeper:
            value = with_keeper(state, other)
            value["keepers"].pop(name)
        else:
            value = with_replica(state, other, replicas(state)[name])
            value["replicas"].pop(name)
        if reason := _candidate_refusal(state, value):
            return refuse(reason)
        if keeper:
            result.steps = [PlanStep(f"start Keeper on {other}", "the other two keep the quorum"), PlanStep(f"add {other} to the quorum, then take {name} out"),
                            PlanStep("point every server at the new members"), PlanStep(f"stop Keeper on {name}", "named volumes stay")]
        else:
            result.steps = [PlanStep(f"start ClickHouse on {other} and copy the shard to it", f"{name} serves meanwhile"),
                            PlanStep("apply the configuration with both, then without the old one"), PlanStep(f"stop ClickHouse on {name}", "named volumes stay")]
        return result
    return refuse(f"Unknown change {action}")


# -- server configuration ------------------------------------------------------------------------------------

def _server_block(state: dict[str, Any], node: str) -> str:
    listed = shards(state)
    if node in joining(state):
        listed.setdefault(servers(state)[node], []).append(node)
    blocks = []
    for _, names in sorted(listed.items()):
        members = "".join(f"<replica><host>{server_name(name)}</host><port>{NATIVE_PORT}</port></replica>" for name in names)
        blocks.append(f"      <shard><internal_replication>true</internal_replication>{members}</shard>")
    return "\n".join(blocks)


def server_config(state: dict[str, Any], node: str) -> str:
    """The cluster settings of one server: identity, Keeper, and the list of shards. A joining server lists itself already."""
    shard = servers(state)[node]
    zookeeper = "".join(f"<node><host>{keeper_name(name)}</host><port>{KEEPER_PORT}</port></node>" for name in sorted(keepers(state)))
    quiet = """  <!-- Closed to clients while the tables are converted: inserts fail and are sent again. Replicas still copy parts. -->
  <listen_host replace="replace">127.0.0.1</listen_host>
  <interserver_listen_host>0.0.0.0</interserver_listen_host>
""" if section(state).get("quiesced") else ""
    storage = ""
    if settings := cold(state):
        region = f"<region>{settings['region']}</region>" if settings.get("region") else ""
        storage = f"""  <merge_tree><storage_policy>tiered</storage_policy></merge_tree>
  <storage_configuration>
    <disks>
      <cold>
        <type>s3</type>
        <endpoint>{escape(settings['endpoint'])}/{node}/</endpoint>
        <access_key_id from_env="CLICKHOUSE_COLD_ACCESS_KEY"/>
        <secret_access_key from_env="CLICKHOUSE_COLD_SECRET_KEY"/>{region}
      </cold>
    </disks>
    <policies>
      <tiered>
        <volumes>
          <default><disk>default</disk></default>
          <cold><disk>cold</disk><perform_ttl_move_on_insert>false</perform_ttl_move_on_insert></cold>
        </volumes>
        <move_factor>0</move_factor>
      </tiered>
    </policies>
  </storage_configuration>
"""
    return f"""<clickhouse>
  <!-- Rendered by cdnfoundry-fleet. Do not edit. -->
{quiet}  <macros><shard>{shard:02d}</shard><replica>{node}</replica></macros>
  <default_replica_path>{zk_root(state)}/tables/{{shard}}/{{database}}/{{table}}</default_replica_path>
  <default_replica_name>{{replica}}</default_replica_name>
  <distributed_ddl><path>{zk_root(state)}/ddl</path></distributed_ddl>
  <zookeeper>{zookeeper}</zookeeper>
  <interserver_http_host>{server_name(node)}</interserver_http_host>
  <interserver_http_port>{INTERSERVER_PORT}</interserver_http_port>
  <interserver_http_credentials>
    <user>cdnf_replication</user>
    <password from_env="CLICKHOUSE_INTERSERVER_PASSWORD"/>
  </interserver_http_credentials>
  <remote_servers>
    <{CLUSTER}>
      <secret from_env="CLICKHOUSE_CLUSTER_SECRET"/>
{_server_block(state, node)}
    </{CLUSTER}>
  </remote_servers>
{storage}</clickhouse>
"""


def keeper_ids(state: dict[str, Any]) -> dict[str, int]:
    """The members and, while one joins, the member it will replace one of, each with its Raft id."""
    number = next_keeper_id(state)
    joined = {}
    for name, shard in joining(state).items():
        if not shard:
            joined[name] = number
            number += 1
    return {**keepers(state), **joined}


def keeper_config(state: dict[str, Any], node: str) -> str:
    """One member of the Keeper quorum. The members are listed by every member, itself included."""
    servers = "".join(f"<server><id>{number}</id><hostname>{keeper_name(name)}</hostname><port>{RAFT_PORT}</port></server>"
                      for name, number in sorted(keeper_ids(state).items(), key=lambda item: item[1]))
    return f"""<clickhouse>
  <!-- Rendered by cdnfoundry-fleet. Do not edit. -->
  <logger><level>warning</level><console>1</console></logger>
  <listen_host>0.0.0.0</listen_host>
  <max_connections>512</max_connections>
  <prometheus><endpoint>/metrics</endpoint><port>{METRICS_PORT}</port><metrics>true</metrics><asynchronous_metrics>true</asynchronous_metrics></prometheus>
  <keeper_server>
    <tcp_port>{KEEPER_PORT}</tcp_port>
    <server_id>{keeper_ids(state)[node]}</server_id>
    <enable_reconfiguration>true</enable_reconfiguration>
    <log_storage_path>/var/lib/clickhouse/coordination/log</log_storage_path>
    <snapshot_storage_path>/var/lib/clickhouse/coordination/snapshots</snapshot_storage_path>
    <coordination_settings><raft_logs_level>warning</raft_logs_level></coordination_settings>
    <raft_configuration>{servers}</raft_configuration>
  </keeper_server>
</clickhouse>
"""


# Settings the cluster needs on top of the single-server profiles. A retry of the same batch must be recognised, on every
# shard, and a query over a Distributed table may name the same table again in a subquery.
CLUSTER_PROFILES = """<clickhouse>
  <!-- Rendered by cdnfoundry-fleet. Do not edit. -->
  <profiles>
    <cdnf_ingest>
      <async_insert>0</async_insert>
      <distributed_foreground_insert>1</distributed_foreground_insert>
      <insert_deduplicate>1</insert_deduplicate>
      <deduplicate_blocks_in_dependent_materialized_views>1</deduplicate_blocks_in_dependent_materialized_views>
    </cdnf_ingest>
    <cdnf_reader><distributed_product_mode>global</distributed_product_mode></cdnf_reader>
    <cdnf_grafana><distributed_product_mode>global</distributed_product_mode></cdnf_grafana>
  </profiles>
</clickhouse>
"""

_GRANT = re.compile(r"^(?P<indent>\s*)<query>GRANT (?P<privilege>.+?) ON cdnf\.(?P<table>[a-z0-9_]+)</query>\s*$")

_BUDGET_READ = re.compile(r"GRANT SELECT\([^)]*\) ON (system\.(?:disks|parts))(?=<)")


def cluster_users(users_xml: str) -> str:
    """The users file with the same grant on the local table of every sharded one, and what the disk budget needs.

    A query on a Distributed table runs on each server with the user's own rights, so it needs both. The disk budget
    reads two system tables across the cluster, which ClickHouse refuses to a column grant: in a cluster its account
    reads all columns of those two, which describe disks and parts and hold no rows of any table.
    """
    lines: list[str] = []
    for line in users_xml.splitlines():
        line = _BUDGET_READ.sub(r"GRANT SELECT ON \1", line)
        lines.append(line)
        found = _GRANT.match(line)
        if found and found["table"] not in GLOBAL_TABLES and found["table"] != "served_zone_dictionary":
            lines.append(f"{found['indent']}<query>GRANT {found['privilege']} ON cdnf.{found['table']}_local</query>")
        elif line.strip() == "<query>GRANT ALTER DELETE ON system.*</query>":
            indent = line[:len(line) - len(line.lstrip())]
            lines += [f"{indent}<query>GRANT REMOTE ON *.*</query>", f"{indent}<query>GRANT CLUSTER ON *.*</query>"]
    return "\n".join(lines) + "\n"


def client_list(state: dict[str, Any]) -> str:
    """CLICKHOUSE_NODES of cluster.sh: shard:host pairs, the first server first."""
    return " ".join(f"{shard}:{server_name(name)}" for shard, name in ordered_replicas(state))


def router_config(state: dict[str, Any], node: str, monitoring_host: str | None) -> str:
    """A TCP relay to the servers. A server that refuses or does not answer is skipped, for HTTP and the native protocol."""
    targets = [listen_addresses(state, name, monitoring_host)[0] if name == node else address(state, name, node) for _, name in ordered_replicas(state)]
    if not all(targets):
        raise ValidationError(f"{node}: no path to every ClickHouse server yet; run `network apply`")

    def upstream(port: int, label: str) -> str:
        servers = "".join(f"        server {bracketed(value)}:{port} max_fails=1 fail_timeout=5s;\n" for value in targets)
        return f"    upstream {label} {{\n        least_conn;\n{servers}    }}\n"

    listeners = "".join(f"""    server {{
        listen {port};
        listen [::]:{port};
        proxy_pass {label};
        proxy_connect_timeout 2s;
        proxy_timeout 300s;
    }}
""" for port, label in ((HTTP_PORT, "http"), (NATIVE_PORT, "native")))
    return ("# Rendered by cdnfoundry-fleet. Do not edit.\nworker_processes 1;\nerror_log /dev/stderr warn;\npid /var/run/nginx.pid;\n"
            "events { worker_connections 1000; }\nstream {\n" + upstream(HTTP_PORT, "http") + upstream(NATIVE_PORT, "native") + listeners + "}\n")


# -- ports and firewall -------------------------------------------------------------------------------------

def listeners(state: dict[str, Any], node: str, monitoring_host: str | None) -> list[tuple[int, list[str]]]:
    """(published port, the nodes that connect to it) of one member. The firewall and the private network both read this."""
    if not enabled(state):
        return []
    databases = sorted(servers(state))
    members = keeper_nodes(state)
    clients = client_nodes(state, monitoring_host)
    scraper = [monitoring_host] if monitoring_host else []
    found: list[tuple[int, list[str]]] = []
    if node in databases:
        found += [(HTTP_PORT, [*clients, *databases]), (NATIVE_PORT, [*clients, *databases]), (INTERSERVER_PORT, databases), (METRICS_PORT, scraper)]
    if node in members:
        found += [(KEEPER_PORT, [*databases, *members]), (RAFT_PORT, members), (METRICS_PORT, scraper)]
    return [(port, sorted(set(sources) - {node})) for port, sources in found]


def firewall_rules(state: dict[str, Any], node: str, monitoring_host: str | None) -> list[tuple[int, str, str]]:
    """(published port, admitted source address, protocol) of the cluster listeners of this node.

    A path of the private network has its own rules; these admit the sources by the addresses of the inventory.
    """
    rules: list[tuple[int, str, str]] = []
    for port, sources in listeners(state, node, monitoring_host):
        for source in sources:
            for value in (state["nodes"][source].get(field) for field in ("private_address", "public_ipv4", "public_ipv6")):
                if value and (port, str(ipaddress.ip_address(value)), "tcp") not in rules:
                    rules.append((port, str(ipaddress.ip_address(value)), "tcp"))
    return rules
