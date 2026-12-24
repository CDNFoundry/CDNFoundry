"""One cache per PoP on the private network: the network joins the hosts of a PoP, and no address is entered.

The hosts are simulated here, as in `test_network.py`.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from test_fleet import add, node, source_repo, store  # noqa: F401  (fixtures)
from test_network import Hosts, engine
from test_peer_cache import change, files, fleet, render, turn_on, with_cells

from cdnfoundry_fleet import network, peer_cache
from cdnfoundry_fleet.common import ValidationError
from cdnfoundry_fleet.network_ops import NetworkOps
from cdnfoundry_fleet.state import FleetState

PORTS = {(port, "tcp") for port in range(18601, 18609)}


def network_on(store: FleetState, tmp_path: Path, hosts: Hosts) -> None:  # noqa: F811
    engine(store, tmp_path, hosts).network_ops().apply(redeploy=False)


def lan(hosts: Hosts, names: tuple[str, ...], pattern: str = "10.5.0.{}", site: str = "sin") -> None:
    for index, name in enumerate(names, 1):
        hosts.private[name] = [(pattern.format(index), site)]


def enable(store: FleetState, pop: str = "sin", on: bool = True) -> None:  # noqa: F811
    change(store, lambda s: peer_cache.set_enabled(s, pop, on))


def peers(bundle: Path) -> dict[str, list[str]]:
    listed = json.loads((bundle / "secrets/peer-cache/cell-01/peers.json").read_text(encoding="utf-8"))
    assert all(1 <= len(m["addresses"]) <= 2 for m in listed["members"]), "a cell refuses more"
    return {m["name"]: m["addresses"] for m in listed["members"]}


def peer_links(store: FleetState) -> set[str]:  # noqa: F811
    return {name for name, link in network.section(store.load()).get("links", {}).items() if "peer-cache" in link["groups"]}


def test_every_pair_of_an_enabled_pop_is_wanted_and_no_other(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    add(store, {**node("fra-2", "dns-edge", "192.0.2.62"), "pop": "fra"})
    add(store, {**node("ams-1", "edge", "192.0.2.71"), "pop": "ams"})
    change(store, lambda s: {**s, "features": {**s["features"], "network": {"enabled": True}}})
    assert not [w for w in network.wanted(store.load()).values() if "peer-cache" in w.groups]

    enable(store)
    wants = {name: want for name, want in network.wanted(store.load()).items() if "peer-cache" in want.groups}
    assert set(wants) == {"sin-1|sin-2", "sin-1|sin-3", "sin-2|sin-3"}
    assert wants["sin-1|sin-2"].accepts == {"sin-1": PORTS, "sin-2": PORTS}
    enable(store, "fra")
    assert {n for n, w in network.wanted(store.load()).items() if "peer-cache" in w.groups} == {*wants, "fra-1|fra-2"}
    with pytest.raises(ValidationError, match="at least two"):
        enable(store, "ams")


def test_no_address_is_entered_and_the_bundles_follow_hosts_and_pops(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    hosts = Hosts()
    lan(hosts, ("sin-1", "sin-2", "sin-3", "sin-4"))
    network_on(store, tmp_path, hosts)

    enable(store)
    assert "EDGE_PEER_CACHE" not in (render(store, source_repo, tmp_path, "sin-1") / "compose.yml").read_text(encoding="utf-8")
    assert "no path" in peer_cache.status(store.load())[1]["problems"][0]
    engine(store, tmp_path, hosts).sync_network()
    bundle = render(store, source_repo, tmp_path, "sin-1")
    assert peers(bundle) == {"sin-1": ["10.5.0.1"], "sin-2": ["10.5.0.2"], "sin-3": ["10.5.0.3"]}
    cell = yaml.safe_load((bundle / "compose.yml").read_text(encoding="utf-8"))["services"]["cell-01"]
    assert [p for p in cell["ports"] if p.endswith(":8445/tcp")] == ["10.5.0.1:18601:8445/tcp"]
    firewall = (bundle / "firewall.sh").read_text(encoding="utf-8")
    assert '--ctorigdstport "18601" --ctdir ORIGINAL -s "10.5.0.2" -j RETURN' in firewall
    assert '--ctorigdstport "18601" --ctdir ORIGINAL -j DROP' in firewall

    # A host joins the PoP.
    add(store, {**node("sin-4", "edge", "192.0.2.44"), "pop": "sin"})
    engine(store, tmp_path, hosts).sync_network()
    assert "10.5.0.4" in peers(render(store, source_repo, tmp_path, "sin-1"))["sin-4"]

    # One moves to another PoP, and one is removed: neither is listed or admitted any more.
    change(store, lambda s: {**s, "nodes": {**s["nodes"], "sin-4": {**s["nodes"]["sin-4"], "pop": "fra"}}})
    with store.locked():
        store.remove_node(store.load(), "sin-3")
    engine(store, tmp_path, hosts).sync_network()
    assert peer_links(store) == {"sin-1|sin-2"}
    bundle = render(store, source_repo, tmp_path, "sin-1")
    assert set(peers(bundle)) == {"sin-1", "sin-2"}
    firewall = (bundle / "firewall.sh").read_text(encoding="utf-8")
    assert "10.5.0.3" not in firewall and "10.5.0.4" not in firewall

    # Off again: no path, no port, and the bundle as it was before the cache.
    enable(store, on=False)
    engine(store, tmp_path, hosts).sync_network()
    assert not peer_links(store)
    off = files(render(store, source_repo, tmp_path, "sin-1"))
    assert "EDGE_PEER" not in off["compose.yml"] and "8445" not in off["compose.yml"] and "1860" not in off["firewall.sh"]
    assert not any(path.startswith("secrets/peer-cache") for path in off)


@pytest.mark.parametrize("shared", [True, False], ids=["private-ipv6", "tunnel"])
def test_hosts_joined_over_ipv6_only_or_through_the_tunnel(store: FleetState, source_repo: Path, tmp_path: Path, shared: bool) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    hosts = Hosts()
    if shared:
        lan(hosts, ("sin-1", "sin-2", "sin-3"), "fd00:5::{}")
    enable_network_first = {"enabled": True}
    change(store, lambda s: {**s, "features": {**s["features"], "network": enable_network_first}})
    enable(store)
    network_on(store, tmp_path, hosts)
    bundle = render(store, source_repo, tmp_path, "sin-1")
    firewall = (bundle / "firewall.sh").read_text(encoding="utf-8")
    if shared:
        assert peers(bundle)["sin-2"] == ["fd00:5::2"]
        assert 'ip6tables' in firewall and '--ctorigdstport "18601" --ctdir ORIGINAL -s "fd00:5::2" -j RETURN' in firewall
        return
    assert peers(bundle)["sin-2"][0].startswith("10.213.")
    config = hosts.configs["sin-1"]
    other = next(p for p in config["peers"] if p["name"] == "sin-2")
    assert set(map(tuple, other["accept"])) == PORTS and '--ctorigdstport 18601' in config["rules"]


def test_an_entered_address_wins_and_an_upgrade_changes_nothing(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    turn_on(store)
    hosts = Hosts()
    lan(hosts, ("sin-1", "sin-2", "sin-3"))
    before = {name: files(render(store, source_repo, tmp_path, name)) for name in ("sin-1", "sin-2", "fra-1")}
    network_on(store, tmp_path, hosts)
    assert not peer_links(store) and not network.pending(store.load()) and not hosts.configs
    # The network adds its own tunnel line to every firewall; nothing else differs.
    tunnel = "\n# The private network tunnel.\nif [ -f /etc/cdnfoundry/network/rules.sh ]; then sh /etc/cdnfoundry/network/rules.sh; fi"
    for name, bundle in before.items():
        after = files(render(store, source_repo, tmp_path, name))
        assert {path: content.replace(tunnel, "") for path, content in after.items()} == bundle


def test_a_new_host_without_an_address_joins_hosts_with_entered_ones(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    turn_on(store)
    hosts = Hosts()
    lan(hosts, ("sin-1", "sin-2", "sin-3", "sin-4"))
    for index in (1, 2, 3):
        hosts.private[f"sin-{index}"] = [(f"10.1.0.{index}", "sin")]
    network_on(store, tmp_path, hosts)
    add(store, {**node("sin-4", "edge", "192.0.2.44"), "pop": "sin"})
    engine(store, tmp_path, hosts).sync_network()
    assert peer_links(store) == {"sin-1|sin-4", "sin-2|sin-4", "sin-3|sin-4"}
    listed = peers(render(store, source_repo, tmp_path, "sin-4"))
    assert listed["sin-1"] == ["10.1.0.1", "fd00:1::1"], "the entered addresses are used as they are"
    assert listed["sin-4"] == ["10.5.0.4"]
    old = render(store, source_repo, tmp_path, "sin-1")
    assert peers(old)["sin-4"] == ["10.5.0.4"] and peers(old)["sin-2"] == ["10.1.0.2", "fd00:1::2"]


def test_an_entered_address_that_does_not_answer_keeps_the_network_one_behind_it(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    fleet(store)
    turn_on(store)
    hosts = Hosts()
    network_on(store, tmp_path, hosts)
    add(store, {**node("sin-4", "edge", "192.0.2.44"), "pop": "sin"})
    engine(store, tmp_path, hosts).sync_network()
    listed = peers(render(store, source_repo, tmp_path, "sin-4"))["sin-1"]
    assert listed[0] == "10.1.0.1" and listed[1].startswith("10.213.")


def test_the_network_stays_while_a_shared_cache_needs_it(store: FleetState, tmp_path: Path) -> None:  # noqa: F811
    fleet(store)
    hosts = Hosts()
    lan(hosts, ("sin-1", "sin-2", "sin-3"))
    change(store, lambda s: {**s, "features": {**s["features"], "network": {"enabled": True}}})
    enable(store)
    network_on(store, tmp_path, hosts)
    with pytest.raises(ValidationError, match="shared cache of PoP sin"):
        NetworkOps(engine(store, tmp_path, hosts)).disable()
    enable(store, on=False)
    engine(store, tmp_path, hosts).sync_network()
    assert NetworkOps(engine(store, tmp_path, hosts)).disable() == {"status": "disabled"}
