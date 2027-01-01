"""A PoP leaves DNS before an upgrade restarts it, and comes back after its health gate."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdnfoundry_fleet import actions as a, rollout as ro  # noqa: E402
from cdnfoundry_fleet.common import FleetError, ValidationError  # noqa: E402
from cdnfoundry_fleet.progress import Tracker  # noqa: E402
from cdnfoundry_fleet.ssh import SshError, Target  # noqa: E402
from cdnfoundry_fleet.upgrade_drain import UpgradeDrain  # noqa: E402
from test_actions import D1, D2, NODES, FakeTransport, engine, manifest  # noqa: E402
from test_rollout_engine import SETTINGS  # noqa: E402


class Dns:
    """The control plane's answers: a PoP is published unless it is drained, and the last one of the pool cannot be drained."""

    def __init__(self, *names: str) -> None:
        self.edges = {name: {"drained": False, "pools": ["shared"], "listed": True} for name in names}
        self.calls: list[tuple[str, str]] = []
        self.stuck: set[str] = set()  # PoPs that DNS keeps publishing
        self.gone: set[str] = set()   # PoPs that DNS does not publish again

    def published(self, name: str) -> bool:
        edge = self.edges[name]
        return name in self.stuck or (edge["listed"] and not edge["drained"] and name not in self.gone)

    def __call__(self, action: str, name: str) -> dict[str, Any]:
        if action != "status":
            self.calls.append((action, name))
        if name not in self.edges:
            return {"ok": False, "error": "edge_not_found", "message": "No edge"}
        edge = self.edges[name]
        if action == "drain":
            if not edge["drained"] and not [n for n in self.edges if n != name and self.published(n) and set(self.edges[n]["pools"]) & set(edge["pools"])]:
                return {"ok": False, "error": "last_published_endpoint", "message": "DNS publishes no other PoP"}
            edge["drained"] = True
        if action == "undrain":
            edge["drained"] = False
        return {"ok": True, "name": name, "drained": edge["drained"], "routing": {"published": True, "ttl_seconds": 300},
                "endpoints": [{"pool": p, "anycast": False, "withdrawn": not edge["listed"], "published": self.published(name)} for p in edge["pools"]]}


class Clock:
    def __init__(self) -> None:
        self.t, self.slept = 1000.0, []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds
        self.slept.append(seconds)
        time.sleep(0.001)  # lets the other hosts of a wave run


def drainer(tmp_path: Path, dns: Dns, clock: Clock | None = None) -> tuple[UpgradeDrain, Clock]:
    clock = clock or Clock()
    return UpgradeDrain(dns, tmp_path / "deploy" / "drained.json", sleep=clock.sleep, now=clock.now), clock


def upgrade(tmp_path: Path, dns: Dns, transport: Any = None, **options: Any) -> tuple[a.Outcome, UpgradeDrain, Any]:
    transport = transport or FakeTransport()
    drain, _clock = drainer(tmp_path, dns)
    new = manifest("2.0.1", D2)
    built = engine(tmp_path, transport, drain=drain, **{k: v for k, v in options.items() if k != "hold_after"})
    return built.apply(a.plan_upgrade(NODES, manifest("2.0.0", D1), new, drain=True), new, hold_after=options.get("hold_after")), drain, transport


def test_only_pops_get_the_steps_and_the_rest_of_the_plan_is_the_same() -> None:
    nodes = {**NODES, "both-1": {"role": "dns-edge"}}
    target = manifest("2.0.1", D2)
    plain, drained = (a.plan_upgrade(nodes, manifest("2.0.0", D1), target, drain=on) for on in (False, True))
    kinds = [s.kind for s in drained.steps if s.node == "pop-1"]
    assert kinds[-4:] == ["drain", "activate", "gate", "undrain"]
    assert {s.node for s in drained.steps if s.kind == "drain"} <= {"pop-1", "pop-2", "both-1"}
    assert [s.id for s in drained.steps if s.kind not in a.DRAIN_KINDS] == [s.id for s in plain.steps]
    assert drained.id == plain.id, "a run with the drain and one without it continue each other"


def test_each_pop_leaves_dns_before_its_restart_and_returns_after_its_gate(tmp_path: Path) -> None:
    dns = Dns("pop-1", "pop-2")
    gates: list[tuple[str, bool]] = []
    out, drain, _t = upgrade(tmp_path, dns, gate=lambda n: (gates.append((n, dns.published(n))) or True, ""))
    assert out.ok, out.detail
    assert dns.calls == [("drain", "pop-1"), ("undrain", "pop-1"), ("drain", "pop-2"), ("undrain", "pop-2")]
    assert gates == [("pop-1", False), ("pop-2", False)] and drain.drained() == {}


