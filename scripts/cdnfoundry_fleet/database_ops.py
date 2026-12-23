"""`cdnfoundry-fleet database ...`: turn automatic database failover on and off and change its members.

Every change shows its plan first and is journalled. Turning failover on keeps the control node's data where it is:
PostgreSQL restarts once, as a Patroni member on the same volume, behind the router that takes its name. A step that
fails leaves the journal, and `database rollback` returns to the single PostgreSQL. A standby or replica holds a copy
only, so it is wiped and copied again rather than repaired. Nothing here ever removes the control node's database volume.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from . import database_cluster as model
from . import network
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now
from .object_store import LifecyclePlan, PlanStep
from .state import FleetState

COMPOSE = "docker compose --env-file .env.prod"
MEMBER = f"{COMPOSE} --profile database-member"
ETCD = f"{COMPOSE} --profile database-etcd"
WAIT_SECONDS = 1800
# `run(node, command, stdin)` runs a shell command in the node's deploy directory and raises FleetError on a non-zero exit.
Run = Callable[[dict[str, Any], str, "str | None"], str]

# Returns the data directory to what the single PostgreSQL ran with: Patroni keeps the previous postgresql.conf as
# postgresql.base.conf and writes its own access rules.
RESTORE_SINGLE = f"""set -eu
cd {model.PGDATA}
if [ -f postgresql.base.conf ]; then mv postgresql.base.conf postgresql.conf; fi
rm -f standby.signal recovery.signal patroni.dynamic.json
cat > pg_hba.conf <<'HBA'
local all all trust
host all all 127.0.0.1/32 trust
host all all ::1/128 trust
local replication all trust
host replication all 127.0.0.1/32 trust
host replication all ::1/128 trust
host all all all scram-sha-256
HBA
"""


class DatabaseOps:
    def __init__(self, store: FleetState, state_dir: Path, *, run: Run, push: Callable[[str], None], install: Callable[[str], None],
                 apply_config: Callable[[], Any], say: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.monotonic) -> None:
        self.store, self.state_dir, self.run, self.push, self.install, self.apply_config = store, state_dir, run, push, install, apply_config
        self.say, self.sleep, self.now = say, sleep, now

    # -- helpers -----------------------------------------------------------------------------------------

    @property
    def journal(self) -> Path:
        return self.state_dir / "database-change.json"

    def last_change(self) -> dict[str, Any] | None:
        return load_json(self.journal) if self.journal.exists() else None

    def _on(self, name: str, command: str, stdin: str | None = None) -> str:
        return self.run(self.store.load()["nodes"][name], command, stdin)

    def _control(self) -> str:
        return model.control_node(self.store.load())["name"]

    def _wait(self, label: str, condition: Callable[[], bool], seconds: int = WAIT_SECONDS) -> None:
        deadline = self.now() + seconds
        last = ""
        while True:
            try:
                if condition():
                    return
            except FleetError as exc:
                last = f" ({exc})"
            if self.now() >= deadline:
                raise FleetError(f"Timed out after {seconds}s waiting for {label}{last}")
            self.sleep(3)

    def members(self) -> list[dict[str, Any]]:
        """What Patroni reports, asked on the control node."""
        output = self._on(self._control(), f"{MEMBER} exec -T database-member /opt/patroni/bin/patronictl -c /etc/patroni.yml list -f json")
        try:
            return json.loads(output[output.index("["):])
        except ValueError as exc:
            raise FleetError(f"Patroni did not list its members: {output.strip()[-200:]}") from exc

    def _member(self, name: str) -> dict[str, Any]:
        return next((row for row in self.members() if row.get("Member") == name), {})

    def leader(self) -> str | None:
        return next((row["Member"] for row in self.members() if row.get("Role") == "Leader"), None)

    def _synchronous(self, name: str) -> bool:
        row = self._member(name)
        return row.get("Role") == "Sync Standby" and row.get("State") == "streaming"

    def _etcd_healthy(self) -> bool:
        self._on(self._control(), f"{ETCD} exec -T etcd /usr/local/bin/etcdctl endpoint health --cluster")
        return True

    def _set(self, **changes: Any) -> None:
        with self.store.transaction() as candidate:
            section = {**model.section(candidate), **changes}
            candidate["features"]["database_cluster"] = section

    def _hold(self, name: str, held: bool) -> None:
        self.store.update_node(self.store.load(), name, {"draining": held})

    def _stage(self) -> str | None:
        """How far an unfinished return to the single database got: `removing` the copies, `restoring` PostgreSQL on the
        control node, or `applying` the configuration. None when no return is unfinished."""
        last = self.last_change()
        return last.get("stage") if last and last.get("status") not in {"done", "rolled-back"} else None

    def _mark(self, **values: Any) -> None:
        atomic_json(self.journal, {**load_json(self.journal), **values}, 0o600)

    def _begin(self, action: str, node: str | None = None) -> None:
        last = self.last_change()
        # `disable` is the way out of an unfinished change once another member is the primary, so it is never blocked.
        if action != "disable" and last and last.get("status") != "done" and last.get("status") != "rolled-back":
            raise ValidationError(f"The last database change ({last['action']}) did not finish. Run `database rollback` or repeat it")
        # A new `disable` takes over an unfinished return where it stopped.
        resumed = {key: last[key] for key in ("stage", "etcd_volume") if key in last} if last and self._stage() else {}
        atomic_json(self.journal, {"action": action, "node": node, "status": "running", "started_at": utc_now(), **resumed}, 0o600)

    def _finish(self, status: str) -> None:
        if self.journal.exists():
            atomic_json(self.journal, {**load_json(self.journal), "status": status, "finished_at": utc_now()}, 0o600)

    def _guard(self, action: str, node: str | None, body: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        self._begin(action, node)
        try:
            result = body()
        except BaseException:
            self._finish("failed")
            raise
        self._finish("done")
        return result

    def _apply(self) -> None:
        self.say("applying the configuration to every node")
        outcome = self.apply_config()
        if outcome is not None and not getattr(outcome, "ok", True):
            raise FleetError(f"Activation failed at {getattr(outcome, 'failed', None)}: {getattr(outcome, 'detail', '')}")

    def _wipe(self, name: str) -> None:
        """Remove every container and volume of a database node: it holds copies and votes, never the only data."""
        if self.store.load()["nodes"][name]["role"] != model.ROLE:
            raise FleetError(f"{name} is not a database node; its volumes are never removed")
        self._on(name, f"test ! -f compose.yml || {COMPOSE} --profile database-member --profile database-etcd down -v --remove-orphans")

    def _join_data(self, name: str, synchronous: bool) -> None:
        self._hold(name, False)
        self.push(name)
        self._on(name, f"./firewall.sh && {MEMBER} up -d --no-deps database-member")
        label = f"{name} to hold a synchronous copy" if synchronous else f"{name} to stream from the primary"
        self._wait(label, lambda: self._synchronous(name) if synchronous else self._member(name).get("State") == "streaming")

    # -- plans -------------------------------------------------------------------------------------------

    def plan(self, action: str, name: str | None = None, other: str | None = None) -> LifecyclePlan:
        state = self.store.load()
        plan = LifecyclePlan(action, name or "control database")
        plan.steps = []

        def refuse(reason: str) -> LifecyclePlan:
            plan.refusal = reason
            return plan

        if action == "enable":
            if self._stage():
                return refuse("The return to the single database did not finish. Run `database disable` or `database rollback` first")
            if model.active(state):
                return refuse("Automatic database failover is already on")
            if reason := model.refusal(state):
                return refuse(reason)
            standby, witness = model.member(state, "standby"), model.member(state, "witness")
            replica = model.member(state, "replica")
            plan.steps = [PlanStep("start the first etcd member on the control node", "nothing restarts"),
                          PlanStep(f"install {witness['name']} and {standby['name']}, which complete the three etcd members"),
                          PlanStep("create the replication role in the running database"),
                          PlanStep("restart PostgreSQL once as a Patroni member on the same volume, behind the router named control-db",
                                   "writes stop while it restarts; take a backup first"),
                          PlanStep(f"copy the database to {standby['name']} and wait until it is synchronous"),
                          *([PlanStep(f"copy the database to {replica['name']} as an asynchronous replica")] if replica else []),
                          PlanStep("apply the configuration to every node", "firewall rules and monitoring targets")]
        elif action == "disable":
            if self._stage():
                plan.steps = [PlanStep("finish the return to the single database where it stopped", "writes stop while PostgreSQL restarts")]
                return plan
            if not model.active(state):
                return refuse("Automatic database failover is off")
            plan.steps = [PlanStep("make the control node's member the primary if it is not", "a planned switchover, no committed write is lost"),
                          PlanStep("restart PostgreSQL once as the single database on the same volume", "writes stop while it restarts"),
                          PlanStep("stop the database nodes and remove their copies and votes"),
                          PlanStep("apply the configuration to every node")]
        elif action in {"switchover", "add-replica", "remove-replica", "replace"}:
            if not model.active(state):
                return refuse("Automatic database failover is off; `database enable` turns it on")
            if action == "switchover":
                plan.steps = [PlanStep("move the primary to the synchronous standby", "connections are closed and writes pause for seconds")]
            elif action == "add-replica":
                node = state["nodes"].get(name or "")
                if not node or node.get("database_member") != "replica":
                    return refuse(f"{name} is not a database replica node: add-node --role database --database-member replica")
                if not node.get("draining"):
                    return refuse(f"{name} already holds a copy")
                plan.steps = [PlanStep(f"install {name}"), PlanStep(f"copy the database to {name}", "it is never promoted automatically"),
                              PlanStep("apply the configuration to every node")]
            elif action == "remove-replica":
                node = state["nodes"].get(name or "")
                if not node or node.get("database_member") != "replica":
                    return refuse(f"{name} is not a database replica node. The standby and the witness are removed by `database disable`")
                plan.steps = [PlanStep(f"stop {name} and remove its copy"), PlanStep(f"remove {name} from the inventory"),
                              PlanStep("apply the configuration to every node")]
            else:
                old, new = state["nodes"].get(name or ""), state["nodes"].get(other or "")
                kind = (old or {}).get("database_member")
                if kind not in {"standby", "witness"}:
                    return refuse(f"{name} is not the database standby or witness")
                if not new or new.get("role") != model.ROLE or new.get("enabled", True):
                    return refuse(f"Add the replacement first: add-node --role database --database-member {kind} --disabled")
                if new.get("database_member") != kind or not (model.address(state, new) or network.enabled(state)):
                    return refuse(f"{other} must be a database {kind} with a private address")
                plan.steps = [PlanStep(f"replace the etcd vote of {name} with {other}", "the other two members keep the majority"),
                              PlanStep(f"install {other}"),
                              *([PlanStep(f"copy the database to {other} and wait until it is synchronous",
                                          "until then the primary commits without a standby")] if kind == "standby" else []),
                              PlanStep(f"remove {name} from the inventory and apply the configuration")]
        else:
            raise ValidationError(f"Unknown database change: {action}")
        return plan

    def _require(self, plan: LifecyclePlan) -> None:
        if plan.refusal:
            raise ValidationError(plan.refusal)

    # -- changes -----------------------------------------------------------------------------------------

    def enable(self) -> dict[str, Any]:
        self._require(self.plan("enable"))
        state = self.store.load()
        control = self._control()
        standby, witness = model.member(state, "standby")["name"], model.member(state, "witness")["name"]
        replica = model.member(state, "replica")

        def body() -> dict[str, Any]:
            for name in model.PASSWORD_SECRETS:
                self.store.ensure_secret(name)
            # The single database must be answering: it is what becomes the first member.
            self._on(control, f"{COMPOSE} exec -T control-db pg_isready -q -h 127.0.0.1 -U cdnf -d cdnf")
            self._set(active=True, joined=[])
            for name in (standby, witness, *([replica["name"]] if replica else [])):
                self._hold(name, True)
            self.say(f"starting etcd on {control}")
            self.push(control)
            self._on(control, f"./firewall.sh && {ETCD} up -d --no-deps etcd")
            for name in (witness, standby):
                self.say(f"installing {name}")
                self.install(name)
            self._wait("the three etcd members", self._etcd_healthy)
            self.say("creating the replication role")
            password = self.store.read_secret("control-replication-password").replace("'", "''")
            self._on(control, f"{COMPOSE} exec -T control-db psql -q -v ON_ERROR_STOP=1 -U cdnf -d cdnf", (
                "SELECT 'CREATE ROLE replicator' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'replicator') \\gexec\n"
                f"ALTER ROLE replicator WITH REPLICATION LOGIN PASSWORD '{password}';\n"))
            self.say(f"restarting PostgreSQL on {control} as a Patroni member; writes pause now")
            self._on(control, f"{COMPOSE} stop control-db")
            self._on(control, f"{MEMBER} up -d --no-deps database-member")
            self._wait(f"{control} to be the primary", lambda: self.leader() == control, 600)
            self._on(control, f"{COMPOSE} up -d --no-deps --wait --wait-timeout 180 control-db")
            self.say("writes resume through the router")
            self.say(f"copying the database to {standby}")
            self._join_data(standby, synchronous=True)
            self._hold(witness, False)
            if replica:
                self.say(f"copying the database to {replica['name']}")
                self._join_data(replica["name"], synchronous=False)
            self._apply()
            return {"database_failover": "on", "primary": control, "standby": standby, "witness": witness}

        return self._guard("enable", None, body)

    def _restore_single(self) -> None:
        """Return the control node to one PostgreSQL on its volume. The control member must hold every committed write.

        Every step can be repeated: a run that stops part way is run again from the start."""
        control = self._control()

        def containers(service: str) -> str:
            # By label: the rendered Compose file no longer defines these services, and a repeat may find none.
            return ('for id in $(docker ps -aq --filter "label=com.docker.compose.project.working_dir=$PWD" '
                    f'--filter label=com.docker.compose.service={service}); do')

        self._set(active=False, joined=[])
        self.push(control)
        if not load_json(self.journal).get("etcd_volume"):
            # Recorded before the container goes: afterwards nothing names the volume.
            volume = self._on(control, containers("etcd") + ' docker inspect -f '
                              '\'{{range .Mounts}}{{if eq .Destination "/var/lib/etcd-data"}}{{.Name}}{{end}}{{end}}\' "$id"; done').strip()
            self._mark(etcd_volume=volume)
        self._on(control, containers("database-member") + ' docker stop -t 120 "$id" && docker rm "$id"; done')
        self._on(control, f"{COMPOSE} rm -sf control-db")
        self._on(control, f"{COMPOSE} run --rm --no-deps -T --user postgres --entrypoint sh control-db -s", RESTORE_SINGLE)
        self._on(control, f"{COMPOSE} up -d --no-deps --wait --wait-timeout 180 control-db")
        # A slot of a member that is gone would keep WAL for ever.
        self._on(control, f"{COMPOSE} exec -T control-db psql -q -v ON_ERROR_STOP=1 -U cdnf -d cdnf",
                 "SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots WHERE NOT active;\n")
        self._on(control, containers("etcd") + ' docker rm -f "$id"; done')
        if volume := load_json(self.journal).get("etcd_volume"):
            self._on(control, f"docker volume rm -f {volume}")

    def _standby_joined(self) -> bool:
        """Whether a standby may hold a synchronous copy, and so may have been promoted."""
        standby = model.member(self.store.load(), "standby")
        return bool(standby and not standby.get("draining"))

    def _refuse_unless_control_is_current(self, control: str) -> None:
        try:
            leader = self.leader()
        except FleetError:
            leader = None
        if leader == control or (leader is None and not self._standby_joined()):
            return
        who = f"{leader} is the primary and" if leader else "No primary can be confirmed, and the standby"
        raise ValidationError(f"{who} may hold writes {control} does not. Nothing was removed. Start {control}'s member, "
                              "then run `database disable`")

    def _return_to_single(self) -> None:
        """Remove the copies, restore the single database, and apply. The journal keeps the stage, so a repeat resumes."""
        stage = self._stage()
        if stage in (None, "removing"):
            self._mark(stage="removing")
            self._stop_database_nodes()
            self._mark(stage="restoring")
            stage = "restoring"
        if stage == "restoring":
            self.say(f"restarting PostgreSQL on {self._control()} as the single database; writes pause now")
            self._restore_single()
            self._mark(stage="applying")
        self._apply()

    def _stop_database_nodes(self) -> None:
        # The standby first: while it still holds a copy, the witness is needed to say which member is the primary.
        for node in sorted(model.nodes(self.store.load()), key=lambda n: n.get("database_member") != "standby"):
            self.say(f"stopping {node['name']} and removing its copy")
            try:
                self._wipe(node["name"])
            except FleetError as exc:
                self.say(f"warning: {node['name']} was not reached ({exc}); wipe it before it is used again")
            self._hold(node["name"], True)

    def disable(self) -> dict[str, Any]:
        self._require(self.plan("disable"))
        control = self._control()

        def body() -> dict[str, Any]:
            stage = self._stage()
            # Once the copies are gone there is no quorum to ask, and nothing to move the primary from.
            if stage is None or (stage == "removing" and self._standby_joined()):
                self._make_primary(control)
            self._return_to_single()
            return {"database_failover": "off"}

        return self._guard("disable", None, body)

    def rollback(self) -> dict[str, Any]:
        """Undo an `enable` that did not finish, or finish an interrupted return to the single database. Any other
        unfinished change is repeated, not undone."""
        last = self.last_change()
        if not last or last.get("status") in {"done", "rolled-back"}:
            raise ValidationError("There is no unfinished database change")
        stage = self._stage()
        if stage is None and last["action"] != "enable":
            # Nothing else changes where the data is, so the journal only has to stop blocking the next change.
            self._finish("rolled-back")
            return {"rolled_back": last["action"], "note": "repeat the change, or run `database status` to check the cluster"}
        if stage is not None or model.active(self.store.load()):
            if stage is None or (stage == "removing" and self._standby_joined()):
                self._refuse_unless_control_is_current(self._control())
            try:
                self._return_to_single()
            except BaseException:
                self._finish("failed")
                raise
        self._finish("rolled-back")
        return {"rolled_back": last["action"], "database_failover": "off"}

    def _make_primary(self, name: str) -> None:
        if self.leader() == name:
            return
        self._wait(f"{name} to hold a synchronous copy", lambda: self._synchronous(name), 600)
        self.say(f"moving the primary to {name}")
        self._on(self._control(), f"{MEMBER} exec -T database-member /opt/patroni/bin/patronictl -c /etc/patroni.yml switchover --candidate {name} --force")
        self._wait(f"{name} to be the primary", lambda: self.leader() == name, 600)

    def switchover(self) -> dict[str, Any]:
        self._require(self.plan("switchover"))
        state = self.store.load()
        leader = self.leader()
        pair = (self._control(), model.member(state, "standby")["name"])
        target = pair[1] if leader == pair[0] else pair[0]
        self._make_primary(target)
        return {"primary": target, "previous": leader}

    def add_replica(self, name: str) -> dict[str, Any]:
        self._require(self.plan("add-replica", name))

        def body() -> dict[str, Any]:
            self._wipe(name)
            self.say(f"installing {name}")
            self.install(name)
            self._join_data(name, synchronous=False)
            self._apply()
            return {"added": name, "member": "replica"}

        return self._guard("add-replica", name, body)

    def remove_replica(self, name: str) -> dict[str, Any]:
        self._require(self.plan("remove-replica", name))

        def body() -> dict[str, Any]:
            self._wipe(name)
            self.store.remove_node(self.store.load(), name)
            self._apply()
            return {"removed": name}

        return self._guard("remove-replica", name, body)

    def replace(self, old: str, new: str) -> dict[str, Any]:
        """Put `new`, added disabled, in the place of a standby or witness, usually one that died."""
        self._require(self.plan("replace", old, new))
        state = self.store.load()
        kind = state["nodes"][old]["database_member"]
        control = self._control()

        def body() -> dict[str, Any]:
            if kind == "standby" and self.leader() == old:
                raise ValidationError(f"{old} is the primary. Move it first: database switchover")
            try:
                self._wipe(old)
            except FleetError as exc:
                self.say(f"{old} was not reached ({exc}); it is replaced without it")
            listing = self._on(control, f"{ETCD} exec -T etcd /usr/local/bin/etcdctl member list -w json")
            stale = [member for member in json.loads(listing).get("members", []) if member.get("name") == old]
            for member in stale:
                self._on(control, f"{ETCD} exec -T etcd /usr/local/bin/etcdctl member remove {member['ID']:x}")
            with self.store.transaction() as candidate:
                candidate["nodes"][old]["enabled"] = False
                candidate["nodes"][new].update({"enabled": True, "draining": True})
                candidate["features"]["database_cluster"] = {**model.section(candidate), "joined": [*model.section(candidate).get("joined", []), new]}
            address = model.bracketed(model.address(self.store.load(), self.store.load()["nodes"][new]))
            self._on(control, f"{ETCD} exec -T etcd /usr/local/bin/etcdctl member add {new} --peer-urls=http://{address}:{model.ETCD_PEER_PORT}")
            # The survivors learn the new member's address for their access rules and their member lists.
            for node in (control, *[n["name"] for n in model.nodes(self.store.load()) if n["name"] != new]):
                self.push(node)
                self._on(node, "./firewall.sh")
            self.say(f"installing {new}")
            self.install(new)
            self._wait("the three etcd members", self._etcd_healthy)
            if kind == "standby":
                self._join_data(new, synchronous=True)
                # The router names the standby's address; recreating it moves no data and takes seconds.
                self._on(control, f"{COMPOSE} up -d --no-deps --force-recreate --wait control-db")
            else:
                self._hold(new, False)
            self.store.remove_node(self.store.load(), old)
            self._apply()
            return {"replaced": old, "with": new, "member": kind}

        return self._guard("replace", old, body)

    def status(self) -> dict[str, Any]:
        state = self.store.load()
        result: dict[str, Any] = {"database_failover": "on" if model.active(state) else "off",
                                  "connection_pooling": "on" if model.pooled(state) else "off",
                                  "database_nodes": {n["name"]: n.get("database_member") for n in model.nodes(state)},
                                  "last_change": self.last_change()}
        if not model.active(state):
            return result
        try:
            rows = self.members()
            result["members"] = [{"name": r.get("Member"), "role": r.get("Role"), "state": r.get("State"), "lag_mb": r.get("Lag in MB")} for r in rows]
        except FleetError as exc:
            result["members_error"] = str(exc)[:300]
        try:
            self._etcd_healthy()
            result["etcd"] = "healthy"
        except FleetError as exc:
            result["etcd"] = str(exc)[:300]
        healthy = result.get("etcd") == "healthy" and any(m["role"] == "Sync Standby" and m["state"] == "streaming" for m in result.get("members", []))
        result["protected"] = healthy
        return result

    def set_pooler(self, enabled: bool) -> dict[str, Any]:
        """Turn connection pooling on or off; `apply-config` then restarts the application services."""
        with self.store.transaction() as candidate:
            candidate["features"]["database_pooler"] = {"enabled": enabled}
        self._apply()
        return {"connection_pooling": "on" if enabled else "off"}
