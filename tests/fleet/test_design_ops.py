"""The design in Fleet's state and on the command line: versioned, vault-sealed, and never installing or removing a node."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from test_inventory import HOST, PASS  # noqa: E402

from cdnfoundry_fleet.cli import main  # noqa: E402
from cdnfoundry_fleet.design_store import KEPT_VERSIONS, DesignStore  # noqa: E402
from cdnfoundry_fleet.common import StateError  # noqa: E402
from cdnfoundry_fleet.ssh import Result  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402
from cdnfoundry_fleet.vault import Vault  # noqa: E402


class Transport:
    """Answers the inventory script and records every command, so a test can prove nothing was installed."""

    commands: list[str] = []

    def __init__(self, work: Path | None = None) -> None:
        pass

    def ensure_fleet_key(self) -> str:
        return "ssh-ed25519 AAAA fleet"

    def public_key(self) -> str:
        return self.ensure_fleet_key()

    def pin_host_key(self, target) -> str:
        return target.host

    def run(self, target, command, **_):
        Transport.commands.append(command)
        return Result(0, HOST, "")


@pytest.fixture()
def fleet(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CDNF_FLEET_PASSPHRASE", PASS)
    monkeypatch.setattr("cdnfoundry_fleet.engine.SshTransport", Transport)
    Transport.commands = []
    path = tmp_path / "fleet.db"
    assert main(["init", "--vault", str(path), "--non-interactive", "--operator-domain", "ops.example.test", "--platform-domain", "cdn.example.test", "--release", "v2.0.0"]) == 0
    capsys.readouterr()
    return path


def run(path: Path, capsys, *args: str) -> tuple[int, str]:
    code = main(["topology", *args, "--vault", str(path), "--yes"])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def state_of(path: Path) -> dict:
    with Vault(path, PASS).read_session() as work:
        return FleetState(work).load()


def saved_design(path: Path) -> dict:
    with Vault(path, PASS).read_session() as work:
        return DesignStore(work).load()


def test_suggest_and_an_empty_status_change_nothing(fleet, capsys) -> None:
    with Vault(fleet, PASS).read_session() as work:
        before = (work / "fleet.json").read_bytes()
    code, out = run(fleet, capsys, "suggest", "--design", "small")
    assert code == 0 and "Small production" in out and "not yet confirmed" not in out and "Losing one location" in out
    code, out = run(fleet, capsys, "status")
    assert code == 3 and "No design is chosen" in out
    with Vault(fleet, PASS).read_session() as work:
        assert (work / "fleet.json").read_bytes() == before and not (work / "design").exists()


def test_choose_place_skip_and_remove_keep_every_node_and_install_nothing(fleet, capsys) -> None:
    code, out = run(fleet, capsys, "choose", "--design", "small")
    assert code == 0 and "Nothing was installed" in out
    code, out = run(fleet, capsys, "assign", "--place", "control-frankfurt-1", "--node", "control-1", "--public-ipv4", "192.0.2.5")
    assert code == 0 and "scripts/cdnfoundry-fleet deploy" in out
    code, out = run(fleet, capsys, "propose", "--address", "192.0.2.21", "--location", "amsterdam", "--json")
    proposal = json.loads(out)
    assert proposal["place"] == "dns-edge-amsterdam-1" and proposal["server"]["cpu_cores"] >= 1
    code, out = run(fleet, capsys, "assign", "--place", proposal["place"], "--node", "pop-ams", "--public-ipv4", "192.0.2.21", "--location", "amsterdam")
    assert code == 0, out
    nodes = state_of(fleet)["nodes"]
    assert nodes["pop-ams"]["role"] == "dns-edge" and nodes["pop-ams"]["location"] == "amsterdam"
    assert not [c for c in Transport.commands if "docker compose" in c and " up " in c]

    code, out = run(fleet, capsys, "status", "--json")
    status = json.loads(out)
    found = {p["id"]: p for p in status["places"]}
    assert found["control-frankfurt-1"]["state"] == "assigned" and found["control-frankfurt-1"]["commands"] == ["scripts/cdnfoundry-fleet setup", "scripts/cdnfoundry-fleet deploy"]
    assert found["dns-edge-frankfurt-1"]["state"] == "free" and status["current_stage"] == 1

    assert run(fleet, capsys, "skip", "--place", "monitoring-frankfurt-1")[0] == 0
    code, out = run(fleet, capsys, "skip", "--place", "pop-ams")
    assert code == 3
    code, out = run(fleet, capsys, "skip", "--place", "dns-edge-amsterdam-1")
    assert code == 3 and "does not remove a node" in out

    assert run(fleet, capsys, "choose", "--remove")[0] == 0
    assert saved_design(fleet) is None and sorted(state_of(fleet)["nodes"]) == ["control-1", "pop-ams"]


def test_a_running_fleet_is_imported_and_a_changed_design_reports_the_difference(fleet, capsys) -> None:
    with Vault(fleet, PASS).session() as work:
        store = FleetState(work)
        state = store.load()
        state = store.add_node(state, {"name": "control-1", "role": "control", "location": "frankfurt", "region": "eu", "public_ipv4": "192.0.2.5"})
        store.add_node(state, {"name": "pop-1", "role": "dns-edge", "location": "frankfurt", "region": "eu", "public_ipv4": "192.0.2.6"})
    code, out = run(fleet, capsys, "choose", "--design", "small")
    assert code == 0 and "control-1, pop-1" in out
    code, out = run(fleet, capsys, "choose", "--design", "multi-region")
    assert code == 0 and "keep running" in out and "pop-1" in out
    assert sorted(state_of(fleet)["nodes"]) == ["control-1", "pop-1"]
    assert saved_design(fleet)["revision"] == 2


def test_a_control_standby_place_names_its_own_command(fleet, capsys) -> None:
    run(fleet, capsys, "choose", "--design", "regional-ha")
    run(fleet, capsys, "assign", "--place", "control-frankfurt-1", "--node", "control-1", "--public-ipv4", "192.0.2.5")
    code, out = run(fleet, capsys, "assign", "--place", "control-standby-amsterdam-1", "--node", "control-2", "--public-ipv4", "192.0.2.9")
    assert code == 3 and "control add-standby" in out


def test_the_design_file_keeps_a_bounded_number_of_versions_and_refuses_an_unknown_schema(tmp_path) -> None:
    store = DesignStore(tmp_path)
    design = {"template": "small", "title": "Small production", "answers": {}, "places": [], "notes": []}
    for _ in range(KEPT_VERSIONS + 5):
        saved = store.save(design)
    assert saved["revision"] == KEPT_VERSIONS + 5
    assert len(list((tmp_path / "design" / "history").glob("*.json"))) == KEPT_VERSIONS
    store.path.write_text('{"schema_version": 99}', encoding="utf-8")
    with pytest.raises(StateError):
        store.load()
