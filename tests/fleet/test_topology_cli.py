"""`topology review`: exit codes, JSON, the offline note, and that it changes nothing."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from test_inventory import HOST, PASS  # noqa: E402

from cdnfoundry_fleet import engine as engine_module  # noqa: E402
from cdnfoundry_fleet import inventory as inv  # noqa: E402
from cdnfoundry_fleet.cli import main  # noqa: E402
from cdnfoundry_fleet.common import FleetError  # noqa: E402
from cdnfoundry_fleet.ssh import Target, save_target  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402
from cdnfoundry_fleet.vault import Vault  # noqa: E402

NODES = (
    ("control-1", "control", "eu", "fra", "192.0.2.5"),
    ("dns-1", "dns", "eu", "fra", "192.0.2.11"),
    ("dns-2", "dns", "as", "sin", "192.0.2.12"),
    ("edge-1", "edge", "eu", "fra", "192.0.2.21"),
    ("edge-2", "edge", "as", "sin", "192.0.2.22"),
)


def build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nodes: tuple[tuple[str, str, str, str, str], ...] = NODES) -> Vault:
    monkeypatch.setenv("CDNF_FLEET_PASSPHRASE", PASS)
    path = tmp_path / "fleet.db"
    assert main(["init", "--vault", str(path), "--non-interactive", "--operator-domain", "ops.example.test", "--platform-domain", "cdn.example.test", "--release", "v2.0.0"]) == 0
    vault = Vault(path, PASS)
    with vault.session() as work:
        store = FleetState(work)
        state = store.load()
        for name, role, region, location, ip in nodes:
            state = store.add_node(state, {"name": name, "role": role, "region": region, "location": location, "public_ipv4": ip})
            save_target(work, Target(name, "127.0.0.1", 22, "root"))
    return vault


def answer(*pairs: tuple[str, str]) -> dict:
    return {"ok": True, "configured": True, "nameservers": [{"hostname": h, "use": "pair 1", "shared": False, "addresses": [a]} for h, a in pairs]}


@pytest.fixture()
def passing(tmp_path, monkeypatch, capsys):
    vault = build(tmp_path, monkeypatch)
    capsys.readouterr()
    monkeypatch.setattr(engine_module.FleetEngine, "nameserver_addresses", lambda self: answer(("ns3.cdn.example.test", "192.0.2.11"), ("ns4.cdn.example.test", "192.0.2.12")))
    return vault


def test_a_sound_design_exits_zero_and_changes_nothing(passing, capsys) -> None:
    def snapshot() -> bytes:
        with passing.read_session() as work:
            return (work / "fleet.json").read_bytes()

    before = snapshot()
    capsys.readouterr()
    assert main(["topology", "review", "--vault", str(passing.path)]) == 0  # no rule finds anything, and the unread hardware is a note
    out = capsys.readouterr().out
    assert "passes every rule that ran" in out and "Not checked:" in out and "hardware-minimum" in out
    assert snapshot() == before  # the inventory and the generation are untouched; only the history line is added


def test_findings_give_a_distinct_exit_code_and_a_fix(tmp_path, monkeypatch, capsys) -> None:
    capsys.readouterr()
    vault = build(tmp_path, monkeypatch, tuple(n for n in NODES if n[0] != "dns-2"))
    capsys.readouterr()
    monkeypatch.setattr(engine_module.FleetEngine, "nameserver_addresses", lambda self: answer())
    assert main(["topology", "review", "--vault", str(vault.path)]) == 7
    out = capsys.readouterr().out
    assert "[error] dns-node-count: Too few DNS nodes" in out and "Run: scripts/cdnfoundry-fleet add-node --node dns-edge-" in out and "Next node: a dns-edge node" in out
    assert "How each role is installed:" in out and "not node add" in out


def test_json_carries_the_findings_the_next_node_and_the_install_paths(tmp_path, monkeypatch, capsys) -> None:
    vault = build(tmp_path, monkeypatch, tuple(n for n in NODES if n[0] != "dns-2"))
    capsys.readouterr()
    monkeypatch.setattr(engine_module.FleetEngine, "nameserver_addresses", lambda self: answer())
    assert main(["topology", "review", "--vault", str(vault.path), "--json"]) == 7
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False and {f["rule"] for f in result["findings"]} >= {"dns-node-count"}
    assert set(result["findings"][0]) == {"rule", "title", "severity", "nodes", "message", "fix", "command", "gap", "suggest"}
    assert result["next_node"]["role"] == "dns-edge" and {p["role"] for p in result["install_paths"]} >= {"control", "usage"}


def test_a_clean_design_exits_zero(tmp_path, monkeypatch, capsys) -> None:
    nodes = NODES + (("mon-1", "monitoring", "eu", "ams", "192.0.2.40"),)
    vault = build(tmp_path, monkeypatch, nodes)
    capsys.readouterr()
    monkeypatch.setattr(engine_module.FleetEngine, "nameserver_addresses", lambda self: answer(("ns3.cdn.example.test", "192.0.2.11"), ("ns4.cdn.example.test", "192.0.2.12")))
    with vault.session() as work:
        for name in ("control-1", "dns-1", "dns-2", "edge-1", "edge-2", "mon-1"):
            (work / "inventory").mkdir(exist_ok=True)
            (work / "inventory" / f"{name}.json").write_text(json.dumps(inv.parse(HOST)))
    assert main(["topology", "review", "--vault", str(vault.path)]) == 0
    assert "passes every rule that ran" in capsys.readouterr().out


def test_an_unreadable_control_plane_is_a_note_and_only_its_rule_is_skipped(tmp_path, monkeypatch, capsys) -> None:
    vault = build(tmp_path, monkeypatch)
    capsys.readouterr()

    def refuse(self):
        raise FleetError("connection refused")

    monkeypatch.setattr(engine_module.FleetEngine, "nameserver_addresses", refuse)
    assert main(["topology", "review", "--vault", str(vault.path), "--json"]) == 0  # a skipped rule is a note, not a finding
    result = json.loads(capsys.readouterr().out)
    skipped = {s["rule"]: s["reason"] for s in result["skipped"]}
    assert "connection refused" in skipped["customer-pair-locations"] and "hardware-minimum" in skipped
    assert "customer-pair-locations" not in {f["rule"] for f in result["findings"]}


def test_offline_never_calls_the_control_plane(tmp_path, monkeypatch, capsys) -> None:
    vault = build(tmp_path, monkeypatch)
    capsys.readouterr()

    def forbidden(self):
        raise AssertionError("the control plane was called")

    monkeypatch.setattr(engine_module.FleetEngine, "nameserver_addresses", forbidden)
    main(["topology", "review", "--vault", str(vault.path), "--offline"])
    assert "not read, as asked" in capsys.readouterr().out


def test_the_review_reads_the_hardware_fleet_recorded(tmp_path, monkeypatch, capsys) -> None:
    vault = build(tmp_path, monkeypatch)
    capsys.readouterr()
    monkeypatch.setattr(engine_module.FleetEngine, "nameserver_addresses", lambda self: answer())
    small = inv.parse(HOST)
    small["cpu_cores"], small["mem_total_mb"] = 1, 900
    with vault.session() as work:
        (work / "inventory").mkdir(exist_ok=True)
        (work / "inventory" / "dns-1.json").write_text(json.dumps(small))
    main(["topology", "review", "--vault", str(vault.path), "--json"])
    found = [f for f in json.loads(capsys.readouterr().out)["findings"] if f["rule"] == "hardware-minimum"]
    assert [f["nodes"] for f in found] == [["dns-1"]]
