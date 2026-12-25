"""`apply-config` in waves: the same waves, bounds, limits, resume, and rollback as a release. No host is needed."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import actions, cli, rollout as ro
from cdnfoundry_fleet.common import ValidationError
from cdnfoundry_fleet.engine import FleetEngine
from cdnfoundry_fleet.ssh import Target, save_target
from cdnfoundry_fleet.state import FleetState
from test_rollout_engine import Hosts

NODES = [("control-1", "control", "203.0.113.10")] + [(f"pop-{n}", "edge", f"203.0.113.{20 + n}") for n in range(1, 9)]


class Fleet(FleetEngine):
    """The real engine over fake hosts: every host's bundle is one file, and `version` stands for the desired configuration."""

    def __init__(self, tmp_path: Path, *, mode: str = "waves") -> None:
        store = FleetState(tmp_path / "state")
        state = store.init({"operator_domain": "ops.example.test", "platform_domain": "cdn.example.test", "release": "v2.0.0"})
        for name, role, address in NODES:
            state = store.add_node(state, {"name": name, "role": role, "public_ipv4": address})
            save_target(tmp_path / "state", Target(name, address))
        self.hosts = Hosts()
        super().__init__(tmp_path / "state", tmp_path, tmp_path / "out", transport=self.hosts, say=lambda _m: None)
        self.configure_rollout({"mode": mode, "soak_seconds": 0})
        self.version, self.over_limit = 1, set()
        self.checked: list[list[str]] = []

    def config_plan(self):
        deployed = self.deployed_digests()
        changed = set()
        for name, _role, _ip in NODES:
            (self.output_dir / name).mkdir(parents=True, exist_ok=True)
            (self.output_dir / name / "start.sh").write_text(f"version {self.version}\n")
            if deployed.get(name, "first") != self._digest(name):
                changed.add(name)
        return actions.plan_config_change(self.state()["nodes"], changed, "v2.0.0"), {}

    def _digest(self, name: str) -> str:
        from cdnfoundry_fleet.control_cli import bundle_digest

        return bundle_digest(self.output_dir / name)

    def _engine(self, state: dict[str, Any], plan_nodes=None, **_: Any) -> actions.Engine:
        return actions.Engine(self.hosts, self.targets(state), state["nodes"], self.output_dir, actions.Journal(self.work / "journal" / "current.json"),
                              gate=lambda n: self._gate_and_record(n, lambda: (True, "")), provision=lambda _n: (True, ""), returned=self._forget_deployed)

    def _wave_health(self, state, log):
        def check(hosts: list[str]) -> tuple[bool, str]:
            self.checked.append(list(hosts))
            bad = self.over_limit & set(hosts)
            return (not bad), "error rate is over the limit" if bad else ""

        return check


def changed_hosts(fleet: Fleet) -> set[str]:
    return set(fleet.hosts.touched)


def test_a_changed_config_reaches_every_host_wave_by_wave_and_leaves_no_rollout(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    outcome = fleet.apply_config(waves=None)
    assert outcome.ok and fleet.held_rollout() is None
    assert len(fleet.hosts.touched) == len(NODES)
    assert len(fleet.checked[0]) == 1 and fleet.checked[-1] == ["control-1"]  # a canary first, the hosts that hold state last


def test_the_rollout_mode_and_internal_callers(tmp_path: Path) -> None:
    serial = Fleet(tmp_path / "serial", mode="serial")
    assert serial.apply_config(waves=None).ok and serial.checked == []
    lifecycle = Fleet(tmp_path / "lifecycle")
    assert lifecycle.apply_config().ok and lifecycle.checked == []  # a change that activates its own hosts stays one at a time


def test_a_failing_host_halts_with_the_later_hosts_untouched_and_resume_finishes(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    waves = ro.plan_waves(fleet.state()["nodes"], [s.node for s in fleet.config_plan()[0].steps if s.kind == "gate"], fleet.rollout_settings())
    broken = waves[1].hosts[0]
    fleet.hosts.broken = {broken}
    outcome = fleet.apply_config(waves=None)
    assert outcome.halted and not outcome.ok
    record = fleet.held_rollout()
    assert record["kind"] == "config" and record["waves"][1]["state"] == "halted"
    later = {h for wave in waves[2:] for h in wave.hosts}
    assert later and not later & changed_hosts(fleet)
    with pytest.raises(ValidationError, match="rollout in waves is held"):
        fleet.apply_config(waves=None)

    fleet.hosts.broken = set()
    fleet.hosts.touched.clear()
    fleet.checked.clear()
    assert fleet.resume_rollout().ok
    assert waves[0].hosts[0] not in fleet.hosts.touched  # the canary passed and is not run again
    assert fleet.checked[0] == waves[1].hosts  # the halted wave is read in full
    assert fleet.held_rollout() is None


def test_a_passed_limit_returns_the_wave_and_the_next_run_deploys_those_hosts_again(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    assert fleet.apply_config(waves=None).ok
    fleet.version = 2
    canary = fleet.checked[0][0]
    fleet.over_limit = {canary}
    fleet.hosts.touched.clear()
    outcome = fleet.apply_config(waves=None)
    assert outcome.halted and fleet.hosts.restored == [canary] and changed_hosts(fleet) == {canary}
    assert fleet.held_rollout()["changed"] == [] and fleet.deployed_digests()[canary] == ""

    fleet.over_limit = set()
    fleet.hosts.touched.clear()
    assert fleet.resume_rollout().ok
    assert changed_hosts(fleet) == {name for name, _r, _i in NODES}


def test_rollback_returns_the_changed_hosts_and_forgets_what_they_ran(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    assert fleet.apply_config(waves=None).ok
    fleet.version = 2
    waves = ro.plan_waves(fleet.state()["nodes"], [s.node for s in fleet.config_plan()[0].steps if s.kind == "gate"], fleet.rollout_settings())
    fleet.hosts.broken = {waves[2].hosts[0]}
    assert fleet.apply_config(waves=None).halted
    changed = sorted(fleet.held_rollout()["changed"])
    assert changed
    assert sorted(fleet.abandon_rollout()) == changed
    assert fleet.held_rollout() is None
    assert all(fleet.deployed_digests()[name] == "" for name in changed)
    assert set(changed) <= {s.node for s in fleet.config_plan()[0].steps}


def test_a_config_rollout_refuses_a_release_until_it_ends(tmp_path: Path) -> None:
    fleet = Fleet(tmp_path)
    fleet.hosts.broken = {name for name, role, _ip in NODES if role == "edge"}
    assert fleet.apply_config(waves=None).halted
    assert fleet.held_rollout()["manifest"] == "config"


def test_the_command_takes_waves_from_the_mode_or_the_flag() -> None:
    parse = cli.parser().parse_args
    assert parse(["apply-config"]).waves is None
    assert parse(["apply-config", "--waves"]).waves is True
    assert parse(["apply-config", "--no-waves"]).waves is False
