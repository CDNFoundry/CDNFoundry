"""`cdnfoundry-fleet clickhouse ...`: turn the cluster on and off, add, remove and replace its members, and cold storage.

A new member holds its rows before anything reads it, and a leaving one stops only after another member holds every row
it took. A change that would leave a shard without a replica or the quorum without a member is refused. A failed step
restores the inventory from before the change and activates it. Some changes pass a point of no return, after which
going back would lose rows or members: from there a rollback keeps the change and finishes it.
"""
from __future__ import annotations

import copy
import shlex
import time
from pathlib import Path
from typing import Any, Callable

from . import clickhouse_cluster as model
from . import monitoring_cluster
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now
from .object_store import LifecyclePlan
from .state import FleetState

COMPOSE = "docker compose --env-file .env.prod"
WAIT_SECONDS = 900
UNFINISHED = frozenset({"running", "failed"})
# Removes a service the new bundle no longer names, found by the labels Compose gave its container. It is stopped first: a
# server that shuts down takes its "active" mark out of Keeper, a killed one leaves it until its session expires.
REMOVE = ('ids=$(docker ps -aq --filter "label=com.docker.compose.project.working_dir=$PWD" '
          '--filter "label=com.docker.compose.service={service}"); [ -z "$ids" ] || {{ docker stop -t 60 $ids && docker rm -f $ids; }}')


