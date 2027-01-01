"""Takes a PoP out of DNS while an upgrade restarts it, and puts it back afterwards.

A PoP that restarts refuses connections for about half a minute. DNS would still send visitors to it, so the upgrade drains the PoP
first: the control plane stops publishing its addresses, Fleet waits until resolvers have let the cached answer expire, and only then
restarts it. Fleet remembers which PoPs it drained itself. A PoP that an operator drained stays drained.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

from .common import FleetError, atomic_json, load_json
from .node_lifecycle_ops import DRAIN_GRACE_SECONDS, POLL_SECONDS, PUBLISH_SECONDS

# How long a host waits for its turn while other PoPs of its pool are out of DNS.
TURN_SECONDS = 3600
Say = Callable[[str], None]


class UpgradeDrain:
    def __init__(self, control: Callable[[str, str], dict[str, Any]], path: Path, *, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.time) -> None:
        self.control, self.path, self.sleep, self.now = control, path, sleep, now
        self._lock = threading.Lock()
        self._busy: set[str] = set()  # PoPs this run has out of DNS and will put back

    # -- what Fleet drained ---------------------------------------------------------------------------------
    def drained(self) -> dict[str, dict[str, Any]]:
        return load_json(self.path) if self.path.exists() else {}

    def _mark(self, name: str, mark: dict[str, Any] | None) -> None:
        marks = {k: v for k, v in self.drained().items() if k != name}
        if mark is not None:
            marks[name] = mark
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(self.path, marks, 0o600)

    # -- the two steps ----------------------------------------------------------------------------------------
    def out(self, name: str, say: Say) -> tuple[bool, str]:
        """Drain a PoP and wait until no resolver should still send visitors to it. True also when there is nothing to drain."""
        try:
            return self._out(name, say)
        except FleetError as exc:
            return False, f"{exc}. The host was not changed. Run the upgrade again, or run it with --no-drain to restart the PoP while DNS still publishes it"

    def back(self, name: str, say: Say) -> tuple[bool, str]:
        """Publish a PoP that Fleet drained and wait until DNS answers with it. Nothing to do for any other PoP."""
        mark = self.drained().get(name)
        if mark is None:
            return True, ""
        try:
            self._ask("undrain", name)
            pools = set(mark.get("pools", []))
            self._wait(f"DNS to publish {name}", lambda status: pools <= self._pools(status), name, say)
        except FleetError as exc:
            return False, f"{exc}. The host runs the release that passed its checks; run the action again to put it back in DNS"
        finally:
            self._busy.discard(name)
        with self._lock:
            self._mark(name, None)
        return True, "published in DNS again"

    def lost(self, name: str, say: Say) -> None:
        """The host could not be restored. It stays out of DNS, and no other PoP waits for it."""
        if name in self._busy:
            self._busy.discard(name)
            say(f"{name}: stays out of DNS until an upgrade or a rollback of it succeeds")

    def _out(self, name: str, say: Say) -> tuple[bool, str]:
        status = self.control("status", name)
        if status.get("error") == "edge_not_found":
            return True, "not enrolled, so DNS does not publish it"
        self._accept("status", name, status)
        if not (status["drained"] and name in self.drained()):
            if status["drained"]:
                return True, "already drained by an operator, and stays drained"
            pools = self._pools(status)
            if any(e["anycast"] and not e["withdrawn"] for e in status["endpoints"]):
                say(f"{name} takes part in an anycast pool: Fleet does not move BGP routes, so withdraw its route at your network for the restart")
            if not pools:
                return True, "DNS does not publish it"
            if not self._take_turn(name, sorted(pools), say):
                return True, "the only PoP that DNS publishes for its pool, so visitors can see refused connections for about half a minute"
        self._busy.add(name)
        status = self._wait(f"DNS to stop publishing {name}", lambda s: not self._pools(s), name, say)
        mark = self.drained()[name]
        if "unpublished_at" not in mark:
            mark["unpublished_at"] = self.now()
            with self._lock:
                self._mark(name, mark)
        ttl = int(status["routing"]["ttl_seconds"]) + DRAIN_GRACE_SECONDS
        left = min(ttl, mark["unpublished_at"] + ttl - self.now())
        if left > 0:
            say(f"{name}: waiting {round(left)}s for resolvers to let the cached answer expire; it keeps serving meanwhile")
            self.sleep(left)
        return True, "out of DNS"

    def _take_turn(self, name: str, pools: list[str], say: Say) -> bool:
        """Drain the PoP. False when it is the only one DNS publishes and no PoP that Fleet has out of DNS will come back."""
        deadline, told = self.now() + TURN_SECONDS, False
        while True:
            with self._lock:
                self._mark(name, {"pools": pools})  # before the call, so an interrupted run still puts it back
                answer = self.control("drain", name)
                if answer.get("ok"):
                    return True
                self._mark(name, None)
                others = sorted(n for n, mark in self.drained().items() if set(mark.get("pools", [])) & set(pools))
            if answer.get("error") != "last_published_endpoint":
                self._accept("drain", name, answer)
            if not others:
                return False
            if not self._busy & set(others):
                raise FleetError(f"{name} is the last PoP that DNS publishes for its pool, because {', '.join(others)} did not come back after its own upgrade. Repair that first")
            if self.now() >= deadline:
                raise FleetError(f"Timed out after {TURN_SECONDS}s waiting for {', '.join(others)} to return to DNS before {name} leaves it")
            if not told:
                say(f"{name}: waiting for {', '.join(others)} to return to DNS first")
                told = True
            self.sleep(POLL_SECONDS)

    # -- the control plane ------------------------------------------------------------------------------------
    @staticmethod
    def _accept(action: str, name: str, answer: dict[str, Any]) -> dict[str, Any]:
        if not answer.get("ok"):
            raise FleetError(f"The control plane refused {action} {name}: {answer.get('message') or answer.get('error')}")
        return answer

    def _ask(self, action: str, name: str) -> dict[str, Any]:
        return self._accept(action, name, self.control(action, name))

    @staticmethod
    def _pools(status: dict[str, Any]) -> set[str]:
        """The unicast pools for which DNS publishes the PoP."""
        return {str(e["pool"]) for e in status["endpoints"] if not e["anycast"] and e["published"]}

    def _wait(self, label: str, condition: Callable[[dict[str, Any]], bool], name: str, say: Say) -> dict[str, Any]:
        deadline, problem = self.now() + PUBLISH_SECONDS, ""
        while True:
            try:
                status = self._ask("status", name)
                if status["routing"]["published"] and condition(status):
                    return status
            except FleetError as exc:  # a control node that does not answer for a moment is asked again until the deadline
                if str(exc) != problem:
                    problem = str(exc)
                    say(f"{name}: still waiting: {problem}")
            if self.now() >= deadline:
                raise FleetError(f"Timed out after {PUBLISH_SECONDS}s waiting for {label}")
            self.sleep(POLL_SECONDS)
