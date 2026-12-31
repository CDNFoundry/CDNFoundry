"""A DNS-only host gets its zones by transfer only through the agent: when Fleet starts it, and how it gets an identity."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from test_bundle_compose import ROOT, images

from cdnfoundry_fleet.engine import FleetEngine
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

EDGE_ID = "00000000-0000-4000-8000-000000000021"


def fleet(tmp_path: Path) -> FleetState:
    store = FleetState(tmp_path / "state")
    state = store.init({"operator_domain": "ops.example.test", "platform_domain": "cdn.example.test", "release": "v2.0.0", "acme_email": "acme@example.test"})
    state = store.add_node(state, {"name": "control-1", "role": "control", "public_ipv4": "93.184.216.10", "extra_env": images()})
    store.add_node(state, {"name": "dns-1", "role": "dns", "public_ipv4": "93.184.216.11", "extra_env": images()})
    return store


def bundle(store: FleetState, tmp_path: Path) -> tuple[dict, str, str]:
    Renderer(ROOT, store, tmp_path / "bundles").render(store.load())
    out = tmp_path / "bundles" / "dns-1"
    return yaml.safe_load((out / "compose.yml").read_text())["services"], (out / "start.sh").read_text(), (out / ".env.prod").read_text()


def test_a_dns_host_runs_the_zone_agent_only_once_it_has_an_identity(tmp_path: Path) -> None:
    store = fleet(tmp_path)
    services, start, _ = bundle(store, tmp_path)
    assert "dns-agent" not in services and "dns-agent" not in start, "an agent with no identity would only restart"

    store.update_node(store.load(), "dns-1", {"extra_env": {**images(), "EDGE_ID": EDGE_ID}})
    store.write_secret("edge-bootstrap-token", "t" * 64, node="dns-1")
    services, start, env = bundle(store, tmp_path)
    agent = services["dns-agent"]
    assert agent["command"] == ["--dns"] and "--profile dns-agent" in start and "ports" not in agent
    assert sorted(agent["networks"]) == ["dns-private", "egress"]
    assert f"EDGE_ID={EDGE_ID}" in env and "EDGE_BOOTSTRAP_TOKEN=" + "t" * 64 in env and "EDGE_CONTROL_URL=https://edge-control.ops.example.test:8443" in env
    assert "edge-agent" not in services and not any(name.startswith("cell-") for name in services)


class Control:
    """The control host as Fleet reaches it: it answers an enrollment, or refuses it."""

    def __init__(self, *, ok: bool = True) -> None:
        self.ok, self.commands = ok, []

    def run(self, _target, command: str, **_kwargs):
        self.commands.append(command)
        answer = json.dumps({"edge_id": EDGE_ID, "bootstrap_token": "t" * 64})
        return SimpleNamespace(ok=self.ok, stdout=answer if self.ok else "", stderr="" if self.ok else 'The "--dns" option does not exist.')


def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control: Control, installed: set[str]) -> FleetEngine:
    value = FleetEngine(tmp_path / "state", ROOT, tmp_path / "bundles", transport=control, say=lambda _: None)
    monkeypatch.setattr(value, "installed", lambda: installed)
    monkeypatch.setattr(value, "targets", lambda _state=None: {"control-1": "control", "dns-1": "dns"})
    monkeypatch.setattr(value, "_render", lambda _state, **_kwargs: {})
    return value


def test_an_upgraded_dns_host_is_enrolled_without_a_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet(tmp_path)
    control, said = Control(), []
    value = engine(tmp_path, monkeypatch, control, {"control-1", "dns-1"})
    assert value.enroll_dns_nodes(said.append) == ["dns-1"]
    assert "cdnf:edges:enroll dns-1" in control.commands[0] and control.commands[0].endswith("--dns")
    assert "--ipv4" not in control.commands[0]
    assert value.state()["nodes"]["dns-1"]["extra_env"]["EDGE_ID"] == EDGE_ID
    assert value.enroll_dns_nodes(said.append) == [] and len(control.commands) == 1, "enrolled once"
    assert not value._needs_enrollment(value.state(), "dns-1")


def test_a_control_plane_that_cannot_enroll_it_changes_nothing_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet(tmp_path)
    said: list[str] = []
    value = engine(tmp_path, monkeypatch, Control(ok=False), {"dns-1"})
    assert value.enroll_dns_nodes(said.append) == []
    assert "EDGE_ID" not in value.state()["nodes"]["dns-1"]["extra_env"]
    assert "not enrolled, so it gets no new zones yet" in said[0]


def test_hosts_not_yet_installed_and_lightning_stream_need_no_enrollment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet(tmp_path)
    control = Control()
    value = engine(tmp_path, monkeypatch, control, set())
    assert value.enroll_dns_nodes() == [] and value._needs_enrollment(value.state(), "dns-1"), "bootstrap enrolls it"
    state = value.state()
    state["features"]["dns_distribution"] = {"mode": "lightning_stream"}
    assert not value._needs_enrollment(state, "dns-1") and control.commands == []
