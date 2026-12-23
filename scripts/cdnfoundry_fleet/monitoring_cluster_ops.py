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

from . import monitoring_cluster as model
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now
from .object_store import LifecyclePlan
from .state import FleetState

COMPOSE = "docker compose --env-file .env.prod"
WAIT_SECONDS = 600
UNFINISHED = frozenset({"running", "failed"})
# The containers of a duty, and how Fleet knows the new member answers.
CONTAINERS = {"prometheus": ("prometheus", "blackbox"), "central": ("prometheus", "blackbox"), "alertmanager": ("alertmanager",),
              "loki": ("loki-gateway", "loki", "loki-data-init"), "grafana": ("grafana", "grafana-plugins-init")}
READY = {"prometheus": ("prometheus", "http://127.0.0.1:9090/-/ready"), "central": ("prometheus", "http://127.0.0.1:9090/-/ready"),
         "alertmanager": ("alertmanager", "http://127.0.0.1:9093/-/ready"), "loki": ("loki-gateway", "http://127.0.0.1:2019/healthz"),
         "grafana": ("grafana", "http://127.0.0.1:3000/api/health")}


class MonitoringOps:
    def __init__(self, store: FleetState, work: Path, *, run: Callable[[str, str], str], push: Callable[[str], None], apply_config: Callable[[], Any],
                 installed: Callable[[], set[str]], say: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.monotonic) -> None:
        self.store, self.run, self.push, self.apply_config, self.installed = store, run, push, apply_config, installed
        self.say, self.sleep, self.now = say, sleep, now
        self.journal = Path(work) / "monitoring-change.json"

    def last_change(self) -> dict[str, Any] | None:
        return load_json(self.journal) if self.journal.exists() else None

    def plan(self, action: str, service: str, member: str | None, *, other: str | None = None, region: str | None = None) -> LifecyclePlan:
        state = self.store.load()
        result = model.plan(state, action, service, member, other=other, region=region, installed=self.installed())
        last = self.last_change()
        if not result.refusal and last and last.get("status") in UNFINISHED:
            result.refusal = f"The last monitoring change ({last.get('action')} {last.get('node')}) is {last.get('status')}. Run `monitoring rollback` first"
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
        self._finish("done")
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
