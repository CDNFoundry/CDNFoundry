"""The engine side of a rollout in waves: halts, resume, rollback, and the bounds on fake hosts."""
from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import actions as a, rollout as ro  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402
from cdnfoundry_fleet.ssh import SshError, Target  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402

D1, D2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64
SETTINGS = ro.normalize_settings({"mode": "waves", "soak_seconds": 0})


def manifest(version: str, digest: str) -> dict[str, Any]:
    return {
        "release": version, "profile": "full", "ci_passed": True, "irreversible_migration": False, "mixed_versions_ok": True,
        "images": {"openresty": digest, "pdns": D1, "app": digest}, "configs": {}, "env_images": {},
        "roles": {"edge": {"images": ["openresty"]}, "dns": {"images": ["pdns"]}, "control": {"images": ["app"]}, "hub": {"images": ["openresty"]}},
    }


def fleet_nodes(pops: dict[str, int], *, role: str = "edge", regions: int = 2) -> dict[str, dict[str, Any]]:
    """`pops` maps a PoP name to its number of hosts."""
    nodes: dict[str, dict[str, Any]] = {}
    for index, (pop, count) in enumerate(sorted(pops.items())):
        for number in range(count):
            name = f"{pop}-{number + 1}"
            nodes[name] = {"name": name, "role": role, "region": f"region-{index % regions}", "pop": pop, "enabled": True}
    return nodes


def with_control(nodes: dict[str, dict[str, Any]], count: int = 2) -> dict[str, dict[str, Any]]:
    out = dict(nodes)
    for number in range(count):
        out[f"control-{number + 1}"] = {"name": f"control-{number + 1}", "role": "control", "region": "region-0", "pop": f"control-{number + 1}", "enabled": True}
    return out


# -- the engine -------------------------------------------------------------------------------------------------------
@dataclass
class R:
    code: int = 0
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0


class Hosts:
    """Fake hosts. `broken` hosts fail their start; `new` holds the hosts that run the new release."""

    def __init__(self, delay: float = 0.0) -> None:
        self.lock = threading.Lock()
        self.broken: set[str] = set()
        self.offline: set[str] = set()
        self.touched: list[str] = []   # hosts that were uploaded to, in order
        self.restored: list[str] = []
        self.delay = delay
        self.active = 0
        self.peak = 0

    def run(self, target: Target, command: str, *, stdin=None, check=False, timeout=None) -> R:
        if target.name in self.offline:
            raise SshError("no route to host")
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            if "docker image inspect" in command:
                image = command.rsplit(" ", 1)[-1]
                return R(0, f"{image.split('@')[0]}@{image.split('@')[1]}\n")
            if ".previous" in command and "sync" not in command and "test -d" in command:
                with self.lock:
                    self.restored.append(target.name)
                return R()
            if "{ ./start.sh; }" in command and ".next" in command and target.name in self.broken:
                return R(1, "", "the start failed")
            return R()
        finally:
            with self.lock:
                self.active -= 1

    def upload_tree(self, target: Target, local: Path, remote: str, **_: Any) -> None:
        with self.lock:
            self.touched.append(target.name)


def build(tmp_path: Path, nodes: dict[str, dict[str, Any]], hosts: Hosts, *, gate=lambda n: (True, "")) -> tuple[a.Engine, ro.Record]:
    targets = {n: Target(n, "127.0.0.1") for n in nodes}
    for n in nodes:
        (tmp_path / "bundles" / n).mkdir(parents=True, exist_ok=True)
        (tmp_path / "bundles" / n / "start.sh").write_text("x")
    engine = a.Engine(hosts, targets, nodes, tmp_path / "bundles", a.Journal(tmp_path / "journal.json"), gate=gate, provision=lambda _n: (True, ""))
    return engine, ro.Record(tmp_path / "rollout.json")


