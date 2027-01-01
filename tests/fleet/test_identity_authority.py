"""Replacing the authority behind edge identities: the three steps, what each bundle gets, and what is refused."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import identity_authority as ia  # noqa: E402
from cdnfoundry_fleet import impact  # noqa: E402
from cdnfoundry_fleet.common import FleetError, ValidationError  # noqa: E402
from cdnfoundry_fleet.control_cli import Control  # noqa: E402
from cdnfoundry_fleet.engine import FleetEngine  # noqa: E402
from cdnfoundry_fleet.ssh import Target  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402
from test_bundle_compose import images  # noqa: E402

HOSTS = ("edge-1", "dns-1", "hub-1")


class ControlPlane:
    """Answers the status command the way the deployed control plane would."""

    def __init__(self) -> None:
        self.answer: dict[str, Any] | str = {}
        self.deployed("none")

    def deployed(self, step: str, *, not_informed: tuple[str, ...] = (), on_current: tuple[str, ...] = HOSTS, on_next: tuple[str, ...] = ()) -> None:
        self.answer = {"replacing": step != "none", "issuer": "next" if step == "issue" else "current", "authorities": [], "hosts": [],
                       "not_informed": list(not_informed), "on_current": list(on_current), "on_next": list(on_next)}

    def run(self, target: Target, command: str, **_: Any) -> Any:
        assert target.name == "control-1" and ia.STATUS_COMMAND in command
        return SimpleNamespace(stdout=self.answer if isinstance(self.answer, str) else json.dumps(self.answer) + "\n", stderr="", returncode=0)


@pytest.fixture
def fleet(tmp_path: Path) -> tuple[FleetEngine, ControlPlane]:
    store = FleetState(tmp_path / "state")
    state = store.init({"operator_domain": "ops.example.test", "platform_domain": "cdn.example.test", "release": "v2.0.0", "acme_email": "acme@example.test"})
    for number, (name, role) in enumerate((("control-1", "control"), ("edge-1", "edge"), ("dns-1", "dns"), ("hub-1", "hub")), start=1):
        state = store.add_node(state, {"name": name, "role": role, "public_ipv4": f"93.184.216.{number}", "extra_env": images()})
    plane = ControlPlane()
    engine = FleetEngine(store.state_dir, ROOT, tmp_path / "bundles", transport=plane, say=lambda _: None)
    engine.targets = lambda state=None: {"control-1": Target("control-1", "192.0.2.1")}  # type: ignore[method-assign]
    return engine, plane


def rendered(engine: FleetEngine) -> Path:
    from cdnfoundry_fleet.render import Renderer

    Renderer(ROOT, engine.store, engine.output_dir).render(engine.state())
    return engine.output_dir


def authorities(path: Path) -> int:
    return path.read_text().count("BEGIN CERTIFICATE")


def test_the_three_steps_reach_the_bundles_and_leave_one_authority(fleet: tuple[FleetEngine, ControlPlane]) -> None:
    engine, plane = fleet
    out = rendered(engine)
    first = (out / "control-1/pki/edge-identity-ca.crt").read_text()
    assert authorities(out / "control-1/pki/edge-identity-ca.crt") == 1
    assert "EDGE_IDENTITY_ISSUER" not in (out / "control-1/.env.prod").read_text(), "without a replacement the bundle is as before"

    assert ia.change(engine, "start")["next"] == "run `apply-config`"
    out = rendered(engine)
    for host in ("control-1", "edge-1", "hub-1"):
        assert (out / host / "pki/edge-identity-ca.crt").read_text().startswith(first)
        assert authorities(out / host / "pki/edge-identity-ca.crt") == 2
    assert (out / "control-1/pki/edge-identity-next-ca.key").stat().st_mode & 0o777 == 0o600
    assert not [p for host in ("edge-1", "hub-1", "dns-1") for p in (out / host / "pki").glob("edge-identity*.key")], "no host outside the control plane holds a signing key"
    names = {subprocess.run(["openssl", "x509", "-noout", "-subject"], input=pem + "-----END CERTIFICATE-----\n", capture_output=True, text=True, check=True).stdout
             for pem in (out / "hub-1/pki/edge-identity-ca.crt").read_text().split("-----END CERTIFICATE-----\n")[:2]}
    assert len(names) == 2, "two authorities of one name cannot be told apart"
    assert "EDGE_IDENTITY_ISSUER=current" in (out / "control-1/.env.prod").read_text().replace("'", "").replace('"', "")
    subprocess.run(["sh", "-n", "start.sh"], cwd=out / "control-1", check=True)
    assert "pki/edge-identity-next-ca.key" in (out / "control-1/start.sh").read_text()
    config = json.loads(subprocess.run(["docker", "compose", "--env-file", ".env.prod", "--profile", "*", "config", "--format", "json"], cwd=out / "control-1", capture_output=True, text=True, check=True).stdout)
    assert any(v["target"] == "/run/secrets/edge-identity-next-ca.key" and v["source"].endswith("pki/edge-identity-next-ca.key") for v in config["services"]["core"]["volumes"])

    plane.deployed("start")
    ia.change(engine, "issue")
    assert "EDGE_IDENTITY_ISSUER=next" in (rendered(engine) / "control-1/.env.prod").read_text().replace("'", "").replace('"', "")
    plane.deployed("issue", on_current=(), on_next=HOSTS)
    ia.change(engine, "finish")
    out = rendered(engine)
    last = (out / "hub-1/pki/edge-identity-ca.crt").read_text()
    assert authorities(out / "hub-1/pki/edge-identity-ca.crt") == 1 and last != first
    assert not (out / "control-1/pki/edge-identity-next-ca.key").exists()
    assert ia.section(engine.state()) is None
    assert len(list((engine.store.pki_dir / "retired").iterdir())) == 2


def test_no_step_is_taken_before_the_hosts_have_followed(fleet: tuple[FleetEngine, ControlPlane]) -> None:
    engine, plane = fleet
    ia.change(engine, "start")
    with pytest.raises(ValidationError, match="apply-config"):
        ia.change(engine, "issue")
    assert "apply-config" in ia.status(engine)["next"]
    plane.deployed("start", not_informed=("hub-1",))
    assert ia.status(engine)["waiting_for"] == ["hub-1"]
    with pytest.raises(ValidationError, match="hub-1.*enrolled again"):
        ia.change(engine, "issue")
    plane.deployed("start")
    assert "identity-authority issue" in ia.status(engine)["next"]
    ia.change(engine, "issue")
    plane.deployed("issue", on_current=("edge-1",), on_next=("dns-1", "hub-1"))
    with pytest.raises(ValidationError, match="edge-1"):
        ia.change(engine, "finish")
    assert ia.section(engine.state())["issuer"] == "next"  # type: ignore[index]
    assert ia.change(engine, "finish", leave_behind=True)["left_behind"] == ["edge-1"]


def test_every_step_but_the_last_can_be_undone(fleet: tuple[FleetEngine, ControlPlane]) -> None:
    engine, plane = fleet
    before = (rendered(engine) / "control-1/pki/edge-identity-ca.crt").read_text()
    with pytest.raises(ValidationError, match="no replacement is running"):
        ia.change(engine, "back")
    ia.change(engine, "start")
    plane.deployed("start")
    with pytest.raises(ValidationError, match="a replacement is running"):
        ia.change(engine, "start")
    ia.change(engine, "issue")
    plane.deployed("issue", on_current=("dns-1",), on_next=("edge-1", "hub-1"))
    ia.change(engine, "back")
    with pytest.raises(ValidationError, match="still issues from the next"):
        ia.change(engine, "back")
    plane.deployed("start", on_current=("dns-1", "hub-1"), on_next=("edge-1",))
    with pytest.raises(ValidationError, match="edge-1.*return by themselves"):
        ia.change(engine, "back")
    plane.deployed("start")
    ia.change(engine, "back")
    assert ia.section(engine.state()) is None
    assert (rendered(engine) / "control-1/pki/edge-identity-ca.crt").read_text() == before


def test_a_control_plane_that_cannot_answer_changes_nothing(fleet: tuple[FleetEngine, ControlPlane]) -> None:
    engine, plane = fleet
    for answer in ("", "Command not defined\n", "{}\n"):
        plane.answer = answer
        with pytest.raises(FleetError, match="needs the release"):
            ia.change(engine, "start")
    assert not (engine.store.pki_dir / "edge-identity-next-ca.key").exists()


def test_the_services_that_read_the_authorities_restart_and_hosts_do_not(fleet: tuple[FleetEngine, ControlPlane]) -> None:
    engine, _ = fleet
    rule = next(r for r in impact.RULES if "pki/edge-identity-ca.crt".startswith(r[0]))
    assert rule[3] == "restart" and {"core", "horizon", "edge-control"} <= set(rule[2])
    assert not {"edge-agent", "hub", "dns-agent", "cell-01"} & set(rule[2])


def test_a_standby_without_the_next_key_is_not_ready() -> None:
    files = {k: "a" for k in ("edge_identity_ca_certificate", "edge_identity_ca_private_key", "edge_server_ca_certificate", "edge_proxy_secret",
                              "valkey_password", "replication_password", "ingress_certificate")}
    replica = {"in_recovery": True, "streaming": True, "lag_seconds": 0}
    standby = {"control_db": replica, "pdns_db": replica, "valkey": {"link": "up"}, "files": files, "application": {"app_key": "a"}}
    active = {"files": {**files, "edge_identity_next_ca_private_key": "b"}, "application": {"app_key": "a"}}
    assess = Control.assess
    assert assess(active, standby, {"edges_missing_addresses": 0}) == ("degraded", ["secret_fingerprint_mismatch"])
    assert assess({**active, "files": files}, standby, {"edges_missing_addresses": 0}) == ("ready", [])
    standby["files"] = active["files"]
    assert assess(active, standby, {"edges_missing_addresses": 0}) == ("ready", [])
