"""The optional XDP packet filter: rendering, refusals, the gate after attaching, detach and rollback."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from test_fleet import add, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import impact, packet_filter as pf
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.release import build
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]
REAL = yaml.safe_load((ROOT / "compose.prod.yml").read_text(encoding="utf-8"))


def with_filter_service(repo: Path) -> None:
    path = repo / "compose.prod.yml"
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    compose["services"][pf.SERVICE] = REAL["services"][pf.SERVICE]
    compose.setdefault("volumes", {}).update({volume: {} for volume in pf.VOLUMES})
    path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def fleet(store: FleetState) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("dns-1", "dns", "192.0.2.31"))
    add(store, {**node("pop-1", "dns-edge", "192.0.2.41"), "public_ipv6": "2001:db8::41"})
    with store.locked():
        state = store.load()
        state["global"]["management_networks"] = ["203.0.113.0/24", "2001:db8:ffff::/48"]
        store._write(state)


def put(store: FleetState, **hosts: dict[str, Any]) -> None:  # noqa: F811
    with store.locked():
        state = store.load()
        state["features"]["packet_filter"] = {"hosts": {name.replace("_", "-"): value for name, value in hosts.items()}}
        store._write(state)


def bundle(store: FleetState, repo: Path, tmp_path: Path, name: str) -> dict[str, Any]:  # noqa: F811
    with store.locked():
        Renderer(repo, store, tmp_path / "bundles").render(store.load())
    return yaml.safe_load((tmp_path / "bundles" / name / "compose.yml").read_text(encoding="utf-8"))


# -- rendering --------------------------------------------------------------------------------------------


def test_the_filter_is_off_by_default_and_renders_only_on_the_named_host(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_filter_service(source_repo)
    fleet(store)
    for name in ("control-1", "dns-1", "pop-1"):
        assert pf.SERVICE not in bundle(store, source_repo, tmp_path, name)["services"]
    plain = (tmp_path / "bundles/dns-1/compose.yml").read_text(encoding="utf-8")

    put(store, pop_1={"udp_per_second": 500})
    edge = bundle(store, source_repo, tmp_path, "pop-1")
    service = edge["services"][pf.SERVICE]
    assert service["network_mode"] == "host" and service["cap_add"] == ["BPF", "NET_ADMIN", "PERFMON"] and service["cap_drop"] == ["ALL"]
    environment = service["environment"]
    assert environment["PACKET_FILTER_UDP_PER_SECOND"] == "500" and environment["PACKET_FILTER_SYN_PER_SECOND"] == "1000"
    assert environment["PACKET_FILTER_CONFIRM_SECONDS"] == "180" and environment["PACKET_FILTER_INTERFACES"] == ""
    allow = environment["PACKET_FILTER_ALLOW"].split(",")
    assert {"192.0.2.10", "192.0.2.31", "192.0.2.41", "2001:db8::41", "203.0.113.0/24", "2001:db8:ffff::/48"} <= set(allow)
    assert set(pf.VOLUMES) <= set(edge["volumes"])
    assert "--profile packet-filter" in (tmp_path / "bundles/pop-1/start.sh").read_text(encoding="utf-8")
    assert (tmp_path / "bundles/dns-1/compose.yml").read_text(encoding="utf-8") == plain
    assert "packet-filter" not in (tmp_path / "bundles/dns-1/start.sh").read_text(encoding="utf-8")


def test_the_counters_go_through_the_node_exporter_of_the_host() -> None:
    state = {"features": {"packet_filter": {"hosts": {"pop-1": {}}}}, "nodes": {}, "global": {}}
    compose = {"services": {"node-exporter": {"command": ["--path.rootfs=/host/root"], "volumes": ["/proc:/host/proc:ro"]}}}
    pf.apply_compose(state, {"name": "pop-1", "role": "edge"}, REAL, compose)
    exporter = compose["services"]["node-exporter"]
    assert exporter["command"][-1] == "--collector.textfile.directory=/textfile"
    assert exporter["volumes"][-1] == "packet-filter-metrics:/textfile:ro"


def test_the_release_manifest_pins_the_filter_image_for_edge_and_dns_hosts() -> None:
    images = {f"CDNF_{name}_IMAGE": f"ghcr.io/example/{name.lower()}@sha256:{'a' * 64}"
              for name in ("CORE", "WEB", "EDGE_CONTROL", "EDGE_RUNTIME", "EDGE_AGENT", "EDGE_GATEWAY", "MMDB_UPDATER", "LIGHTNING_STREAM", "CONTROL_DB")}
    manifest = build(ROOT, release="v9.0.0", env_images=images)
    assert REAL["services"][pf.SERVICE]["image"].startswith("${CDNF_EDGE_GATEWAY_IMAGE:?")
    for role in ("edge", "dns", "dns-edge"):
        assert "ghcr.io/example/edge_gateway" in manifest["roles"][role]["images"]


@pytest.mark.parametrize("settings", [
    {"syn_per_second": 9}, {"udp_per_second": 10_000_001}, {"udp_per_second": "5000"}, {"mode": "on"},
    {"interfaces": ["lo"]}, {"interfaces": ["docker0"]}, {"interfaces": ["br-1a2b"]}, {"interfaces": ["eth0; reboot"]},
    {"interfaces": [f"eth{n}" for n in range(9)]},
])
def test_settings_outside_their_bounds_are_refused(store: FleetState, settings: dict[str, Any]) -> None:  # noqa: F811
    fleet(store)
    with pytest.raises(ValidationError):
        put(store, pop_1=settings)


def test_disabling_never_plans_to_recreate_the_removed_service() -> None:
    before = {"files": {"compose.yml": "a"}, "env": {}, "services": {"packet-filter": "1", "node-exporter": "1"}}
    after = {"files": {"compose.yml": "b"}, "env": {}, "services": {"node-exporter": "2"}}
    rows = impact.plan_node("pop-1", before, after)
    assert [(row.service, row.action) for row in rows] == [("node-exporter", "recreate")]


# -- enable, disable ----------------------------------------------------------------------------------------


@dataclass
class Engine:
    store: FleetState
    reports: list[dict[str, Any]] = field(default_factory=lambda: [{"attached": True, "interfaces": [{"name": "eth0", "mode": "driver"}]}])
    kernel: str = "6.8.0-1-generic"
    apply_ok: bool = True
    pending: list[Any] = field(default_factory=list)
    unreachable: bool = False
    commands: list[str] = field(default_factory=list)
    applied: list[list[str]] = field(default_factory=list)
    deployed: list[int | None] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)

    def say(self, message: str) -> None:
        self.messages.append(message)

    def state(self) -> dict[str, Any]:
        return self.store.load()

    def installed(self) -> set[str]:
        return {"control-1", "dns-1", "pop-1"}

    def release_manifest(self) -> dict[str, Any]:
        return {"release": "v9.0.0"}

    def held_rollout(self) -> None:
        return None

    def config_plan(self) -> tuple[Any, dict[str, Any]]:
        return SimpleNamespace(steps=self.pending), {}

    def apply_config(self) -> Any:
        self.applied.append(sorted(pf.hosts(self.state())))
        self.deployed.append(pf.hosts(self.state()).get("pop-1", {}).get("syn_per_second"))
        self.commands.append("apply")
        ok, self.apply_ok = self.apply_ok, True  # only the first deployment fails
        return SimpleNamespace(ok=ok, failed="pop-1", detail="the health gate failed")

    def run_on(self, name: str, command: str) -> str:
        if self.unreachable and command != "uname -r":
            raise FleetError(f"{name}: connection lost")
        self.commands.append(command)
        if command == "uname -r":
            return self.kernel
        if command.endswith("status"):
            return json.dumps(self.reports[0] if len(self.reports) == 1 else self.reports.pop(0))
        return ""


def engine(store: FleetState, **options: Any) -> Engine:  # noqa: F811
    fleet(store)
    return Engine(store, **options)


def enable(target: Engine, *, answers: list[bool] | None = None, name: str = "pop-1", **changes: Any) -> dict[str, Any]:
    replies = iter(answers or [True, True])
    with target.store.locked():
        return pf.enable(target, name, changes, prober=lambda *_: {"TCP 192.0.2.41 port 443": next(replies)}, sleep=lambda _: None)


def test_enable_confirms_only_after_the_host_answers_and_the_filter_reports(store: FleetState) -> None:  # noqa: F811
    target = engine(store, reports=[{}, {"attached": True, "interfaces": [{"name": "eth0", "mode": "generic"}]}])
    result = enable(target, syn_per_second=200)
    assert result["attached"] and result["syn_per_second"] == 200 and result["checks"] == ["TCP 192.0.2.41 port 443"]
    assert target.commands[-1].endswith("packet-filter confirm") and target.applied == [["pop-1"]]
    assert pf.hosts(store.load())["pop-1"]["syn_per_second"] == 200
    assert any("generic mode" in message for message in target.messages)


@pytest.mark.parametrize(("options", "answers", "reason"), [
    ({"reports": [{"attached": False, "reason": "the kernel refused the program"}]}, None, "the kernel refused the program"),
    ({}, [True, False], "stopped answering"),
    ({"apply_ok": False}, None, "the health gate failed"),
    ({"reports": [{}]}, None, "did not report"),
])
def test_a_failed_enable_detaches_and_restores_the_previous_bundle(store: FleetState, options: dict[str, Any], answers: list[bool] | None, reason: str) -> None:  # noqa: F811
    target = engine(store, **options)
    with pytest.raises(FleetError, match=reason):
        enable(target, answers=answers)
    assert pf.DETACH in target.commands and not any(c.endswith(" confirm") for c in target.commands)
    assert pf.hosts(store.load()) == {} and target.applied[-1] == []


def steps(commands: list[str]) -> list[str]:
    names = {pf.UNCONFIRM: "unconfirm", pf.RESTART: "restart", f"{pf.EXEC} confirm": "confirm", "apply": "apply"}
    return [names[command] for command in commands if command in names]


@pytest.mark.parametrize(("options", "answers", "reason"), [
    ({}, [True, False, True], "stopped answering"),
    ({"apply_ok": False}, [True, True], "the health gate failed"),
    ({"reports": [{"attached": False, "reason": "interface eth9: no such device"}, {"attached": True, "interfaces": []}]}, [True, True], "eth9"),
])
def test_a_failed_change_puts_the_previous_settings_back(store: FleetState, options: dict[str, Any], answers: list[bool], reason: str) -> None:  # noqa: F811
    target = engine(store, **options)
    put(store, pop_1={"syn_per_second": 500})
    with pytest.raises(FleetError, match=f"{reason}.*previous settings are attached again"):
        enable(target, answers=answers, syn_per_second=10)
    assert target.deployed == [10, 500] and pf.hosts(store.load())["pop-1"]["syn_per_second"] == 500
    assert pf.DETACH not in target.commands
    ran = steps(target.commands)
    # Unconfirmed before every deployment, restarted after it, and only the restored settings are confirmed.
    assert ran[:2] == ["unconfirm", "apply"] and ran[-5:] == ["unconfirm", "apply", "unconfirm", "restart", "confirm"]
    assert ran.count("confirm") == 1


@pytest.mark.parametrize("lost", [True, False])
def test_a_failed_restore_says_how_to_remove_the_filter(store: FleetState, lost: bool) -> None:  # noqa: F811
    target = engine(store)
    put(store, pop_1={"syn_per_second": 500})
    if lost:
        def apply() -> Any:
            target.unreachable = True
            return SimpleNamespace(ok=True)

        target.apply_config = apply  # type: ignore[method-assign]
    with pytest.raises(FleetError, match="Restoring the previous settings also failed.*detaches by itself within 180 seconds.*packet-filter disable pop-1"):
        enable(target, answers=[True, False, False], syn_per_second=10)
    assert pf.hosts(store.load())["pop-1"]["syn_per_second"] == 500
    assert not any(command.endswith(" confirm") for command in target.commands)
    assert steps(target.commands)[0] == "unconfirm"


def test_enable_again_with_nothing_to_deploy_still_restarts_the_loader_and_confirms(store: FleetState) -> None:  # noqa: F811
    target = engine(store, reports=[{"attached": False, "reason": "stopped"}, {"attached": True, "interfaces": []}])
    put(store, pop_1={})
    assert enable(target)["attached"]
    assert steps(target.commands) == ["unconfirm", "apply", "unconfirm", "restart", "confirm"]


def test_a_host_lost_after_attaching_is_reported_with_the_self_detach(store: FleetState) -> None:  # noqa: F811
    target = engine(store)

    def apply() -> Any:
        target.unreachable = True
        return SimpleNamespace(ok=True)

    target.apply_config = apply  # type: ignore[method-assign]
    with pytest.raises(FleetError, match="detaches by itself within 180 seconds"):
        enable(target)


@pytest.mark.parametrize(("options", "name", "reason"), [
    ({}, "control-1", "not an enabled edge or DNS host"),
    ({}, "missing", "Unknown node"),
    ({"kernel": "5.4.0-1"}, "pop-1", "needs 5.9 or later"),
    ({"pending": ["upload"]}, "pop-1", "apply-config"),
])
def test_enable_refuses_before_touching_anything(store: FleetState, options: dict[str, Any], name: str, reason: str) -> None:  # noqa: F811
    target = engine(store, **options)
    with pytest.raises(ValidationError, match=reason):
        enable(target, name=name)
    assert target.applied == [] and pf.hosts(store.load()) == {}


def test_disable_detaches_first_and_works_when_the_fleet_does_not_list_the_host(store: FleetState) -> None:  # noqa: F811
    target = engine(store)
    put(store, pop_1={})
    with store.locked():
        assert pf.disable(target, "pop-1") == {"node": "pop-1", "attached": False}
        pf.disable(target, "dns-1")
    assert [command for command in target.commands if command != "apply"] == [pf.DETACH, pf.DETACH]
    assert target.applied == [[]] and pf.hosts(store.load()) == {}


@pytest.mark.parametrize(("docker", "ok"), [("case $1 in ps) echo c1 ;; volume) [ $2 = ls ] && echo v1 || : ;; esac", True), ("exit 1", False),
                                              ("[ $1 = rm ] && exit 1; echo c1", False)])
def test_the_detach_command_fails_whenever_docker_does(tmp_path: Path, docker: str, ok: bool) -> None:
    stub = tmp_path / "docker"
    stub.write_text(f"#!/bin/sh\necho \"$@\" >> {tmp_path}/calls\n{docker}\n", encoding="utf-8")
    stub.chmod(0o755)
    done = subprocess.run(["sh", "-c", pf.DETACH], env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}, capture_output=True, text=True, check=False)
    assert (done.returncode == 0) is ok
    if ok:
        assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines()[1::2] == ["rm -f c1", "volume rm v1"]


def test_disable_leaves_the_record_when_the_host_cannot_be_reached(store: FleetState) -> None:  # noqa: F811
    target = engine(store, unreachable=True)
    put(store, pop_1={})
    with store.locked(), pytest.raises(FleetError, match="connection lost"):
        pf.disable(target, "pop-1")
    assert "pop-1" in pf.hosts(store.load()) and target.applied == []


def test_status_reads_every_host_that_has_the_filter(store: FleetState) -> None:  # noqa: F811
    target = engine(store)
    put(store, pop_1={})
    assert pf.status(target) == [{"node": "pop-1", "enabled": True, "attached": True, "interfaces": [{"name": "eth0", "mode": "driver"}]}]
    assert pf.status(target, "dns-1") == [{"node": "dns-1", "enabled": False}]


def test_the_probe_reports_an_address_that_does_not_answer() -> None:
    results = pf.probe({"role": "edge", "public_ipv4": "127.0.0.1"}, "example.test", timeout=0.2)
    assert set(results) == {"TCP 127.0.0.1 port 80", "TCP 127.0.0.1 port 443"}


def test_a_removed_host_leaves_no_filter_settings_for_a_later_host_of_the_same_name(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    put(store, **{"dns-1": {}, "pop-1": {}})
    with store.locked():
        store.remove_node(store.load(), "dns-1")
    assert set(pf.hosts(store.load())) == {"pop-1"}