def start(tmp_path: Path, nodes: dict[str, dict[str, Any]], hosts: Hosts, *, settings: dict[str, Any] | None = None, health=lambda _h: (True, ""), canary=None,
          gate=lambda n: (True, "")):
    settings = settings or ro.normalize_settings({"mode": "waves", "soak_seconds": 0, "parallel_total": 6})
    new = manifest("2.0.1", D2)
    plan = a.plan_upgrade(nodes, manifest("2.0.0", D1), new, ha_standby=None)
    waves = ro.plan_waves(nodes, list(dict.fromkeys(s.node for s in plan.steps)), settings, canary=canary)
    engine, record = build(tmp_path, nodes, hosts, gate=gate)
    record.start("digest", waves)
    log: list[str] = []
    outcome = engine.apply_waves(plan, new, waves, settings, record, health=health, sleep=lambda _s: None, log=log.append)
    return outcome, engine, record, plan, waves, log


def test_a_good_release_reaches_every_host_wave_by_wave(tmp_path: Path) -> None:
    nodes = with_control(fleet_nodes({f"p{i}": 3 for i in range(8)}))
    hosts = Hosts()
    outcome, _e, record, _p, waves, _l = start(tmp_path, nodes, hosts)
    assert outcome.ok and not outcome.halted
    assert sorted(hosts.touched) == sorted(nodes) and len(hosts.touched) == len(nodes)
    assert [w["state"] for w in record.load()["waves"]] == ["passed"] * len(waves)
    order = {h: i for i, h in enumerate(hosts.touched)}
    assert order["p0-1"] == 0  # the canary is first
    assert max(order["control-1"], order["control-2"]) == len(nodes) - 1  # the state hosts are last
    assert hosts.peak <= 6


def test_a_bad_release_halts_at_the_canary_and_no_other_host_changes(tmp_path: Path) -> None:
    nodes = with_control(fleet_nodes({f"p{i}": 3 for i in range(8)}))
    hosts = Hosts()
    hosts.broken = {"p0-1"}
    outcome, _e, record, _p, _w, _l = start(tmp_path, nodes, hosts)
    assert not outcome.ok and outcome.halted and outcome.held
    assert outcome.failed == "p0-1:activate" and outcome.rolled_back == ["p0-1"]
    assert hosts.touched == ["p0-1"]  # nothing else was even uploaded to
    data = record.load()
    assert data["waves"][0]["state"] == "halted" and all(w["state"] == "pending" for w in data["waves"][1:])
    assert data["halted"]["wave"] == "canary" and "p0-1" in data["halted"]["detail"] and data["changed"] == []


def test_a_failure_in_the_first_pop_halts_with_the_rest_of_the_fleet_untouched(tmp_path: Path) -> None:
    nodes = fleet_nodes({f"p{i}": 3 for i in range(8)})
    hosts = Hosts()
    hosts.broken = {"p0-2"}
    outcome, _e, record, _p, _w, _l = start(tmp_path, nodes, hosts)
    assert outcome.halted and outcome.rolled_back == ["p0-2"]
    assert set(hosts.touched) <= {"p0-1", "p0-2", "p0-3"}  # the canary and its PoP; no other PoP
    data = record.load()
    assert data["waves"][0]["state"] == "passed" and data["waves"][1]["state"] == "halted" and "p0-1" in data["changed"]


def test_a_breached_limit_returns_the_hosts_of_that_wave_and_keeps_earlier_waves(tmp_path: Path) -> None:
    nodes = fleet_nodes({f"p{i}": 3 for i in range(8)})
    hosts = Hosts()
    readings: list[list[str]] = []

    def health(wave_hosts: list[str]) -> tuple[bool, str]:
        readings.append(list(wave_hosts))
        return (False, "error rate 9.00 percent is over the limit of 2.0 percent") if len(readings) == 2 else (True, "")

    outcome, _e, record, _p, waves, _l = start(tmp_path, nodes, hosts, health=health)
    assert outcome.halted and "error rate" in outcome.detail
    assert sorted(outcome.rolled_back) == sorted(waves[1].hosts)  # the wave that breached went back
    data = record.load()
    assert data["waves"][0]["state"] == "passed" and data["waves"][1]["state"] == "halted"
    assert data["changed"] == [waves[0].hosts[0]]  # the canary stays on the new release
    assert set(hosts.touched) == set(waves[0].hosts + waves[1].hosts)


