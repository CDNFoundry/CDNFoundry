"""`cdnfoundry-fleet monitoring ...`: add, remove and replace a monitoring member.

A new member serves before anything points at it, and the old one stops only after nothing does. A member whose removal
would leave no working instance is refused. A failed step restores the inventory from before the change and activates it.
"""
from __future__ import annotations

import copy
import shlex
import time
from pathlib import Path
from typing import Any, Callable

from . import ha
from . import monitoring_cluster as model
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now
from .object_store import LifecyclePlan
from .state import FleetState

COMPOSE = "docker compose --env-file .env.prod"
WAIT_SECONDS = 600
UNFINISHED = frozenset({"running", "failed", "waiting"})
MOVE = "move"
# The containers of a duty, and how Fleet knows the new member answers.
CONTAINERS = {"prometheus": ("prometheus", "blackbox"), "central": ("prometheus", "blackbox"), "alertmanager": ("alertmanager",),
              "loki": ("loki-gateway", "loki", "loki-data-init"), "grafana": ("grafana", "grafana-plugins-init")}
READY = {"prometheus": ("prometheus", "http://127.0.0.1:9090/-/ready"), "central": ("prometheus", "http://127.0.0.1:9090/-/ready"),
         "alertmanager": ("alertmanager", "http://127.0.0.1:9093/-/ready"), "loki": ("loki-gateway", "http://127.0.0.1:2019/healthz"),
         "grafana": ("grafana", "http://127.0.0.1:3000/api/health")}