class ClickHouseOps:
    def __init__(self, store: FleetState, work: Path, *, run: Callable[[str, str], str], push: Callable[[str], None], apply_config: Callable[[], Any],
                 installed: Callable[[], set[str]], say: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.monotonic, sync_network: Callable[[], None] = lambda: None) -> None:
        self.store, self.run, self.push, self.apply_config, self.installed = store, run, push, apply_config, installed
        self.sync_network = sync_network
        self.say, self.sleep, self.now = say, sleep, now
        self.journal = Path(work) / "clickhouse-change.json"

    def last_change(self) -> dict[str, Any] | None:
        return load_json(self.journal) if self.journal.exists() else None

    def plan(self, action: str, member: str | None, *, other: str | None = None, shard: int | None = None,
             keeper_nodes: list[str] | None = None, failed: bool = False) -> LifecyclePlan:
        state = self.store.load()
        result = model.plan(state, action, member, other=other, shard=shard, keeper_nodes=keeper_nodes,
                            monitoring_host=monitoring_cluster.monitoring_host(state), installed=self.installed(), failed=failed)
        last = self.last_change()
        if not result.refusal and last and last.get("status") in UNFINISHED:
            result.refusal = f"The last ClickHouse change ({last.get('action')} {last.get('node')}) is {last.get('status')}. Run `clickhouse rollback` first"
            result.steps = []
        return result

    # -- host side ---------------------------------------------------------------------------------------

    def _configure(self, value: dict[str, Any]) -> None:
        self.store.configure_feature(self.store.load(), model.FEATURE, value)
        self.sync_network()  # with the private network on, a new member has its paths before its bundle is made

    def _activate(self, label: str) -> None:
        self.say(f"  activating: {label}")
        outcome = self.apply_config()
        if outcome is not None and not getattr(outcome, "ok", True):
            raise FleetError(f"Activation failed at {getattr(outcome, 'failed', None)}: {getattr(outcome, 'detail', '')}")

    def _wait(self, label: str, condition: Callable[[], bool]) -> None:
        deadline = self.now() + WAIT_SECONDS
        while not condition():
            if self.now() >= deadline:
                raise FleetError(f"Timed out after {WAIT_SECONDS}s waiting for {label}")
            self.sleep(5)

    def _script(self, node: str, *arguments: str, nodes: str | None = None) -> str:
        """Run a cluster.sh command inside the ClickHouse container of a server."""
        extra = f"-e CLICKHOUSE_NODES={shlex.quote(nodes)} " if nodes else ""
        return self.run(node, f"{COMPOSE} exec -T {extra}clickhouse sh /cluster.sh {' '.join(shlex.quote(a) for a in arguments)}")

    def _recreate(self, node: str, service: str) -> None:
        """A mounted file is read when its container is created, so a changed file needs a new container."""
        self.run(node, f"{COMPOSE} up -d --no-deps --force-recreate --wait --wait-timeout 600 {service}")

    def _start_server(self, node: str) -> None:
        """Push the bundle and start the server alone: the other services of the host follow with the configuration."""
        self.say(f"  starting ClickHouse on {node}")
        self.push(node)
        self.run(node, "./firewall.sh")
        self._recreate(node, "clickhouse")

    def _reload(self, *, routers: bool = True) -> None:
        """One server after another takes the current settings, then every router takes the current server list."""
        state = self.store.load()
        for name in sorted(model.replicas(state)):
            self.say(f"  restarting ClickHouse on {name}")
            self.push(name)
            self._recreate(name, "clickhouse")
        if routers:
            for name in model.client_nodes(state, monitoring_cluster.monitoring_host(state)):
                if name in self.installed():
                    self._recreate(name, "clickhouse-router")

    def _quiesce(self, value: dict[str, Any]) -> None:
        self._configure({**value, "quiesced": True})
        for name in sorted(model.replicas(self.store.load())):
            self.say(f"  closing ClickHouse on {name} to clients")
            self._start_server(name)

    def _keeper_ready(self, node: str) -> bool:
        try:
            return "imok" in self.run(node, f"{COMPOSE} exec -T clickhouse-keeper clickhouse keeper-client -h 127.0.0.1 -p {model.KEEPER_PORT} -q ruok")
        except FleetError:
            return False

    def _keeper(self, node: str, query: str) -> str:
        return self.run(node, f"{COMPOSE} exec -T clickhouse-keeper clickhouse keeper-client -h 127.0.0.1 -p {model.KEEPER_PORT} -q {shlex.quote(query)}")

    def _start_keeper(self, node: str) -> None:
        self.say(f"  starting Keeper on {node}")
        self.push(node)
        self.run(node, "./validate.sh && ./start.sh")

    def _source(self, state: dict[str, Any], shard: int | None = None, *, without: str | None = None) -> str:
        """A server to run statements on: of the given shard, or the first one."""
        names = [name for number, name in model.ordered_replicas(state) if (shard is None or number == shard) and name != without]
        if not names:
            raise FleetError("No server of the cluster can run this step")
        seed = str(model.section(state).get("seed"))
        return seed if seed in names else names[0]

    def _stop(self, node: str, service: str) -> None:
        self.say(f"  stopping {service} on {node}")
        self.run(node, REMOVE.format(service=service))

    # -- journal -----------------------------------------------------------------------------------------

    def _guard(self, action: str, node: str, body: Callable[[], dict[str, Any]], *, undo: dict[str, Any] | None = None) -> dict[str, Any]:
        record = {"action": action, "node": node, "status": "running", "started_at": utc_now(), "snapshot": copy.deepcopy(self.store.load()), "undo": undo or {}}
        atomic_json(self.journal, record, 0o600)
        try:
            result = body()
        except Exception as exc:
            self.say(f"clickhouse {action} {node} failed: {exc}")
            try:
                outcome = self.rollback()
            except Exception as again:
                self._finish("failed")
                raise FleetError(f"clickhouse {action} {node} failed ({exc}) and the rollback did not finish ({again}). Fix the cause, then run `clickhouse rollback`") from exc
            kept = "the change was past its point of no return and is finished" if "finished" in outcome else "the previous state is active again"
            raise FleetError(f"clickhouse {action} {node} failed ({exc}); {kept}") from exc
        self._finish("done")
        return result

    def _remember(self, **undo: Any) -> None:
        """What a rollback of the running change has to take away again."""
        record = load_json(self.journal)
        for key, value in undo.items():
            record["undo"][key] = value
        atomic_json(self.journal, record, 0o600)

    def _checkpoint(self, **undo: Any) -> None:
        """The point of no return: a rollback from here activates the inventory as it is now and finishes the change."""
        record = load_json(self.journal)
        record.update({"snapshot": copy.deepcopy(self.store.load()), "undo": undo, "forward": True})
        atomic_json(self.journal, record, 0o600)

    def _drop_replica(self, member: str, shard: int) -> None:
        """Forget a server in Keeper, from another server of its shard. Without one, joining again cleans it up."""
        state = self.store.load()
        if not any(number == shard and name != member for name, number in model.replicas(state).items()):
            return
        source = self._source(state, shard, without=member)

        def dropped() -> bool:
            try:
                self._script(source, "drop-replica", member)
            except Exception as exc:
                if "because it's active" not in str(exc):
                    raise
                return False  # Keeper still holds the session of a server that was killed or cut off
            return True

        self._wait(f"Keeper to see that {member} is gone", dropped)

    def _finish(self, status: str) -> None:
        record = load_json(self.journal)
        record.update({"status": status, "finished_at": utc_now()})
        if status in {"done", "rolled-back"}:
            record.pop("snapshot", None)
        atomic_json(self.journal, record, 0o600)

    def rollback(self) -> dict[str, Any]:
        record = self.last_change()
        if not record or record.get("status") not in UNFINISHED:
            raise ValidationError("There is no unfinished ClickHouse change to roll back")
        undo = record.get("undo") or {}
        if finish := undo.get("finish_disable"):
            # The first server is being turned back to plain tables. Returning to the cluster from there is not safe.
            self.say("finishing the change to one server, which had already started to turn the tables back")
            self._finish_disable(finish)
            self._finish("done")
            return {"finished": record["action"], "node": record["node"]}
        forward = bool(record.get("forward"))
        self.say(f"{'finishing' if forward else 'rolling back'} clickhouse {record['action']} {record['node']}")
        if convert := undo.get("revert"):
            # The conversion may be partly done. Turning it back needs the cluster settings it was made with.
            self._configure({**convert["cluster"], "quiesced": True})
            self._start_server(convert["node"])
            self._script(convert["node"], "revert")
        if added := undo.get("quorum"):
            # A member that joined the quorum for this change leaves it before its container stops.
            try:
                self._keeper(added["from"], f"reconfig remove '{added['id']}'")
            except FleetError as exc:
                self.say(f"  the quorum did not take member {added['id']} out: {exc}")
        self.store.restore(record["snapshot"])
        self.sync_network()
        if used := undo.get("generation"):
            # The next attempt gets a fresh Keeper path and fresh Keeper volumes.
            self._configure({**model.section(self.store.load()), **used})
        state = self.store.load()
        for name in sorted(model.replicas(state)) if model.enabled(state) else [monitoring_cluster.monitoring_host(state)]:
            self._start_server(name)
        self._activate("the inventory of the finished change" if forward else "the inventory from before the change")
        if model.enabled(state):
            self._reload()
        for node, service in undo.get("started", []):
            self._stop(node, service)
        for shard, member in undo.get("drop", []):
            try:
                self._drop_replica(member, shard)
            except FleetError as exc:
                if forward:
                    raise
                self.say(f"  Keeper still lists {member}; adding it again cleans that up: {exc}")
        self._finish("done" if forward else "rolled-back")
        return {"finished" if forward else "rolled_back": record["action"], "node": record["node"]}

    def _require(self, plan: LifecyclePlan) -> None:
        if plan.refusal:
            raise ValidationError(plan.refusal)

    # -- on and off --------------------------------------------------------------------------------------

    def enable(self, keeper_nodes: list[str]) -> dict[str, Any]:
        self._require(self.plan("enable", None, keeper_nodes=keeper_nodes))
        state = self.store.load()
        seed = str(monitoring_cluster.monitoring_host(state))
        value = model.enabling(state, seed, sorted(set(keeper_nodes)))
        undo = {"revert": {"node": seed, "cluster": value}, "generation": {key: value[key] for key in ("generation", "next_keeper_id")},
                "started": [[name, "clickhouse-keeper"] for name in value["keepers"]]}

        def body() -> dict[str, Any]:
            self._configure({**value, "quiesced": True})
            for name in value["keepers"]:
                self._start_keeper(name)
            for name in value["keepers"]:
                self._wait(f"Keeper on {name}", lambda: self._keeper_ready(name))
            self._start_server(seed)
            self.say(f"  converting the tables of {seed}")
            self._script(seed, "convert")
            self._configure(value)
            self._start_server(seed)
            self._activate("the routers and the other hosts")
            return {"enabled": True, "first_server": seed, "keepers": sorted(value["keepers"])}

        return self._guard("enable", seed, body, undo=undo)

    def disable(self) -> dict[str, Any]:
        self._require(self.plan("disable", None))
        state = self.store.load()
        seed = str(model.section(state)["seed"])
        current = model.configuration(state)
        others = sorted(set(model.replicas(state)) - {seed})
        kept = {key: current[key] for key in ("generation", "next_keeper_id", "memory_mb") if key in current}

        def body() -> dict[str, Any]:
            self._script(seed, "wait")
            self._quiesce(current)
            self._script(seed, "wait")
            finish = {"seed": seed, "others": others, "kept": kept, "keepers": sorted(current["keepers"])}
            record = load_json(self.journal)
            record["undo"] = {"finish_disable": finish}
            atomic_json(self.journal, record, 0o600)
            self._finish_disable(finish)
            return {"enabled": False, "server": seed, "stopped_on": others}

        return self._guard("disable", seed, body)

    def _finish_disable(self, finish: dict[str, Any]) -> None:
        """Every step can be run again."""
        seed = finish["seed"]
        state = self.store.load()
        if model.enabled(state):
            for name in finish["others"]:
                self._stop(name, "clickhouse")
            self.say(f"  turning the tables of {seed} back")
            self._script(seed, "revert")
            self._configure(finish["kept"])
        self._start_server(seed)
        self._activate("the hosts without the cluster")
        for name in finish["keepers"]:
            self._stop(name, "clickhouse-keeper")

    # -- members -----------------------------------------------------------------------------------------

    def add(self, member: str, *, shard: int | None = None) -> dict[str, Any]:
        self._require(self.plan("add", member, shard=shard))
        target = shard or 1

        def body() -> dict[str, Any]:
            self._add(member, target)
            return {"added": member, "shard": target}

        return self._guard("add", member, body)

    def _add(self, member: str, shard: int) -> None:
        state = self.store.load()
        value = model.configuration(state)
        self._remember(started=[[member, "clickhouse"]], drop=[[shard, member]])
        # Admitted by the firewalls and known by name first, but not yet read or written by anyone.
        self._configure({**value, "joining": {**value.get("joining", {}), member: shard}})
        self.say(f"  starting ClickHouse on {member}")
        self.push(member)
        self.run(member, "./validate.sh && ./start.sh")
        self._activate(f"the other servers know {member}")
        source = self._source(self.store.load())
        # It is not a member, so anything it still holds is an old copy of rows the members have.
        self._script(member, "reset")
        self.say(f"  creating the schema on {member} and copying its shard")
        self._script(source, "sync", model.server_name(member))
        value = model.with_replica(self.store.load(), member, shard)
        value["joining"] = {name: number for name, number in value.get("joining", {}).items() if name != member}
        self._configure(value)
        self._checkpoint()  # it takes rows from now on, which only a finished change keeps
        self._activate(f"the hosts read and write {member}")
        self._reload()

    def remove(self, member: str, *, failed: bool = False) -> dict[str, Any]:
        self._require(self.plan("remove", member, failed=failed))

        def body() -> dict[str, Any]:
            self._remove(member, failed=failed)
            return {"removed": member}

        return self._guard("remove", member, body)

    def _remove(self, member: str, *, failed: bool = False) -> None:
        state = self.store.load()
        shard = model.replicas(state)[member]
        value = model.without_replica(state, member)
        if failed:
            self.say(f"  {member} is marked failed: it is disabled and not contacted")
            self._configure(value)
            self.store.update_node(self.store.load(), member, {"enabled": False})
            self._checkpoint(drop=[[shard, member]])  # a dead server is not brought back by a rollback
        else:
            # Out of the server list and the routers, but still admitted and known, so the others can finish copying from it.
            self._configure({**value, "joining": {**value.get("joining", {}), member: shard}})
        self._activate(f"the hosts no longer read or write {member}")
        self._reload()
        if failed:
            self._drop_replica(member, shard)
            return
        keeper = self._source(self.store.load(), shard)
        self.say(f"  waiting until {keeper} holds every row of shard {shard}")
        self._script(keeper, "wait")
        value = model.configuration(self.store.load())
        value["joining"] = {name: number for name, number in value.get("joining", {}).items() if name != member}
        self._configure(value)
        # Keeper forgets the server next, so putting it back would leave it read only.
        self._checkpoint(started=[[member, "clickhouse"]], drop=[[shard, member]])
        self._stop(member, "clickhouse")
        self._drop_replica(member, shard)
        self._activate(f"the hosts forget {member}")
        self._reload(routers=False)

    def replace(self, member: str, other: str, *, failed: bool = False) -> dict[str, Any]:
        self._require(self.plan("replace", member, other=other, failed=failed))
        keeper = member in model.keepers(self.store.load())

        def body() -> dict[str, Any]:
            if keeper:
                self._replace_keeper(member, other, failed=failed)
            elif failed:
                shard = model.replicas(self.store.load())[member]
                self._remove(member, failed=True)
                self._add(other, shard)
            else:
                self._add(other, model.replicas(self.store.load())[member])
                self._remove(member)
            return {"replaced": member, "with": other}

        return self._guard("replace", member, body)

    def _replace_keeper(self, member: str, other: str, *, failed: bool = False) -> None:
        state = self.store.load()
        value = model.configuration(state)
        self._configure({**value, "joining": {**value.get("joining", {}), other: 0}})
        number = model.keeper_ids(self.store.load())[other]
        # A later attempt takes a new id, and with it a new volume.
        self._remember(started=[[other, "clickhouse-keeper"]], generation={"next_keeper_id": number + 1})
        if failed:
            self.say(f"  {member} is marked failed: it is disabled and not contacted")
            self.store.update_node(self.store.load(), member, {"enabled": False})
        self._start_keeper(other)
        self._activate(f"the members know {other}")
        remaining = sorted(set(value["keepers"]) - {member})
        self.say(f"  adding {other} to the quorum")
        self._remember(quorum={"from": remaining[0], "id": number})
        self._keeper(remaining[0], f"reconfig add 'server.{number}={model.keeper_name(other)}:{model.RAFT_PORT}'")
        self._wait(f"Keeper on {other}", lambda: self._keeper_ready(other))
        self.say(f"  taking {member} out of the quorum")
        self._keeper(remaining[0], f"reconfig remove '{value['keepers'][member]}'")
        value = model.with_keeper(self.store.load(), other)
        value["keepers"].pop(member)
        value["joining"] = {name: number for name, number in value.get("joining", {}).items() if name != other}
        self._configure(value)
        # The quorum no longer has the old member, so the change only goes forward.
        self._checkpoint(started=[] if failed else [[member, "clickhouse-keeper"]])
        if not failed:
            self._stop(member, "clickhouse-keeper")
        self._activate(f"the hosts use {other} instead of {member}")
        self._reload(routers=False)

    # -- cold storage and size ---------------------------------------------------------------------------

    def cold_storage(self, settings: dict[str, Any] | None) -> dict[str, Any]:
        """Move parts older than some days to an S3 compatible store, or move every part back and stop."""
        state = self.store.load()
        if not model.enabled(state):
            raise ValidationError("Cold storage belongs to the ClickHouse cluster. Turn it on first: `clickhouse enable`")
        value = model.configuration(state)
        nodes = model.client_list(state)
        if settings is None:
            if not model.cold(state):
                raise ValidationError("Cold storage is off")

            def body() -> dict[str, Any]:
                self._script(self._source(state), "untier", nodes=nodes)
                for name in sorted(model.replicas(state)):
                    self.say(f"  moving the parts of {name} back")
                    self._script(name, "recall")
                self._configure({key: item for key, item in value.items() if key != "cold_storage"})
                self._activate("the hosts without cold storage")
                self._reload(routers=False)
                return {"cold_storage": None}

            return self._guard("cold-storage", "off", body)
        clean = model.normalize_cold(settings)
        for name in model.COLD_SECRETS:
            if not self.store.secret_path(name).exists():
                raise ValidationError(f"Store the key of the S3 service first: set-secret --secret {name} --from-file <file>")
        previous = model.cold(state)
        if previous and previous["endpoint"] != clean["endpoint"]:
            raise ValidationError("Parts live at the current endpoint. Turn cold storage off before you point it somewhere else")

        def body() -> dict[str, Any]:
            self._configure({**value, "cold_storage": clean})
            self._activate("the servers get the cold volume")
            self._reload(routers=False)
            self._script(self._source(state), "tier", str(clean["after_days"]), nodes=nodes)
            return {"cold_storage": clean}

        return self._guard("cold-storage", "on", body)

    def configure(self, memory_mb: int) -> int:
        state = self.store.load()
        if not model.enabled(state):
            raise ValidationError("The ClickHouse cluster is off")
        self._configure({**model.configuration(state), "memory_mb": memory_mb})
        return model.memory_mb(self.store.load())

    def status(self) -> dict[str, Any]:
        state = self.store.load()
        result: dict[str, Any] = {"enabled": model.enabled(state)}
        if not model.enabled(state):
            return result
        servers = {}
        for shard, name in model.ordered_replicas(state):
            try:
                answer: Any = self._script(name, "status").strip()
            except FleetError as exc:
                answer = f"no answer: {exc}"
            servers[name] = {"shard": shard, "replication": answer}
        result.update({"servers": servers, "keepers": {name: self._keeper_ready(name) for name in model.keeper_nodes(state)},
                       "cold_storage": model.cold(state), "first_server": model.section(state).get("seed"),
                       "can_return_to_one_server": len(model.shards(state)) == 1 and model.section(state).get("seed") in model.replicas(state)})
        return result
