"""One cache per PoP: off by default, what an enabled PoP's hosts are given, and what is refused."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from test_fleet import add, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import impact, peer_cache, topology
from cdnfoundry_fleet.common import ValidationError
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]
REAL = yaml.safe_load((ROOT / "compose.prod.yml").read_text(encoding="utf-8"))


def with_cells(repo: Path) -> None:
    """The test repository has no cells; give it two of the real ones."""
    path = repo / "compose.prod.yml"
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    for name in ("cell-01", "cell-02"):
        compose["services"][name] = {"image": "example/edge:1", "profiles": ["edge"], "environment": {"EDGE_CELL_NAME": name},
                                     "ports": [f"127.0.0.1:1808{name[-1]}:8081"], "volumes": [], "networks": ["edge"]}
    compose.setdefault("networks", {}).setdefault("edge", {})
    path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def fleet(store: FleetState) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    for index in (1, 2, 3):
        add(store, {**node(f"sin-{index}", "edge", f"192.0.2.{40 + index}"), "pop": "sin"})
    add(store, {**node("fra-1", "edge", "192.0.2.61"), "pop": "fra"})


def change(store: FleetState, candidate_of) -> None:  # noqa: F811
    with store.locked():
        candidate = candidate_of(store.load())
        store.validate(candidate, require_secrets=False)
        store._write(candidate)


def turn_on(store: FleetState) -> None:  # noqa: F811
    for index in (1, 2, 3):
        change(store, lambda s, i=index: peer_cache.set_address(s, f"sin-{i}", f"10.1.0.{i}", f"fd00:1::{i}"))
    change(store, lambda s: peer_cache.set_enabled(s, "sin", True))


def render(store: FleetState, repo: Path, tmp_path: Path, name: str) -> Path:  # noqa: F811
    with store.locked():
        Renderer(repo, store, tmp_path / "bundles").render(store.load())
    return tmp_path / "bundles" / name


def files(directory: Path) -> dict[str, str]:
    return {str(p.relative_to(directory)): p.read_text(encoding="utf-8", errors="replace") for p in sorted(directory.rglob("*")) if p.is_file()}


def test_off_by_default_and_only_the_enabled_pop_changes(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    before = {name: files(render(store, source_repo, tmp_path, name)) for name in ("sin-1", "fra-1")}
    for bundle in before.values():
        assert "EDGE_PEER_CACHE" not in bundle["compose.yml"] and not any(path.startswith("secrets/peer-cache") for path in bundle)
    # Addresses alone change nothing.
    for index in (1, 2, 3):
        change(store, lambda s, i=index: peer_cache.set_address(s, f"sin-{i}", f"10.1.0.{i}", None))
    assert files(render(store, source_repo, tmp_path, "sin-1"))["compose.yml"] == before["sin-1"]["compose.yml"]

    turn_on(store)
    assert files(render(store, source_repo, tmp_path, "fra-1")) == before["fra-1"]
    bundle = render(store, source_repo, tmp_path, "sin-2")
    compose = yaml.safe_load((bundle / "compose.yml").read_text(encoding="utf-8"))
    first, second = compose["services"]["cell-01"], compose["services"]["cell-02"]
    assert first["environment"]["EDGE_PEER_CACHE"] == "true"
    assert "10.1.0.2:18601:8445/tcp" in first["ports"] and "[fd00:1::2]:18601:8445/tcp" in first["ports"]
    assert "10.1.0.2:18602:8445/tcp" in second["ports"]
    assert "./secrets/peer-cache/cell-01:/run/peer-cache:ro" in first["volumes"]
    listed = json.loads((bundle / "secrets/peer-cache/cell-02/peers.json").read_text(encoding="utf-8"))
    assert listed["self"] == "sin-2" and [m["name"] for m in listed["members"]] == ["sin-1", "sin-2", "sin-3"]
    assert {m["port"] for m in listed["members"]} == {18602} and listed["members"][0]["addresses"] == ["10.1.0.1", "fd00:1::1"]

    # The firewall admits the other hosts of the PoP, on the peer ports, and drops everyone else.
    firewall = (bundle / "firewall.sh").read_text(encoding="utf-8")
    assert '--ctorigdstport "18601" --ctdir ORIGINAL -s "10.1.0.1" -j RETURN' in firewall
    assert '--ctorigdstport "18601" --ctdir ORIGINAL -s "fd00:1::3" -j RETURN' in firewall
    assert '--ctorigdstport "18601" --ctdir ORIGINAL -j DROP' in firewall
    peer_rules = [line for line in firewall.splitlines() if '--ctorigdstport "186' in line]
    assert peer_rules and not [line for line in peer_rules if '"10.1.0.2"' in line or '"192.0.2.61"' in line]
    assert "18601" not in (render(store, source_repo, tmp_path, "fra-1") / "firewall.sh").read_text(encoding="utf-8")


def test_certificates_belong_to_one_pop_and_are_replaced_when_a_host_leaves(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    turn_on(store)
    bundle = render(store, source_repo, tmp_path, "sin-1") / "secrets/peer-cache/cell-01"
    ca = (bundle / "ca.crt").read_text()
    subprocess.run(["openssl", "verify", "-CAfile", str(bundle / "ca.crt"), "-purpose", "sslclient", str(bundle / "node.crt")], check=True, capture_output=True)
    text = subprocess.run(["openssl", "x509", "-in", str(bundle / "node.crt"), "-noout", "-text"], check=True, capture_output=True, text=True).stdout
    assert "DNS:peer.cdnfoundry.internal" in text and "TLS Web Server Authentication" in text and "TLS Web Client Authentication" in text
    again = render(store, source_repo, tmp_path, "sin-1") / "secrets/peer-cache/cell-01"
    assert (again / "ca.crt").read_text() == ca, "rendering again keeps the authority"
    with store.locked():
        state = store.load()
        state["nodes"]["sin-3"]["enabled"] = False
        store._write(state)
    after = render(store, source_repo, tmp_path, "sin-1") / "secrets/peer-cache/cell-01"
    assert (after / "ca.crt").read_text() != ca, "a host left, so what it holds is refused"


def test_refusals_and_a_pop_that_stops_qualifying(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    with store.locked():
        state = store.load()
    for ipv4, ipv6 in (("127.0.0.1", None), ("169.254.1.1", None), ("8.8.8.8", None), (None, "::1"), (None, "fe80::1"), ("fd00::1", None)):
        with pytest.raises(ValidationError):
            peer_cache.set_address(state, "sin-1", ipv4, ipv6)
    with pytest.raises(ValidationError, match="not an edge host"):
        peer_cache.set_address(state, "control-1", "10.1.0.9", None)
    with pytest.raises(ValidationError, match="at least two"):
        peer_cache.set_enabled(state, "fra", True)
    with pytest.raises(ValidationError, match="No private peer address"):
        peer_cache.set_enabled(state, "sin", True)
    mixed = peer_cache.set_address(peer_cache.set_address(state, "sin-1", "10.1.0.1", None), "sin-2", None, "fd00:1::2")
    mixed = peer_cache.set_address(mixed, "sin-3", "10.1.0.3", None)
    with pytest.raises(ValidationError, match="share no address family"):
        peer_cache.set_enabled(mixed, "sin", True)
    with pytest.raises(ValidationError, match="Duplicate peer address"):
        store.validate(peer_cache.set_address(mixed, "sin-2", "10.1.0.1", None), require_secrets=False)

    turn_on(store)
    with store.locked():
        state = store.load()
        for name in ("sin-2", "sin-3"):
            state["nodes"][name]["enabled"] = False
        store._write(state)
    assert "EDGE_PEER_CACHE" not in (render(store, source_repo, tmp_path, "sin-1") / "compose.yml").read_text(encoding="utf-8")
    findings = [f for f in topology.review(state)["findings"] if f["rule"] == "peer-cache"]
    assert findings and "at least two" in findings[0]["message"] and findings[0]["command"].endswith("peer-cache disable sin")
    change(store, lambda s: peer_cache.set_enabled(s, "sin", False))
    with store.locked():
        assert not [f for f in topology.review(store.load())["findings"] if f["rule"] == "peer-cache"]


def test_the_impact_of_a_new_list_is_a_cell_restart() -> None:
    rule = impact._rule("secrets/peer-cache/cell-01/peers.json")
    assert rule is not None and rule[3] == "restart" and "cell-01" in rule[2]


def test_the_command_records_the_change(store: FleetState, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    from cdnfoundry_fleet.cli import main

    fleet(store)
    command = ["--state-dir", str(store.state_dir), "peer-cache"]
    for index in (1, 2, 3):
        assert main([*command, "address", f"sin-{index}", "--ipv4", f"10.1.0.{index}"]) == 0
    assert main([*command, "enable", "sin"]) == 0
    capsys.readouterr()
    assert main([*command, "status"]) == 0
    rows = {row["pop"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["sin"]["enabled"] and not rows["fra"]["enabled"] and rows["sin"]["hosts"][0]["addresses"] == ["10.1.0.1"]
    assert main([*command, "enable", "fra"]) != 0
    assert main([*command, "disable", "sin"]) == 0


def test_a_host_network_host_binds_its_own_ports_and_filters_them_on_input(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    turn_on(store)

    def on_the_host_network(state: dict[str, Any]) -> dict[str, Any]:
        state["nodes"]["sin-2"].setdefault("extra_env", {})["EDGE_RUNTIME_STORE"] = "true"
        state["features"]["host_network"] = {"hosts": {"sin-2": {"stage": "active"}}}
        return state

    change(store, on_the_host_network)
    peer_compose = {"services": {name: {"network_mode": "host", "environment": {}, "volumes": []} for name in ("cell-01", "cell-02")}}
    peer_cache.apply_compose(store.load(), store.load()["nodes"]["sin-2"], peer_compose)
    cell = peer_compose["services"]["cell-02"]
    assert cell["environment"]["EDGE_PEER_LISTEN"] == "10.1.0.2:18602,[fd00:1::2]:18602" and "ports" not in cell
    from cdnfoundry_fleet.firewall import render_firewall_script

    firewall = render_firewall_script(store.load(), store.load()["nodes"]["sin-2"])
    assert '"$ipt" -w -A "$input" -p tcp --dport "18601" -s "10.1.0.1" -j RETURN' in firewall
    assert '"$ipt" -w -A "$input" -p tcp --dport "18601" -j DROP' in firewall
    assert '--ctorigdstport "18601"' not in firewall
    # The other hosts of the PoP still publish through Docker and dial the same ports.
    assert '--ctorigdstport "18601"' in render_firewall_script(store.load(), store.load()["nodes"]["sin-1"])