class MonitoringOps:
    def __init__(self, store: FleetState, work: Path, *, run: Callable[[str, str], str], push: Callable[[str], None], apply_config: Callable[[], Any],
                 installed: Callable[[], set[str]], say: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.monotonic, install: Callable[[str], None] | None = None,
                 reachable: Callable[[], set[str]] | None = None, check_render: Callable[[dict[str, Any]], None] | None = None,
                 check_dns: Callable[[], dict[str, tuple[bool, str]]] | None = None, held: Callable[[], bool] | None = None) -> None:
        self.store, self.run, self.push, self.apply_config, self.installed = store, run, push, apply_config, installed
        self.say, self.sleep, self.now = say, sleep, now
        self.install, self.reachable, self.check_render, self.check_dns, self.held = install, reachable, check_render, check_dns, held
        self.journal = Path(work) / "monitoring-change.json"

    def last_change(self) -> dict[str, Any] | None:
        return load_json(self.journal) if self.journal.exists() else None

    def plan(self, action: str, service: str, member: str | None, *, other: str | None = None, region: str | None = None) -> LifecyclePlan:
        state = self.store.load()
        result = model.plan(state, action, service, member, other=other, region=region, installed=self.installed())
        last = self.last_change()
        if not result.refusal and last and last.get("status") in UNFINISHED:
            again = f"Run `monitoring move --member {last.get('node')}` again to finish it, or `monitoring rollback`" if last.get("action") == MOVE \
                else "Run `monitoring rollback` first"
            result.refusal = f"The last monitoring change ({last.get('action')} {last.get('node')}) is {last.get('status')}. {again}"
            result.steps = []
        return result

    # -- host side ---------------------------------------------------------------------------------------

    def _answers(self, node: str, service: str) -> bool:
        container, url = READY[service]
        try:
            self.run(node, f"{COMPOSE} exec -T {container} wget -qO- {shlex.quote(url)}")
        except FleetError:
            return False
        return True

    def _wait(self, label: str, condition: Callable[[], bool]) -> None:
        deadline = self.now() + WAIT_SECONDS
        while not condition():
            if self.now() >= deadline:
                raise FleetError(f"Timed out after {WAIT_SECONDS}s waiting for {label}")
            self.sleep(5)

    def _activate(self, label: str) -> None:
        self.say(f"  activating: {label}")
        outcome = self.apply_config()
        if outcome is not None and not getattr(outcome, "ok", True):
            raise FleetError(f"Activation failed at {getattr(outcome, 'failed', None)}: {getattr(outcome, 'detail', '')}")

    def _start(self, node: str, service: str) -> None:
        """Bring the new member up from its own bundle before any other host points at it."""
        self.say(f"  starting {service} on {node}")
        self.push(node)
        self.run(node, "./validate.sh && ./start.sh")
        self._wait(f"{service} on {node} to answer", lambda: self._answers(node, service))

    def _stop(self, node: str, service: str) -> None:
        """Remove the containers of a duty the node no longer has. A container another duty still uses stays."""
        still = {container for duty in model.duties(self.store.load(), node) for container in CONTAINERS[duty]}
        self.say(f"  stopping {service} on {node}")
        for container in CONTAINERS[service]:
            if container in still:
                continue
            # The new bundle no longer names the service, so Compose cannot address it: find its container by its labels.
            self.run(node, 'docker ps -aq --filter "label=com.docker.compose.project.working_dir=$PWD" '
                           f'--filter "label=com.docker.compose.service={container}" | xargs -r docker rm -f')

    def _require_others(self, service: str, leaving: str, state: dict[str, Any]) -> None:
        """Removing a member must leave one that works."""
        if service == "prometheus":
            others = [n for n in model.regions(state).get(model.region_of(state, leaving) or "", []) if n != leaving]
        elif service == "central":
            others = [n for n in model.centrals(state) if n != leaving]
        elif service == "alertmanager":
            others = [n for n in model.alertmanagers(state) if n != leaving]
        else:
            return
        answering = [n for n in others if self._answers(n, service)]
        needed = model.MINIMUM_ALERTMANAGERS if service == "alertmanager" else 1
        if len(answering) < needed:
            raise ValidationError(f"Only {len(answering)} other {service} member(s) answer ({', '.join(answering) or 'none'}); removing {leaving} needs {needed}. "
                                  "Repair the others first")

    # -- journal -----------------------------------------------------------------------------------------

    def _guard(self, action: str, node: str, snapshot: dict[str, Any], body: Callable[[], dict[str, Any]], *, started: list[list[str]]) -> dict[str, Any]:
        atomic_json(self.journal, {"action": action, "node": node, "status": "running", "started_at": utc_now(), "snapshot": snapshot, "started": started}, 0o600)
        try:
            result = body()
        except Exception as exc:
            self.say(f"monitoring {action} {node} failed: {exc}")
            try:
                self.rollback()
            except Exception as again:
                self._finish("failed")
                raise FleetError(f"monitoring {action} {node} failed ({exc}) and the rollback did not finish ({again}). Fix the cause, then run `monitoring rollback`") from exc
            raise FleetError(f"monitoring {action} {node} failed ({exc}); the previous state is active again") from exc
        self._finish("waiting" if result.get("waiting") else "done")
        return result

    def _finish(self, status: str) -> None:
        record = load_json(self.journal)
        record.update({"status": status, "finished_at": utc_now()})
        if status in {"done", "rolled-back"}:
            record.pop("snapshot", None)
        atomic_json(self.journal, record, 0o600)

    def rollback(self) -> dict[str, Any]:
        record = self.last_change()
        if not record or record.get("status") not in UNFINISHED:
            raise ValidationError("There is no unfinished monitoring change to roll back")
        self.say(f"rolling back monitoring {record['action']} {record['node']}")
        if record["action"] == MOVE:
            return self._rollback_move(record)
        self.store.restore(record["snapshot"])
        self._activate("the inventory from before the change")
        for node, service in record.get("started", []):
            self._stop(node, service)
        self._finish("rolled-back")
        return {"rolled_back": record["action"], "node": record["node"]}

    # -- changes -----------------------------------------------------------------------------------------

    def _require(self, plan: LifecyclePlan) -> None:
        if plan.refusal:
            raise ValidationError(plan.refusal)

    def _configure(self, value: dict[str, Any]) -> None:
        self.store.configure_feature(self.store.load(), model.FEATURE, value)

    def add(self, service: str, member: str, *, region: str | None = None) -> dict[str, Any]:
        self._require(self.plan("add", service, member, region=region))
        state = self.store.load()
        snapshot = copy.deepcopy(state)

        def body() -> dict[str, Any]:
            self._configure(model.changed(state, service, add=member, region=region or state["nodes"][member]["region"]))
            self._start(member, service)
            self._activate(f"the other hosts with {member}")
            return {"added": member, "service": service}

        return self._guard("add", member, snapshot, body, started=[[member, service]])

    def remove(self, service: str, member: str) -> dict[str, Any]:
        self._require(self.plan("remove", service, member))
        state = self.store.load()
        self._require_others(service, member, state)
        snapshot = copy.deepcopy(state)

        def body() -> dict[str, Any]:
            self._configure(model.changed(state, service, remove=member, region=model.region_of(state, member) if service == "prometheus" else None))
            self._activate(f"the other hosts without {member}")
            self._stop(member, service)
            return {"removed": member, "service": service}

        return self._guard("remove", member, snapshot, body, started=[])

    def replace(self, service: str, member: str, other: str) -> dict[str, Any]:
        self._require(self.plan("replace", service, member, other=other))
        state = self.store.load()
        snapshot = copy.deepcopy(state)
        region = model.region_of(state, member) if service == "prometheus" else None

        def body() -> dict[str, Any]:
            self._configure(model.changed(state, service, add=other, remove=member, region=region))
            self._start(other, service)
            self._activate(f"the other hosts with {other} instead of {member}")
            self._stop(member, service)
            return {"replaced": member, "with": other, "service": service}

        return self._guard("replace", member, snapshot, body, started=[[other, service]])

    def disable(self, service: str, *, region: str | None = None) -> dict[str, Any]:
        self._require(self.plan("disable", service, None, region=region))
        state = self.store.load()
        snapshot = copy.deepcopy(state)
        names = model.regions(state)[region] if service == "prometheus" else model.members(state, service)
        value = model.configuration(state)
        if service == "prometheus":
            value["regions"].pop(region)
        else:
            value.pop(service)

        def body() -> dict[str, Any]:
            self._configure(value)
            self._activate(f"the other hosts without the extra {service} members")
            for name in names:
                self._stop(name, service)
            return {"disabled": service, "region": region, "stopped_on": names}

        return self._guard("disable", region or service, snapshot, body, started=[])

    # -- moving the monitoring host ------------------------------------------------------------------------------

    def _resumable(self, target: str | None) -> dict[str, Any] | None:
        record = self.last_change()
        if record and record.get("status") in UNFINISHED and record.get("action") == MOVE and record.get("node") == target:
            return record
        return None

    def plan_move(self, target: str | None, *, failed: bool = False) -> LifecyclePlan:
        record = self._resumable(target)
        state = record["snapshot"] if record else self.store.load()
        failed = bool(record.get("failed")) if record else failed
        result = model.plan_move(state, target, installed=self.installed(), reachable=self.reachable() if self.reachable else set(state["nodes"]),
                                 failed=failed)
        last = self.last_change()
        if not result.refusal and not record and last and last.get("status") in UNFINISHED:
            result.refusal = (f"The last monitoring change ({last.get('action')} {last.get('node')}) is {last.get('status')}. "
                              + (f"Run `monitoring move --member {last.get('node')}` again to finish it, or `monitoring rollback`"
                                 if last.get("action") == MOVE else "Run `monitoring rollback` first"))
        if not result.refusal and self.held and self.held():
            result.refusal = "A rollout in waves is held. Finish it with `rollout resume`, or return its hosts with `rollout rollback`, first"
        if not result.refusal and self.check_render:
            try:
                self.check_render(model.moved(state, str(target), failed=failed))
            except FleetError as exc:
                result.refusal = f"The fleet could not be rendered with monitoring on {target}: {exc}"
        if result.refusal:
            result.steps = []
        return result

    def move(self, target: str, *, failed: bool = False, dns_ready: bool = False) -> dict[str, Any]:
        """Move the monitoring stack, and the central logs on it, to another host. Safe to run again after any stop."""
        record = self._resumable(target)
        self._require(self.plan_move(target, failed=failed))
        snapshot = record["snapshot"] if record else copy.deepcopy(self.store.load())
        failed = bool(record.get("failed")) if record else failed
        old = model.monitoring_host(snapshot)
        atomic_json(self.journal, {"action": MOVE, "node": target, "from": old, "failed": failed, "status": "running",
                                   "started_at": utc_now(), "snapshot": snapshot}, 0o600)
        try:
            result = self._move(snapshot, old, target, failed=failed, dns_ready=dns_ready)
        except Exception as exc:
            self.say(f"monitoring move to {target} failed: {exc}")
            if failed:  # there is no working host to return to
                self._finish("failed")
                raise FleetError(f"monitoring move to {target} failed ({exc}). Fix the cause, then run the same command again") from exc
            try:
                self.rollback()
            except Exception as again:
                self._finish("failed")
                raise FleetError(f"monitoring move to {target} failed ({exc}) and the rollback did not finish ({again}). "
                                 "Fix the cause, then run the move again or `monitoring rollback`") from exc
            raise FleetError(f"monitoring move to {target} failed ({exc}); {old} is the monitoring host again. "
                             f"If you already pointed the grafana and telemetry names at {target}, point them back") from exc
        self._finish("waiting" if result.get("waiting") else "done")
        return result

    def _move(self, snapshot: dict[str, Any], old: str, target: str, *, failed: bool, dns_ready: bool) -> dict[str, Any]:
        self._set_moved(model.moved(snapshot, target, failed=failed), old)
        if target == old:
            self._activate(f"the log collectors send to {target}")
            return {"moved_to": target, "from": old, "stacks": "unchanged"}
        self.say(f"  starting the monitoring stack on {target}")
        if target in self.installed() or self.install is None:
            self.push(target)
            self.run(target, "./validate.sh && ./start.sh")
        else:
            self.install(target)
        self._wait_stack(target)
        if waiting := self._not_ready(target, dns_ready=dns_ready):
            self.say(f"  waiting: {waiting}")
            return {"waiting": waiting, "moved_to": None, "from": old,
                    "next": f"run `monitoring move --member {target}` again, or `monitoring rollback`; {old} still serves until then"}
        self._activate(f"the other hosts use {target}")
        self._wait_stack(target)
        if not failed:
            for node in self._left_behind(snapshot, target):
                self._stop_stack(node, model.STACK)
        return {"moved_to": target, "from": old, "history_copied": False, "history_kept_on": old}

    def _set_moved(self, source: dict[str, Any], old: str) -> None:
        """Write only what a move changes, from `source`, so anything else edited since stays."""
        current = self.store.load()
        for feature in ("monitoring", "logs"):
            current["features"][feature] = copy.deepcopy(source["features"][feature])
        if old in current["nodes"] and old in source["nodes"]:
            current["nodes"][old]["enabled"] = source["nodes"][old].get("enabled", True)
        self.store.restore(current)

    def _not_ready(self, target: str, *, dns_ready: bool) -> str | None:
        """Why the other hosts must not be pointed at `target` yet: its names still lead elsewhere, or it has no certificate for them."""
        state = self.store.load()
        operator = state["global"]["operator_domain"]
        names = [f"grafana.{operator}", f"telemetry.{operator}"]
        node = state["nodes"][target]
        if not dns_ready and self.check_dns:
            found = self.check_dns()
            wrong = [f"{name} ({found[name][1]})" for name in names if name in found and not found[name][0]]
            if wrong:
                addresses = ", ".join(a for a in (node.get("public_ipv4"), node.get("public_ipv6")) if a)
                return f"point {' and '.join(names)} at {addresses} in DNS. Not yet: {'; '.join(wrong)}"
        bind = node.get("bind_ipv4")
        connect = bind if bind and bind != "0.0.0.0" else "127.0.0.1"
        probe = (f"echo | openssl s_client -connect {connect}:8444 -servername {shlex.quote(names[1])} 2>/dev/null "
                 "| grep -q 'BEGIN CERTIFICATE'")
        try:
            self._wait(f"a certificate for {names[1]} on {target}", lambda: self._succeeds(target, probe))
        except FleetError as exc:
            return f"{exc}. Check the DNS records, TCP 80 and 443 to {target}, or give your own certificate with management-tls"
        return None

    def _succeeds(self, node: str, command: str) -> bool:
        try:
            self.run(node, command)
        except FleetError:
            return False
        return True

    def _wait_stack(self, node: str) -> None:
        state = self.store.load()
        checks = {name: f"{COMPOSE} exec -T {container} wget -qO- {shlex.quote(url)}"
                  for name, (container, url) in (("prometheus", READY["prometheus"]), ("alertmanager", READY["alertmanager"]),
                                                 ("grafana", READY["grafana"]))}
        checks["loki"] = f"{COMPOSE} exec -T loki /tools/busybox wget -qO- http://127.0.0.1:3100/ready"
        if not (state["features"].get("clickhouse_cluster") or {}).get("replicas"):
            checks["clickhouse"] = (f"{COMPOSE} exec -T clickhouse sh -c " + shlex.quote(
                'wget -qO- --header "X-ClickHouse-User: cdnf" --header "X-ClickHouse-Key: $CLICKHOUSE_PASSWORD" "http://127.0.0.1:8123/?query=SELECT%201"'))
        for name, command in checks.items():
            self._wait(f"{name} on {node} to answer", lambda command=command: self._succeeds(node, command))

    def _left_behind(self, snapshot: dict[str, Any], target: str) -> list[str]:
        """The hosts that ran part of the stack before the move: the monitoring host and, with colocated monitoring and a
        standby, the other control node that watched it."""
        hosts = [model.monitoring_host(snapshot)]
        hosts += [name for name, node in snapshot["nodes"].items() if ha.is_watcher(snapshot, node)]
        return [name for name in dict.fromkeys(hosts) if name and name != target]

    def _stop_stack(self, node: str, services: tuple[str, ...]) -> None:
        """Remove containers by their Compose labels, since the new bundle no longer names them. Named volumes stay."""
        self.say(f"  stopping the monitoring services on {node}; its volumes are kept")
        self.run(node, f"for service in {' '.join(services)}; do "
                       'ids=$(docker ps -aq --filter "label=com.docker.compose.project.working_dir=$PWD" '
                       '--filter "label=com.docker.compose.service=$service") || exit 1; '
                       '[ -z "$ids" ] || { docker stop -t 60 $ids >/dev/null && docker rm $ids >/dev/null; } || exit 1; done')

    def _rollback_move(self, record: dict[str, Any]) -> dict[str, Any]:
        """Back to the inventory from before the move. The old host serves and is checked before the new one stops."""
        snapshot, target, old = record["snapshot"], record["node"], record["from"]
        self._set_moved(snapshot, old)
        if target != old:
            # With colocated monitoring a monitoring node renders only while it is marked as running no stack.
            monitoring = self.store.load()["features"]["monitoring"]
            if monitoring["mode"] == "colocated":
                for name, node in sorted(self.store.load()["nodes"].items()):
                    if node["role"] == "monitoring":
                        self.store.configure_feature(self.store.load(), "monitoring", {**monitoring, "retire": name})
            if not record.get("failed"):
                self.say(f"  starting the monitoring stack on {old} again")
                self.push(old)
                self.run(old, "./validate.sh && ./start.sh")
                self._wait_stack(old)
        self._activate("the inventory from before the move")
        if target != old:
            self._stop_stack(target, model.STACK)
        self._finish("rolled-back")
        return {"rolled_back": MOVE, "node": target, "monitoring_host": old}

    def configure(self, settings: dict[str, int]) -> dict[str, Any]:
        value = {**model.configuration(self.store.load()), **settings}
        self._configure(value)
        return {name: model.setting(self.store.load(), name) for name in model.DEFAULTS}

    def status(self) -> dict[str, Any]:
        state = self.store.load()
        result: dict[str, Any] = {"monitoring_host": model.monitoring_host(state), "enabled": model.enabled(state),
                                  "regions": model.regions(state), "settings": {name: model.setting(state, name) for name in model.DEFAULTS},
                                  "fallback_notifications": self.store.secret_path(model.FALLBACK_SECRET).exists()}
        for service in model.SERVICES:
            if service != "prometheus":
                result[service] = model.members(state, service)
        return result