def test_a_failed_canary_reading_returns_the_canary(tmp_path: Path) -> None:
    nodes = fleet_nodes({f"p{i}": 2 for i in range(4)})
    hosts = Hosts()
    outcome, _e, record, _p, _w, _l = start(tmp_path, nodes, hosts, health=lambda h: (False, "store lag 900 s is over the limit of 120 s"))
    assert outcome.halted and outcome.rolled_back == ["p0-1"] and hosts.touched == ["p0-1"]
    assert record.load()["changed"] == []


def test_resume_continues_with_the_hosts_that_are_left(tmp_path: Path) -> None:
    nodes = fleet_nodes({f"p{i}": 3 for i in range(8)})
    hosts = Hosts()
    hosts.broken = {"p0-2"}
    settings = ro.normalize_settings({"mode": "waves", "soak_seconds": 0, "parallel_total": 6})
    first, engine, record, plan, waves, _l = start(tmp_path, nodes, hosts, settings=settings)
    assert first.halted
    touched_before = list(hosts.touched)
    hosts.broken.clear()
    engine, record = build(tmp_path, nodes, hosts)
    record.start("digest", waves)  # the same release and the same waves: the record keeps what passed
    assert record.load()["waves"][0]["state"] == "passed"
    second = engine.apply_waves(plan, manifest("2.0.1", D2), waves, settings, record, health=lambda _h: (True, ""), sleep=lambda _s: None)
    assert second.ok
    assert hosts.touched.count("p0-1") == 1  # the canary was not changed twice
    assert sorted(set(hosts.touched)) == sorted(nodes)
    assert record.load()["halted"] is None and all(w["state"] == "passed" for w in record.load()["waves"])


def test_rollback_returns_every_changed_host_within_the_bounds(tmp_path: Path) -> None:
    nodes = fleet_nodes({f"p{i}": 3 for i in range(8)})
    hosts = Hosts()
    calls = {"n": 0}

    def health(_h: list[str]) -> tuple[bool, str]:
        calls["n"] += 1
        return (calls["n"] < 3, "latency over the limit")

    outcome, engine, record, _p, _w, _l = start(tmp_path, nodes, hosts, health=health)
    changed = record.load()["changed"]
    assert outcome.halted and len(changed) >= 2
    back = engine.return_hosts(changed, ro.normalize_settings({}), record)
    assert back == [] and record.load()["changed"] == []


def test_a_dropped_connection_holds_the_rollout_and_changes_no_host_back(tmp_path: Path) -> None:
    nodes = fleet_nodes({f"p{i}": 2 for i in range(4)})
    hosts = Hosts()
    hosts.offline = {"p0-1"}
    outcome, _e, record, _p, _w, _l = start(tmp_path, nodes, hosts)
    assert outcome.halted and outcome.rolled_back == [] and "resume" in outcome.detail
    assert hosts.touched == []


def test_a_release_that_needs_every_host_together_is_refused(tmp_path: Path) -> None:
    nodes = fleet_nodes({"a": 2})
    new = {**manifest("2.0.1", D2), "mixed_versions_ok": False}
    plan = a.plan_upgrade(nodes, manifest("2.0.0", D1), new)
    engine, record = build(tmp_path, nodes, Hosts())
    with pytest.raises(a.ActionError):
        engine.apply_waves(plan, new, ro.plan_waves(nodes, ["a-1", "a-2"], SETTINGS), SETTINGS, record, health=lambda _h: (True, ""))


def test_the_record_survives_a_new_process(tmp_path: Path) -> None:
    nodes = fleet_nodes({"a": 2})
    waves = ro.plan_waves(nodes, a.order_nodes(nodes), SETTINGS)
    first = ro.Record(tmp_path / "r.json")
    first.start("abc", waves)
    first.mark(0, "halted", "boom")
    second = ro.Record(tmp_path / "r.json")
    assert second.load()["halted"]["detail"] == "boom"
    second.start("different", waves)  # another release starts clean
    assert second.load()["halted"] is None and second.load()["waves"][0]["state"] == "pending"
    second.clear()
    assert second.load() is None
