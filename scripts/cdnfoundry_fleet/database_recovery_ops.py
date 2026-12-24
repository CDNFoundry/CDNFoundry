"""`cdnfoundry-fleet database-recovery ...`: turn return-to-any-minute on and off, and restore.

The restore itself runs beside the database, in the `database-backup` service (docker/control-db/database_recovery.py).
Fleet decides which host holds the primary, stops the writers for a switch, migrates, and asks the control plane to
publish again. A restore is always prepared as a new database first; the live one changes only on a confirmed switch.
"""
from __future__ import annotations

import json
import re
import shlex
from typing import Any, Callable

from . import application, database_cluster, database_recovery as model, ha, octane
from .common import FleetError, ValidationError, atomic_json, utc_now
from .state import FleetState

COMPOSE = "docker compose --env-file .env.prod"
TOOL = f"{COMPOSE} --profile {model.PROFILE} exec -T database-backup python3 /usr/local/lib/cdnf/database_recovery.py"
# Writers that stop while the database is exchanged. DNS and HTTP traffic do not pass through them.
WRITERS = ("web", "horizon", "scheduler", "notifier", "log-pusher", "edge-control")
APPLICATION_WRITERS = ("web", "horizon", "scheduler")
DATABASE_NAME = re.compile(r"^cdnf_(restore|before)_[0-9]{8}_[0-9]{6}$")
# `run(node, command, stdin)` runs a shell command in the node's deploy directory and raises FleetError on a non-zero exit.
Run = Callable[[dict[str, Any], str, "str | None"], str]