def test_the_restart_waits_for_the_cached_answers_to_expire(tmp_path: Path) -> None:
    drain, clock = drainer(tmp_path, Dns("pop-1", "pop-2"))
    assert drain.out("pop-1", lambda _m: None) == (True, "out of DNS")
    assert clock.slept == [330]
    # A run that starts again soon after waits only for what is left.
    clock.t -= 100
    again, _ = drainer(tmp_path, Dns("pop-1", "pop-2"), clock)
    again.control.edges["pop-1"]["drained"] = True
    assert again.out("pop-1", lambda _m: None)[0] and clock.slept == [330, 100]


def test_a_pop_an_operator_drained_stays_drained(tmp_path: Path) -> None:
    dns = Dns("pop-1", "pop-2")
    dns.edges["pop-1"]["drained"] = True
    drain, clock = drainer(tmp_path, dns)
    ok, detail = drain.out("pop-1", lambda _m: None)
    assert ok and "operator" in detail and drain.back("pop-1", lambda _m: None) == (True, "")
    assert dns.calls == [] and dns.edges["pop-1"]["drained"] and clock.slept == []


@pytest.mark.parametrize("case", ["unknown", "withdrawn", "only"])
def test_a_pop_that_cannot_leave_dns_is_upgraded_in_place(tmp_path: Path, case: str) -> None:
    dns = Dns("pop-1")
    if case == "unknown":
        dns.edges.clear()
    if case == "withdrawn":
        dns.edges["pop-1"]["listed"] = False
    drain, clock = drainer(tmp_path, dns)
    ok, detail = drain.out("pop-1", lambda _m: None)
    assert ok and {"unknown": "not enrolled", "withdrawn": "does not publish", "only": "only PoP"}[case] in detail
    assert drain.drained() == {} and clock.slept == []


def test_a_failed_gate_returns_the_host_and_then_its_dns(tmp_path: Path) -> None:
    dns = Dns("pop-1", "pop-2")
    out, drain, _t = upgrade(tmp_path, dns, gate=lambda n: (False, "no answer"))
    assert out.failed == "pop-1:gate" and out.rolled_back == ["pop-1"]
    assert dns.calls == [("drain", "pop-1"), ("undrain", "pop-1")] and drain.drained() == {}


def test_a_host_that_cannot_be_restored_stays_out_of_dns(tmp_path: Path) -> None:
    dns = Dns("pop-1", "pop-2")
    out, drain, _t = upgrade(tmp_path, dns, gate=lambda n: (False, "no answer"), verify=lambda n: (False, "still broken"))
    assert not out.ok and out.rolled_back == [] and not dns.published("pop-1") and set(drain.drained()) == {"pop-1"}
    # Its neighbour is now the last one DNS publishes, so Fleet does not restart it.
    ok, detail = drain.out("pop-2", lambda _m: None)
    assert not ok and "pop-1" in detail and dns.published("pop-2")


def test_a_failed_return_to_dns_keeps_the_upgrade_and_is_repeated(tmp_path: Path) -> None:
    dns = Dns("pop-1", "pop-2")
    out, drain, _t = upgrade(tmp_path, dns, gate=lambda n: (dns.gone.add(n) is None, ""))
    assert out.failed == "pop-1:undrain" and out.rolled_back == [] and "pop-1:gate" in out.done and set(drain.drained()) == {"pop-1"}
    dns.gone.clear()
    dns.calls.clear()
    out, drain, _t = upgrade(tmp_path, dns)
    assert out.ok and dns.calls == [("undrain", "pop-1"), ("drain", "pop-2"), ("undrain", "pop-2")] and drain.drained() == {}


def test_dns_that_keeps_publishing_stops_the_upgrade_before_the_restart(tmp_path: Path) -> None:
    dns = Dns("pop-1", "pop-2")
    dns.stuck.add("pop-1")
    out, drain, _t = upgrade(tmp_path, dns)
    assert out.failed == "pop-1:drain" and "--no-drain" in out.detail and out.rolled_back == []
    assert dns.calls == [("drain", "pop-1"), ("undrain", "pop-1")] and drain.drained() == {}


