"""The regional cache tier: off by default, what a tier host and every other edge host is given, and what is refused."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from test_fleet import add, node, source_repo, store  # noqa: F401  (fixtures)
from test_peer_cache import change, files, render, turn_on, with_cells

from cdnfoundry_fleet import cache_tier, impact
from cdnfoundry_fleet.common import ValidationError
from cdnfoundry_fleet.firewall import render_firewall_script
from cdnfoundry_fleet.state import FleetState


def fleet(store: FleetState) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    for index in (1, 2, 3):
        add(store, {**node(f"sin-{index}", "edge", f"192.0.2.{40 + index}"), "pop": "sin", "region": "asia"})
    add(store, {**node("fra-1", "edge", "192.0.2.61"), "pop": "fra", "region": "eu", "public_ipv6": "2001:db8::61"})
    add(store, {**node("par-1", "edge", "192.0.2.71"), "pop": "par", "region": "eu"})


def tier(store: FleetState, *names: str) -> None:  # noqa: F811
    for name in names:
        change(store, lambda s, n=name: cache_tier.change(s, n, True))


def test_off_by_default_and_what_each_host_is_given(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    before = files(render(store, source_repo, tmp_path, "par-1"))
    assert not any("cache-tier" in path for path in before) and "EDGE_CACHE_TIER" not in before["compose.yml"]
    tier(store, "fra-1", "sin-2")

    served = render(store, source_repo, tmp_path, "fra-1")
    cell = yaml.safe_load((served / "compose.yml").read_text(encoding="utf-8"))["services"]["cell-02"]
    assert cell["environment"]["EDGE_CACHE_TIER"] == "true" and cell["environment"]["EDGE_TIER_LISTEN"] == "8446,[::]:8446"
    assert "0.0.0.0:18612:8446/tcp" in cell["ports"] and "[::]:18612:8446/tcp" in cell["ports"]

    # Another edge host asks the tier and never listens.
    asking = render(store, source_repo, tmp_path, "par-1")
    cell = yaml.safe_load((asking / "compose.yml").read_text(encoding="utf-8"))["services"]["cell-02"]
    assert cell["environment"]["EDGE_CACHE_TIER"] == "true" and "EDGE_TIER_LISTEN" not in cell["environment"]
    assert not [p for p in cell["ports"] if "8446" in p]
    listed = json.loads((asking / "generated/cache-tier/cell-02/tier.json").read_text(encoding="utf-8"))
    assert listed["self"] == "par-1" and listed["region"] == "eu" and sorted(listed["regions"]) == ["asia", "eu"]
    assert listed["regions"]["eu"] == [{"name": "fra-1", "addresses": ["192.0.2.61", "2001:db8::61"], "port": 18612}]

    # The two hosts trust one authority.
    paths = [bundle / "secrets/cache-tier/cell-01" for bundle in (served, asking)]
    assert paths[0].joinpath("ca.crt").read_text() == paths[1].joinpath("ca.crt").read_text()
    for path in paths:
        subprocess.run(["openssl", "verify", "-CAfile", str(path / "ca.crt"), str(path / "node.crt")], check=True, capture_output=True)

    state = store.load()
    firewall = render_firewall_script(state, state["nodes"]["fra-1"])
    assert '--ctorigdstport "18611:18618" --ctdir ORIGINAL -s "192.0.2.43" -j RETURN' in firewall
    assert '--ctorigdstport "18611:18618" --ctdir ORIGINAL -j DROP' in firewall
    assert not re.search(r'18611:18618.*192\.0\.2\.(10|61)"', firewall), "neither the control node nor the host itself"
    assert "18611" not in render_firewall_script(state, state["nodes"]["par-1"])


def test_the_control_plane_learns_the_regions(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    path = source_repo / "compose.prod.yml"
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    name = next(n for n, s in compose["services"].items() if "control" in s.get("profiles", []))
    environment = compose["services"][name].setdefault("environment", {})
    line = "${EDGE_CACHE_TIER_REGIONS:-}"
    if isinstance(environment, list):
        environment.append(f"EDGE_CACHE_TIER_REGIONS={line}")
    else:
        environment["EDGE_CACHE_TIER_REGIONS"] = line
    path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
    fleet(store)
    assert "EDGE_CACHE_TIER_REGIONS" not in files(render(store, source_repo, tmp_path, "control-1"))[".env.prod"]
    tier(store, "fra-1", "sin-2")
    assert re.search(r"EDGE_CACHE_TIER_REGIONS=[\"']?asia,eu", files(render(store, source_repo, tmp_path, "control-1"))[".env.prod"])


def test_a_drained_tier_host_leaves_the_list_and_keeps_the_authority(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    tier(store, "fra-1", "sin-1", "sin-2")
    authority = (render(store, source_repo, tmp_path, "par-1") / "secrets/cache-tier/cell-01/ca.crt").read_text()
    with store.locked():
        state = store.load()
        state["nodes"]["sin-1"]["enabled"] = False
        store._write(state)
    bundle = render(store, source_repo, tmp_path, "par-1")
    listed = json.loads((bundle / "generated/cache-tier/cell-01/tier.json").read_text(encoding="utf-8"))
    assert [n["name"] for n in listed["regions"]["asia"]] == ["sin-2"]
    assert (bundle / "secrets/cache-tier/cell-01/ca.crt").read_text() == authority
    assert cache_tier.status(store.load())["drained"] == ["sin-1"]

    # A host removed from the fleet is refused afterwards.
    with store.locked():
        state = store.remove_node(store.load(), "sin-1")
    assert cache_tier.named(state) == ["fra-1", "sin-2"]
    assert (render(store, source_repo, tmp_path, "par-1") / "secrets/cache-tier/cell-01/ca.crt").read_text() != authority


def test_refusals(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    state = store.load()
    with pytest.raises(ValidationError, match="not an edge host"):
        cache_tier.change(state, "control-1", True)
    with pytest.raises(ValidationError, match="Unknown node"):
        cache_tier.change(state, "nowhere", True)
    for broken in ({"hosts": ["control-1"]}, {"hosts": ["fra-1", "fra-1"]}, {"hosts": "fra-1"}, {"other": []}):
        with pytest.raises(ValidationError):
            store.validate({**state, "features": {**state["features"], "cache_tier": broken}}, require_secrets=False)
    crowded = {"nodes": {f"e{i}": {"name": f"e{i}", "role": "edge", "region": "eu"} for i in range(9)}, "features": {"cache_tier": {"hosts": [f"e{i}" for i in range(9)]}}}
    with pytest.raises(ValidationError, match="the most is 8"):
        cache_tier.validate(crowded)


def test_a_new_tier_host_restarts_nothing_on_the_others() -> None:
    assert impact._rule("generated/cache-tier/cell-01/tier.json")[3] == "file"
    assert impact._rule("secrets/cache-tier/cell-01/node.crt")[3] == "restart"


def test_both_caches_on_one_host(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    turn_on(store)
    tier(store, "sin-2")
    cell = yaml.safe_load((render(store, source_repo, tmp_path, "sin-2") / "compose.yml").read_text(encoding="utf-8"))["services"]["cell-01"]
    assert cell["environment"]["EDGE_PEER_CACHE"] == cell["environment"]["EDGE_CACHE_TIER"] == "true"
    state = store.load()
    firewall = render_firewall_script(state, state["nodes"]["sin-2"])
    assert '"18601"' in firewall and '"18611:18618"' in firewall
    assert subprocess.run(["sh", "-n"], input=firewall, text=True).returncode == 0


def test_the_command_records_the_change(store: FleetState, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    from cdnfoundry_fleet.cli import main

    fleet(store)
    command = ["--state-dir", str(store.state_dir), "cache-tier"]
    assert main([*command, "add", "fra-1"]) == 0
    capsys.readouterr()
    assert main([*command, "status"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["regions"]["eu"][0]["node"] == "fra-1" and shown["regions_without_tier"] == ["asia"]
    assert main([*command, "add", "control-1"]) != 0 and main([*command, "add"]) != 0
    assert main([*command, "remove", "fra-1"]) == 0
    assert not cache_tier.hosts(store.load())