class RecoveryOps:
    def __init__(self, store: FleetState, *, run: Run, apply_config: Callable[[], Any], leader: Callable[[], str | None],
                 say: Callable[[str], None] = print) -> None:
        self.store, self.run, self.apply_config, self.leader, self.say = store, run, apply_config, leader, say

    # -- helpers --------------------------------------------------------------------------------------

    def _control(self) -> str:
        """The control node that runs the writers: with a standby, the active one."""
        state = self.store.load()
        if ha.enabled(state):
            return ha.control_nodes(state)[0]["name"]
        return database_cluster.control_node(state)["name"]

    def _primary(self) -> str:
        """The node whose database takes writes."""
        state = self.store.load()
        if not database_cluster.active(state):
            return self._control()
        name = self.leader()
        if not name:
            raise ValidationError("No primary database member answers; see `database status`")
        return name

    def _on(self, node: str, command: str) -> str:
        return self.run(self.store.load()["nodes"][node], command, None)

    def _require_enabled(self) -> None:
        if not model.enabled(self.store.load()):
            raise ValidationError("Database recovery is off; `database-recovery configure` turns it on")

    def _tool(self, *arguments: str) -> dict[str, Any]:
        self._require_enabled()
        output = self._on(self._primary(), f"{TOOL} {' '.join(shlex.quote(a) for a in arguments)}")
        try:
            return json.loads(output.strip().splitlines()[-1])
        except (IndexError, ValueError) as exc:
            raise FleetError(f"The database recovery service gave no readable answer: {output.strip()[-300:]}") from exc

    # -- on and off -----------------------------------------------------------------------------------

    def settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        """The complete entry that `changes` would give, validated against this fleet."""
        state = self.store.load()
        current = model.section(state)
        repository = {key: value for key, value in (changes.get("repository") or {}).items() if value is not None}
        if repository.get("type") in (None, (current.get("repository") or {}).get("type")):
            repository = {**(current.get("repository") or {}), **repository}
        entry = model.normalize({**current, **{k: v for k, v in changes.items() if v is not None and k != "repository"},
                                 "repository": repository})
        if reason := model.refusal(state, entry):
            raise ValidationError(reason)
        if entry["repository"]["type"] == "s3":
            missing = [name for name in (model.ACCESS_SECRET, model.KEY_SECRET) if not self.store.secret_path(name).exists()]
            if missing:
                raise ValidationError(f"Store the repository keys first: set-secret --secret {missing[0]} --from-file <file>")
        return entry

    def plan_configure(self, entry: dict[str, Any]) -> list[str]:
        repository = entry["repository"]
        where = (f"s3://{repository['bucket']}{repository['path']} at {repository['endpoint']}" if repository["type"] == "s3"
                 else f"the directory {repository['path']} on the database host, which is lost with that host")
        first = not model.enabled(self.store.load())
        return [f"Store the control database's log and backups, encrypted, in {where}",
                f"Keep {entry['keep_days']} days; a full backup every {entry['full_days']} days, changes every hour",
                f"Let at most {entry['queue_max_mib']} MiB of log wait while the repository does not answer",
                f"Try a restore every {entry['trial_hours']} hours",
                *(["PostgreSQL restarts once; the panels and the API cannot write for some seconds"] if first else []),
                "Keep a copy of the vault elsewhere: without it the encrypted repository cannot be read"]

    def configure(self, entry: dict[str, Any]) -> dict[str, Any]:
        previous = model.section(self.store.load())
        self.store.configure_feature(self.store.load(), "database_recovery", entry)
        try:
            self._apply()
        except BaseException:
            self.store.configure_feature(self.store.load(), "database_recovery", previous or {"enabled": False})
            raise
        self.say("taking the first backup")
        try:
            backup = self._tool("backup")
        except FleetError as exc:
            return {"database_recovery": "on", "warning": f"the first backup did not finish; check the repository and its keys: {exc}"}
        return {"database_recovery": "on", "first_backup": backup}

    def disable(self) -> dict[str, Any]:
        self._require_enabled()
        control = self._control()
        self.store.configure_feature(self.store.load(), "database_recovery", {"enabled": False})
        self.stop_service()
        self._apply()
        if not database_cluster.active(self.store.load()):
            # Its record would otherwise age and keep the alerts firing.
            self._on(control, f"{COMPOSE} exec -T control-db psql -q -U cdnf -d cdnf -c "
                              + shlex.quote("delete from database_recovery_status"))
        else:
            self._on(self._primary(), f"{COMPOSE} --profile database-member exec -T database-member psql -q -U cdnf -d cdnf -c "
                                      + shlex.quote("delete from database_recovery_status"))
        return {"database_recovery": "off", "repository": "kept as it is; remove it yourself when it is no longer needed"}

    def stop_service(self) -> None:
        """Remove the backup service. It left the rendered Compose file, so it is found by its label."""
        state = self.store.load()
        self.say("stopping the backup service")
        for node in sorted({*[n["name"] for n in ha.control_nodes(state)], *[n["name"] for n in database_cluster.nodes(state)]}):
            try:
                self._on(node, 'for id in $(docker ps -aq --filter "label=com.docker.compose.project.working_dir=$PWD" '
                               '--filter label=com.docker.compose.service=database-backup); do docker rm -f "$id"; done')
            except FleetError as exc:
                self.say(f"warning: {node} was not reached: {exc}")

    def _apply(self) -> None:
        self.say("applying the configuration")
        outcome = self.apply_config()
        if outcome is not None and not getattr(outcome, "ok", True):
            raise FleetError(f"Activation failed at {getattr(outcome, 'failed', None)}: {getattr(outcome, 'detail', '')}")

    # -- copies ---------------------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        state = self.store.load()
        if not model.enabled(state):
            return {"database_recovery": "off"}
        settings = {key: value for key, value in model.section(state).items() if key != "enabled"}
        try:
            return {"database_recovery": "on", "settings": settings, **self._tool("status")}
        except FleetError as exc:
            return {"database_recovery": "on", "settings": settings, "error": str(exc)[:600]}

    def backup(self, kind: str | None = None) -> dict[str, Any]:
        return self._tool("backup", *(["--type", kind] if kind else []))

    def trial(self) -> dict[str, Any]:
        return self._tool("trial")

    def restore_point(self, name: str) -> dict[str, Any]:
        return self._tool("restore-point", name)

    def restore_point_before(self, what: str) -> None:
        """Taken before risky work. With recovery on, work that cannot be undone to this moment does not start."""
        if not model.enabled(self.store.load()):
            return
        name = f"before-{what}-{re.sub(r'[^0-9]', '', utc_now())[:14]}"[:60]
        self.say(f"taking the database restore point {name}")
        try:
            self.restore_point(name)
        except FleetError as exc:
            raise ValidationError("Nothing was changed: the restore point could not be stored. Repair the backup repository "
                                  f"(`database-recovery status`), or turn database recovery off first. Cause: {exc}") from exc

    # -- restore --------------------------------------------------------------------------------------

    def prepare(self, *, at: str | None = None, point: str | None = None) -> dict[str, Any]:
        self.say("restoring the chosen moment into a new database beside the live one")
        return self._tool("prepare", *(["--time", at] if at else []), *(["--point", point] if point else []))

    @staticmethod
    def describe(plan: dict[str, Any]) -> list[str]:
        lines = [f"Restored: {plan['chosen']}, into the database {plan['database']}",
                 "It holds " + ", ".join(f"{value} {key}" for key, value in plan["rows"].items() if key != "migrations")]
        lost = plan.get("lost")
        if lost is None:
            return [*lines, "There is no live platform to compare with, so access is as it was at that moment: after the switch, "
                    "review the users, their roles and domains, the API tokens and the edges."]
        def names(key: str) -> str:
            entry = lost[key]
            return f"{entry['count']}" + (f" ({', '.join(entry['names'][:10])}{', ...' if entry['count'] > 10 else ''})" if entry["count"] else "")
        lines += ["Switching to it loses what happened after that moment:",
                  f"  domains created since, which are removed from DNS and the edges: {names('domains_created_since')}",
                  f"  domains whose later changes are lost: {names('domains_changed_since')}",
                  f"  domains that come back: {names('domains_coming_back')}",
                  f"  DNS records changed or added: {lost['records_changed']}",
                  f"  security rules: {lost['rules_changed']}, users: {lost['users_changed']}, "
                  f"API tokens: {lost['tokens_changed']}, edges added: {lost['edges_added']}"]
        if lost.get("users_returning_disabled", {}).get("count"):
            lines.append(f"  users deleted since, which come back disabled: {names('users_returning_disabled')}")
        if lost.get("edges_returning_revoked", {}).get("count"):
            lines.append(f"  edges deleted since, which come back disabled and revoked: {names('edges_returning_revoked')}")
        if "changes_since_in_audit_log" in lost:
            lines.append(f"  entries in the audit log since then: {lost['changes_since_in_audit_log']} (the log itself is kept)")
        lines.append("Kept from the live database: the audit log, user addresses, roles, passwords, two-factor and disabled accounts, "
                     "domain assignments, API tokens and their limits, edge identities, and what DNS and the edges already hold.")
        return lines

    def _writers(self) -> list[tuple[str, str, bool]]:
        """(node, services, required) of every node that runs a service writing to the control database."""
        state = self.store.load()
        found = []
        for name, node in sorted(state["nodes"].items()):
            if node["role"] == application.ROLE:
                services, required = APPLICATION_WRITERS, bool(node.get("enabled", True))
            elif name == self._control():
                services, required = WRITERS, True
            else:
                continue
            services = (*services, octane.SERVICE) if octane.enabled(node) else services
            found.append((name, " ".join(services), required))
        return found

    def _stop_writers(self) -> None:
        self.say("stopping the writers; DNS and HTTP traffic keep running")
        for node, services, required in self._writers():
            try:
                self._on(node, f"{COMPOSE} stop {services}")
            except FleetError as exc:
                if required:
                    raise
                self.say(f"warning: the disabled node {node} was not reached: {exc}")

    def _start_writers(self) -> None:
        failed = []
        for node, services, required in self._writers():
            if not required:
                continue
            try:
                self._on(node, f"{COMPOSE} up -d --no-deps {services}")
            except FleetError as exc:
                failed.append(f"{node}: {exc}")
        if failed:
            raise FleetError("The writers did not start on every node: " + "; ".join(failed))

    def _switch_state(self) -> dict[str, Any]:
        return self._tool("switch-state")

    def _idle(self) -> dict[str, Any]:
        state = self._switch_state()
        if state["running"]:
            raise ValidationError("A switch is still running beside the database; wait for it to end, then look again with `database-recovery status`")
        return state

    def _record_path(self):
        return self.store.state_dir / "database-restore.json"

    def _record(self, database: str, phase: str, **extra: Any) -> None:
        atomic_json(self._record_path(), {"at": utc_now(), "from": database, "phase": phase, **extra}, 0o600)

    def _last_record(self) -> dict[str, Any]:
        try:
            return json.loads(self._record_path().read_text())
        except (OSError, ValueError):
            return {}

    def switch(self, database: str, *, without_live: bool = False) -> dict[str, Any]:
        """Exchange the live database for a prepared or kept one. A failure leaves the live database as it was."""
        self._require_enabled()
        if not DATABASE_NAME.fullmatch(database):
            raise ValidationError("Give the database that `restore` or `status` named, such as cdnf_restore_20261224_140400")
        if self._idle()["interrupted"]:
            raise ValidationError("A switch was cut off before it ended; run `database-recovery finish` or `database-recovery undo`")
        self._record(database, "switching", without_live=without_live)
        try:
            self._stop_writers()
            self.say("moving the numbers edges and DNS have seen forward, and exchanging the databases")
            result = self._tool("switch", "--database", database, *(["--without-live"] if without_live else []))
        except BaseException:
            self._recover_writers(database)
            raise
        return self._after_switch(database, result)

    def _recover_writers(self, database: str) -> None:
        """After a switch that did not answer: start the writers only when the live database is certainly untouched."""
        try:
            state = self._switch_state()
        except Exception as exc:  # an unknown state is treated as unsafe
            self.say(f"warning: the state of the switch is unknown ({exc}). The writers stay stopped; run `database-recovery finish` or `undo`")
            return
        if state["running"] or state["interrupted"] or database not in state["databases"]:
            self.say("warning: the switch is still running, was cut off, or had ended without an answer. The writers stay stopped; "
                     "when it no longer runs, `database-recovery finish` completes it and `database-recovery undo` returns to the database before it")
            return
        try:
            self._start_writers()
        except FleetError as exc:
            self.say(f"warning: {exc}")
            return
        self._record(database, "done")

    def _after_switch(self, database: str, result: dict[str, Any]) -> dict[str, Any]:
        kept = result.get("kept")
        back = f"The replaced database is kept as {kept}: `database-recovery switch --database {kept}` returns to it." if kept else ""
        control = self._control()
        try:
            self.say("applying the schema of this release")
            self._on(control, f"{COMPOSE} --profile tools run --rm --no-deps migrate")
            self._start_writers()
            self.say("publishing to DNS and the edges")
            self._on(control, f"{COMPOSE} exec -T core php artisan cdnf:control:republish")
        except FleetError as exc:
            raise FleetError(f"The database is switched, but a later step failed: {exc}. Repair it and run "
                             f"`database-recovery finish`. {back}") from exc
        self._record(database, "done", kept=kept)
        return {**result, "note": back}

    def finish(self) -> dict[str, Any]:
        """Complete a switch that was cut off, at whatever step: the databases, the schema, the writers and publishing."""
        state, last = self._idle(), self._last_record()
        interrupted = state["interrupted"]
        if not interrupted and last.get("phase") != "switching":
            raise ValidationError("There is no switch to finish")
        self._stop_writers()
        result: dict[str, Any] = {"live": "cdnf", "kept": None}
        database = interrupted["source"] if interrupted else last["from"]
        if interrupted:
            result = self._tool("finish")
        elif database in state["databases"]:  # the writers were stopped, the databases were not touched
            result = self._tool("switch", "--database", database, *(["--without-live"] if last.get("without_live") else []))
        return self._after_switch(database, result)

    def undo(self) -> dict[str, Any]:
        """Return to the database as it was before a switch that was cut off before the new one took the live name."""
        state, last = self._idle(), self._last_record()
        interrupted = state["interrupted"]
        if interrupted:
            database = interrupted["source"]
            result = self._tool("undo")
        elif last.get("phase") == "switching" and last["from"] in state["databases"]:
            database, result = last["from"], {"undone": True}
        else:
            raise ValidationError("There is no cut-off switch to undo. A switch that ended is returned with "
                                  "`database-recovery switch --database <the cdnf_before_ database>`")
        self._start_writers()
        self._record(database, "done")
        return result

    def publish(self) -> dict[str, Any]:
        control = self._control()
        self._on(control, f"{COMPOSE} exec -T core php artisan cdnf:control:republish")
        return {"published": True}

    def remove(self, database: str) -> dict[str, Any]:
        if not DATABASE_NAME.fullmatch(database):
            raise ValidationError("Only a database that a restore created can be removed")
        return self._tool("remove", "--database", database)

    def domain(self, name: str, database: str, *, apply: bool = False) -> dict[str, Any]:
        result = self._tool("domain", "--name", name, "--database", database, *(["--apply"] if apply else []))
        if apply:
            self._on(self._control(), f"{COMPOSE} exec -T core php artisan cdnf:control:republish --domain={shlex.quote(name)}")
        return result