def test_a_stop_after_the_drain_puts_the_unchanged_host_back(tmp_path: Path) -> None:
    dns, track = Dns("pop-1", "pop-2"), Tracker()
    drain, clock = drainer(tmp_path, dns)
    drain.sleep = lambda s: (clock.sleep(s), track.request_cancel())[0]
    new = manifest("2.0.1", D2)
    out = engine(tmp_path, FakeTransport(), drain=drain, progress=track).apply(a.plan_upgrade(NODES, manifest("2.0.0", D1), new, drain=True), new)
    assert not out.ok and "operator" in out.detail and "pop-1:activate" not in out.done
    assert dns.published("pop-1") and drain.drained() == {}


def test_a_stop_during_the_restart_finishes_the_host_first(tmp_path: Path) -> None:
    dns, track = Dns("pop-1", "pop-2"), Tracker()
    out, drain, _t = upgrade(tmp_path, dns, progress=track, gate=lambda n: (track.request_cancel() is None, ""))
    assert not out.ok and "pop-1:undrain" in out.done and dns.published("pop-1") and dns.published("pop-2")


def test_a_canary_is_back_in_dns_while_the_other_hosts_wait(tmp_path: Path) -> None:
    dns = Dns("pop-1", "pop-2")
    out, drain, _t = upgrade(tmp_path, dns, hold_after="pop-1")
    assert out.held and "pop-1:undrain" in out.done and dns.published("pop-1") and drain.drained() == {}


def test_a_lost_connection_during_the_restart_resumes_and_returns_the_host(tmp_path: Path) -> None:
    class Drops(FakeTransport):
        def run(self, target: Target, command: str, **options: Any) -> Any:
            if "rm -rf" in command and ".next" in command and "sync" not in command.split(";")[0] and target.name == "pop-1" and "start" in command:
                raise SshError("connection lost")
            return super().run(target, command, **options)

    dns = Dns("pop-1", "pop-2")
    out, drain, _t = upgrade(tmp_path, dns, Drops())
    assert out.failed == "pop-1:activate" and set(drain.drained()) == {"pop-1"} and not dns.published("pop-1")
    out, drain, _t = upgrade(tmp_path, dns)
    assert out.ok and dns.published("pop-1") and drain.drained() == {}


def test_hosts_of_a_wave_never_empty_a_pool(tmp_path: Path) -> None:
    """Three PoPs start together: the last one waits until another is published again."""
    names = ["pop-1", "pop-2", "pop-3"]
    nodes = {n: {"name": n, "role": "edge", "region": "r", "pop": n, "enabled": True} for n in names}
    dns, lowest, lock = Dns(*names), [3], threading.Lock()

    def gate(name: str) -> tuple[bool, str]:
        with lock:
            lowest[0] = min(lowest[0], sum(dns.published(n) for n in names))
        return not dns.published(name), "restarted while DNS published it"

    for n in names:
        bundle = tmp_path / "bundles" / n
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / "start.sh").write_text("#!/bin/sh\n")
    drain, _clock = drainer(tmp_path, dns)
    built = a.Engine(FakeTransport(), {n: Target(name=n, host="192.0.2.1") for n in names}, nodes, tmp_path / "bundles", a.Journal(tmp_path / "j.json"), gate=gate,
                     provision=lambda _n: (True, ""), drain=drain)
    new = manifest("2.0.1", D2)
    plan = a.plan_upgrade(nodes, manifest("2.0.0", D1), new, drain=True)
    record = ro.Record(tmp_path / "rollout.json")
    waves = [ro.Wave("rest", names, 3)]
    record.start("digest", waves)
    out = built.apply_waves(plan, new, waves, SETTINGS, record, health=lambda h: (True, ""))
    assert out.ok, out.detail
    assert lowest[0] >= 1 and all(dns.published(n) for n in names) and drain.drained() == {}


def test_a_control_plane_that_refuses_is_reported(tmp_path: Path) -> None:
    def refuse(action: str, name: str) -> dict[str, Any]:
        raise FleetError("The control plane did not answer")

    drain = UpgradeDrain(refuse, tmp_path / "drained.json")
    ok, detail = drain.out("pop-1", lambda _m: None)
    assert not ok and "did not answer" in detail and "not changed" in detail


def test_the_setting_is_on_by_default_and_takes_only_true_or_false() -> None:
    assert ro.normalize_settings({})["drain"] is True and ro.normalize_settings({"drain": False})["drain"] is False
    with pytest.raises(ValidationError):
        ro.normalize_settings({"drain": "no"})
