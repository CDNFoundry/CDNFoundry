"""The private network: path choice, tunnel addresses, peers, firewall, refusals, what is rendered, and the order of a change.

The hosts are simulated here. `tests/e2e/private_network.py` sets up real WireGuard interfaces.
"""
from __future__ import annotations

import base64
import json
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from test_application_nodes import app, compose, control, render
from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import application, database_cluster, network, topology
from cdnfoundry_fleet.common import ValidationError
from cdnfoundry_fleet.engine import FleetEngine
from cdnfoundry_fleet.ssh import Result, SshError, Target
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]


class Hosts:
    """What the SSH calls of the network would do on each host: which private address each holds, and what answers where."""

    def __init__(self) -> None:
        self.private: dict[str, list[tuple[str, str]]] = {}  # name -> [(address, site)]; hosts answer only within a site
        self.configs: dict[str, dict] = {}
        self.keys: dict[str, int] = {}
        self.serving: dict[tuple[str, str], str] = {}
        self.wireguard: dict[str, dict] = {}
        self.routes: dict[str, list[str]] = {}
        self.blocked: set[frozenset[str]] = set()  # pairs whose tunnel carries nothing
        self.log: list[tuple[str, str]] = []
        self.pending: dict[str, int] = {}
        self.previous: dict[str, int] = {}

    def key(self, name: str) -> str:
        return base64.b64encode(f"{name}:{self.keys[name]}".ljust(32, "=").encode()[:32]).decode()

    def facts(self, name: str) -> dict:
        addresses = [{"interface": "eth1", "kind": "", "address": a, "prefix": 24, "ours": False} for a, _ in self.private.get(name, [])]
        return {"addresses": addresses, "routes": self.routes.get(name, []), "wireguard": self.wireguard.get(name, {}), "udp_ports": [], "mtu": 1500}

    def run(self, target: Target, command: str, *, stdin: bytes | None = None, check: bool = False, timeout: int | None = None) -> Result:
        name = target.name
        words = shlex.split(command)
        if "host.py" not in command or words[0] == "umask":
            return Result(0, "", "")
        background = words[0] == "nohup"
        at = next(i for i, word in enumerate(words) if word.endswith("host.py"))
        action, rest = words[at + 1], words[at + 2:]
        self.log.append((name, action))
        if background:
            assert 0 < int(rest[1]) <= 65535, "a proof listener needs a real port"
            self.serving[(name, rest[0])] = rest[2]
            return Result(0, "", "")
        if action == "facts":
            return Result(0, json.dumps(self.facts(name)), "")
        if action == "key":
            if "--next" in rest:
                self.pending[name] = self.keys[name] + 1
                self.keys[name] += 1
                value = self.key(name)
                self.keys[name] -= 1
                return Result(0, value, "")
            self.keys.setdefault(name, 1)
            return Result(0, self.key(name), "")
        if action == "swap-key":
            if "--undo" in rest:
                self.keys[name] = self.previous[name]
            else:
                self.previous[name], self.keys[name] = self.keys[name], self.pending[name]
        if action == "apply":
            self.configs[name] = json.loads(stdin or b"{}")
        if action == "remove":
            self.configs.pop(name, None)
        if action == "status":
            config = self.configs.get(name)
            return Result(0, json.dumps({"configured": bool(config), "up": bool(config), "peers": {p["name"]: 5 for p in (config or {}).get("peers", [])}}), "")
        if action == "check" and not self.answers(name, rest):
            raise SshError(f"{name}: no answer")
        return Result(0, "", "")

    def answers(self, source: str, rest: list[str]) -> bool:
        source_address, address, _port, token = rest[:4]
        owners = [host for (host, served), value in self.serving.items() if served == address and value == token]
        if not owners:
            return False
        target = owners[-1]
        config = self.configs.get(source)
        if config and source_address == config["address4"]:
            return frozenset((source, target)) not in self.blocked and any(p["address4"] == address for p in config["peers"]) and target in self.configs
        sites = {s for a, s in self.private.get(source, []) if a == source_address}
        return any(a == address and s in sites for a, s in self.private.get(target, []))


def engine(store: FleetState, tmp_path: Path, hosts: Hosts) -> FleetEngine:
    value = FleetEngine(store.state_dir, ROOT, tmp_path / "bundles", transport=hosts, say=lambda _: None)
    value.targets = lambda state=None: {name: Target(name, "192.0.2.1") for name in (state or store.load())["nodes"]}  # type: ignore[method-assign]
    return value


def monitored(store: FleetState) -> None:
    state = store.load()
    state["features"]["monitoring"] = {"mode": "colocated", "host": None}
    store._write(state)


def three_sites(store: FleetState, hosts: Hosts) -> None:
    """A control node, a DNS node in its private network, and one elsewhere that happens to use the same private range."""
    add(store, node("control-1", "control", "203.0.113.10"))
    add(store, node("dns-1", "dns", "203.0.113.11"))
    add(store, node("dns-2", "dns", "203.0.113.12"))
    monitored(store)
    hosts.private = {"control-1": [("10.0.0.1", "singapore")], "dns-1": [("10.0.0.2", "singapore")], "dns-2": [("10.0.0.2", "frankfurt")]}


def test_the_network_is_off_until_a_plan_is_accepted(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    add(store, node("dns-1", "dns", "203.0.113.11"))
    monitored(store)
    state = store.load()
    assert not network.enabled(state) and network.pending(state) == []
    assert network.reach(state, "control-1", "dns-1") is None
    bundles = render(store, tmp_path)
    assert "CDNF-NET" not in (bundles / "control-1/firewall.sh").read_text() and "network/rules.sh" not in (bundles / "control-1/firewall.sh").read_text()
    assert "203.0.113.11:9100" in (bundles / "control-1/generated/prometheus-node-targets.yml").read_text()


def test_a_proven_pair_is_private_and_a_false_friend_in_the_same_range_gets_a_tunnel(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    three_sites(store, hosts)
    plan, _ = engine(store, tmp_path, hosts).network_ops().plan()
    assert plan.refusals == []
    assert plan.links["control-1|dns-1"]["path"] == "private"
    assert plan.links["control-1|dns-1"]["addresses"] == {"control-1": "10.0.0.1", "dns-1": "10.0.0.2"}
    far = plan.links["control-1|dns-2"]
    assert far["path"] == "tunnel" and far["family"] == 4
    assert far["addresses"] == {"control-1": plan.nodes["control-1"]["address4"], "dns-2": plan.nodes["dns-2"]["address4"]}
    assert "dns-1|dns-2" not in plan.links, "DNS nodes do not talk to each other: no full mesh"


def test_apply_installs_only_on_tunnel_nodes_and_keeps_the_addresses_for_a_nodes_life(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    three_sites(store, hosts)
    fleet = engine(store, tmp_path, hosts)
    fleet.network_ops().apply()
    state = store.load()
    assert set(hosts.configs) == {"control-1", "dns-2"}
    assert [p["name"] for p in hosts.configs["control-1"]["peers"]] == ["dns-2"]
    assert hosts.configs["control-1"]["peers"][0]["endpoint"] == f"203.0.113.12:{state['features']['network']['nodes']['dns-2']['port']}"
    first = {name: entry["address4"] for name, entry in state["features"]["network"]["nodes"].items()}
    assert first["control-1"].startswith("10.213.") and state["features"]["network"]["nodes"]["dns-2"]["address6"].startswith("fd4e:")
    assert not state["features"]["network"].get("incomplete")

    # A third node touches only its peers, and a removed node's address is not given out again.
    add(store, node("dns-3", "dns", "203.0.113.13"))
    assert network.pending(store.load()) == ["control-1|dns-3 has no path yet"]
    hosts.log.clear()
    fleet.sync_network()
    assert not [1 for name, action in hosts.log if name == "dns-1" and action == "apply"]
    assert {p["name"] for p in hosts.configs["control-1"]["peers"]} == {"dns-2", "dns-3"}
    third = store.load()["features"]["network"]["nodes"]["dns-3"]["address4"]
    assert third not in first.values()
    with store.locked():
        store.remove_node(store.load(), "dns-3")
    fleet.sync_network()
    assert [p["name"] for p in hosts.configs["control-1"]["peers"]] == ["dns-2"]
    add(store, node("dns-4", "dns", "203.0.113.14"))
    fleet.sync_network()
    assert store.load()["features"]["network"]["nodes"]["dns-4"]["address4"] not in {third, *first.values()}


def test_a_tunnel_that_carries_nothing_changes_nothing(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    three_sites(store, hosts)
    hosts.blocked = {frozenset(("control-1", "dns-2"))}
    with pytest.raises(ValidationError, match="does not carry traffic"):
        engine(store, tmp_path, hosts).network_ops().apply()
    assert not network.enabled(store.load())
    assert hosts.configs == {}


def test_rollback_returns_to_the_earlier_configuration_and_disable_removes_it(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    three_sites(store, hosts)
    ops = engine(store, tmp_path, hosts).network_ops()
    ops.apply()
    ops.rollback()
    assert not network.enabled(store.load()) and hosts.configs == {}
    ops.apply()
    assert ops.disable() == {"status": "disabled"}
    assert not network.enabled(store.load()) and hosts.configs == {}


def test_rotation_gives_new_keys_and_a_failure_keeps_the_old_one(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    three_sites(store, hosts)
    ops = engine(store, tmp_path, hosts).network_ops()
    ops.apply()
    before = store.load()["features"]["network"]["nodes"]["dns-2"]["public_key"]
    ops.rotate(["dns-2"])
    after = store.load()["features"]["network"]["nodes"]["dns-2"]["public_key"]
    assert after != before and hosts.configs["control-1"]["peers"][0]["key"] == after
    hosts.blocked = {frozenset(("control-1", "dns-2"))}
    with pytest.raises(ValidationError, match="new key"):
        ops.rotate(["dns-2"])
    assert store.load()["features"]["network"]["nodes"]["dns-2"]["public_key"] == after
    assert hosts.configs["control-1"]["peers"][0]["key"] == after and hosts.key("dns-2") == after


def test_status_reports_a_stale_handshake_and_the_review_shows_it(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    three_sites(store, hosts)
    ops = engine(store, tmp_path, hosts).network_ops()
    ops.apply()
    healthy = ops.status()
    assert [link["problem"] for link in healthy["links"]] == ["", ""]
    assert {link["path"] for link in healthy["links"]} == {"private", "tunnel"}
    hosts.configs.pop("dns-2")
    broken = ops.status()
    assert "tunnel interface is down" in next(link["problem"] for link in broken["links"] if link["path"] == "tunnel")
    findings = topology.review(store.load(), links=broken)["findings"]
    assert [f["nodes"] for f in findings if f["rule"] == "private-link-down"] == [["control-1", "dns-2"]]


def test_refusals(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    three_sites(store, hosts)
    hosts.routes = {"dns-2": ["10.213.4.0/24"]}
    ops = engine(store, tmp_path, hosts).network_ops()
    assert "dns-2 already uses 10.213.4.0/24" in ops.plan()[0].refusals[0]
    assert ops.plan(range4="10.99.0.0/16")[0].refusals == []
    with pytest.raises(ValidationError, match="private range"):
        ops.plan(range4="203.0.113.0/24")
    state = store.load()
    for name, address in (("control-1", "10.9.0.1"), ("dns-2", "10.9.0.2")):
        state["nodes"][name]["public_ipv4"] = address
    state["features"]["network"] = {"enabled": True}
    refused = network.choose(state, {name: hosts.facts(name) for name in state["nodes"]}, {})
    assert any("neither has a public address" in r for r in refused.refusals)


def test_a_host_behind_one_side_dials_the_public_one_and_ipv6_endpoints_are_used(store) -> None:  # noqa: F811
    add(store, node("control-1", "control", "203.0.113.10"))
    add(store, node("dns-1", "dns", "10.9.0.2"))
    monitored(store)
    state = store.load()
    state["features"]["network"] = {"enabled": True}
    plan = network.choose(state, {name: {"mtu": 1450} for name in state["nodes"]}, {})
    assert plan.refusals == [] and plan.nodes["dns-1"]["mtu"] == 1370
    keys = {name: {**entry, "public_key": name} for name, entry in plan.nodes.items()}
    assert network.peers_of(state, plan.links, keys, "control-1")[0]["endpoint"] is None, "the control node learns it when dns-1 dials"
    assert network.peers_of(state, plan.links, keys, "dns-1")[0]["endpoint"].startswith("203.0.113.10:")
    state["nodes"]["control-1"].update(public_ipv4="10.9.0.1", public_ipv6="2001:db8::10")
    state["nodes"]["dns-1"]["public_ipv6"] = "2001:db8::11"
    plan = network.choose(state, {name: {"mtu": 1500} for name in state["nodes"]}, {})
    keys = {name: {**entry, "public_key": name} for name, entry in plan.nodes.items()}
    assert plan.links["control-1|dns-1"]["family"] == 6
    assert network.peers_of(state, plan.links, keys, "dns-1")[0]["endpoint"].startswith("[2001:db8::10]:")


def test_an_existing_hand_made_tunnel_is_not_touched_and_its_addresses_count_as_entered(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    add(store, node("control-1", "control", "203.0.113.10"))
    add(store, node("dns-1", "dns", "203.0.113.11"))
    monitored(store)
    hosts.wireguard = {"control-1": {"cdnf0": {"port": 51830, "ours": False}}}
    plan, _ = engine(store, tmp_path, hosts).network_ops().plan()
    assert plan.nodes["control-1"]["interface"] == "cdnf1" and plan.nodes["control-1"]["port"] == 51832
    state = store.load()
    state["features"]["network"] = {"enabled": True}
    by_hand = network.choose(state, {n: hosts.facts(n) for n in state["nodes"]}, {"control-1|dns-1": ("10.77.0.1", "10.77.0.2", True)})
    assert by_hand.links["control-1|dns-1"]["path"] == "entered"


def test_the_tunnel_filter_admits_each_peer_only_to_its_ports(store) -> None:  # noqa: F811
    peers = [{"name": "dns-1", "address4": "10.213.0.2", "address6": "fd4e::2", "sources": ["203.0.113.11", "2001:db8::11"], "accept": [(9100, "tcp")]}]
    script = network.rules_script("cdnf0", 51830, 51831, "10.213.0.1", "fd4e::1", peers)
    assert subprocess.run(["sh", "-n"], input=script, text=True, check=False).returncode == 0
    v4 = script[: script.index("apply ip6tables")]
    assert "-i cdnf0 -s 10.213.0.2 -p tcp --dport 9100 -j ACCEPT" in v4
    assert "--ctorigdstport 9100 --ctorigdst 10.213.0.1" in v4
    assert "--dport 5432" not in script and "--dport 22 " not in script
    assert v4.index("-i cdnf0 -j DROP") > v4.index("--dport 9100")
    assert "-p udp --dport 51830 -s 203.0.113.11 -j ACCEPT" in v4 and "-p udp --dport 51830 -j DROP" in v4
    assert "-d 10.213.0.1 -j DROP" in v4, "the tunnel address answers on no other interface"
    assert "2001:db8::11" in script and "-s 2001:db8::11" not in v4


def test_application_nodes_need_no_entered_address_once_the_network_is_on(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    add(store, control("10.20.0.1"))
    fleet = engine(store, tmp_path, hosts)
    with pytest.raises(ValidationError, match="no private address"):
        add(store, {**node("app-9", "application", "192.0.2.49")})
    hosts.private = {"control-1": [("10.20.0.1", "a")], "app-1": [("10.20.0.11", "a")]}
    state = store.load()
    state["features"]["network"] = {"enabled": True}
    store._write(state)
    add(store, app("app-1", 1, private_address=None))
    add(store, {**node("app-2", "application", "203.0.113.42")})
    fleet.sync_network()
    state = store.load()
    links = state["features"]["network"]["links"]
    assert links["app-1|control-1"]["path"] == "private" and links["app-2|control-1"]["path"] == "tunnel"
    tunnel = links["app-2|control-1"]["addresses"]["control-1"]
    bundles = render(store, tmp_path)
    ports = compose(bundles, "control-1")["application-listeners"]["ports"]
    assert any(p.startswith("10.20.0.1:5432:") for p in ports) and any(p.startswith(f"{tunnel}:5432:") for p in ports)
    assert f"control-db={tunnel}" in compose(bundles, "app-2")["core"]["extra_hosts"]
    assert "control-db=10.20.0.1" in compose(bundles, "app-1")["core"]["extra_hosts"]
    assert env_values(bundles / "app-2/.env.prod")["CONTROL_BIND"] == f"{links['app-2|control-1']['addresses']['app-2']}:{application.WEB_PORT}"
    assert "network/rules.sh" in (bundles / "control-1/firewall.sh").read_text()
    with pytest.raises(ValidationError, match="only the private network gives: app-1, app-2"):
        fleet.network_ops().disable()


def test_a_cluster_whose_members_cannot_all_use_one_private_network_uses_the_tunnel(store) -> None:  # noqa: F811
    add(store, node("control-1", "control", "203.0.113.10"))
    for name, kind, last in (("db-1", "standby", 21), ("db-2", "witness", 22)):
        add(store, {**node(name, "database", f"203.0.113.{last}"), "database_member": kind, "private_address": f"10.0.0.{last}"})
    state = store.load()
    state["features"]["network"] = {"enabled": True}
    facts = {name: {"mtu": 1500} for name in state["nodes"]}
    state["nodes"]["control-1"]["private_address"] = "10.0.0.10"
    plan = network.choose(state, facts, {})
    assert {link["path"] for link in plan.links.values()} == {"entered"}
    state["nodes"]["control-1"].pop("private_address")
    plan = network.choose(state, facts, {"control-1|db-1": ("10.0.0.10", "10.0.0.21", False)})
    assert {link["path"] for name, link in plan.links.items() if "database" in link["groups"]} == {"tunnel"}
    state["features"]["network"] = {"enabled": True, "links": plan.links, "nodes": plan.nodes, "next_index": plan.next_index}
    member = database_cluster.address(state, state["nodes"]["db-1"])
    assert member == plan.nodes["db-1"]["address4"] and database_cluster.refusal(state) is None


def test_the_private_key_is_nowhere_in_fleets_files(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    three_sites(store, hosts)
    engine(store, tmp_path, hosts).network_ops().apply()
    for path in store.state_dir.rglob("*"):
        if path.is_file():
            assert "PrivateKey" not in path.read_text(errors="replace"), path
    assert "private" not in json.dumps(store.load()["features"]["network"]["nodes"])


def test_monitoring_members_need_no_entered_address_once_the_network_is_on(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    for name, role, last, region in (("control-1", "control", 10, "global"), ("obs-1", "observability", 20, "global"),
                                     ("hub-eu", "hub", 30, "eu"), ("obs-eu", "observability", 31, "eu"), ("edge-eu", "edge", 40, "eu")):
        add(store, {**node(name, role, f"203.0.113.{last}"), "region": region, "location": region})
    store.configure_feature(store.load(), "monitoring", {"mode": "colocated"})
    with pytest.raises(ValidationError, match="no private address"):
        store.configure_feature(store.load(), "monitoring_cluster", {"alertmanager": ["obs-1"]})
    state = store.load()
    state["features"]["network"] = {"enabled": True}
    store._write(state)
    store.configure_feature(store.load(), "monitoring_cluster", {"alertmanager": ["obs-1"], "regions": {"eu": ["hub-eu", "obs-eu"]}})
    fleet = engine(store, tmp_path, hosts)
    fleet.sync_network()
    state = store.load()
    links = state["features"]["network"]["links"]
    # The pair of the region scrapes its hosts; the central Prometheus does not.
    assert "edge-eu|hub-eu" in links and "edge-eu|obs-eu" in links
    assert not [a for a, _ in network.wanted(state)["control-1|edge-eu"].accepts["edge-eu"] if a == 9100]
    member = network.group_address(state, "obs-1", "monitoring")
    bundles = render(store, tmp_path)
    assert f"--cluster.advertise-address={member}:9094" in (bundles / "obs-1/generated/monitoring/alertmanager-start.sh").read_text()
    pair = network.reach(state, "obs-eu", "edge-eu")
    assert f"{pair}:9100" in (bundles / "obs-eu/generated/prometheus-node-targets.yml").read_text()


def data_pair(store: FleetState, tmp_path: Path, hosts: Hosts) -> FleetEngine:  # noqa: F811
    """A control node with a DNS node and an application node in one private network."""
    add(store, control("10.20.0.1"))
    add(store, node("dns-1", "dns", "203.0.113.11"))
    add(store, app("app-1", 1))
    monitored(store)
    hosts.private = {"control-1": [("10.20.0.1", "a")], "dns-1": [("10.20.0.2", "a")], "app-1": [("10.20.0.11", "a")]}
    return engine(store, tmp_path, hosts)


def unencrypted_findings(store: FleetState) -> list[list[str]]:
    return [f["nodes"] for f in topology.review(store.load())["findings"] if f["rule"] == "unencrypted-data-path"]


def test_a_network_set_up_for_the_first_time_encrypts_data_and_leaves_other_pairs_private(store, tmp_path) -> None:  # noqa: F811
    fleet = data_pair(store, tmp_path, Hosts())
    assert unencrypted_findings(store) == [["app-1", "control-1"]], "without the network the review names the pair"
    fleet.network_ops().apply(redeploy=False)
    section = store.load()["features"]["network"]
    assert section["encrypt"] is True
    data, metrics = section["links"]["app-1|control-1"], section["links"]["control-1|dns-1"]
    assert (data["path"], data["encrypted"]) == ("tunnel", True), "the entered address is not used for database traffic"
    assert metrics["path"] == "private" and "encrypted" not in metrics
    assert unencrypted_findings(store) == []
    assert f"control-db={data['addresses']['control-1']}" in compose(render(store, tmp_path), "app-1")["core"]["extra_hosts"]


def test_a_running_network_keeps_its_paths_until_the_operator_chooses_and_can_go_back(store, tmp_path) -> None:  # noqa: F811
    fleet = data_pair(store, tmp_path, Hosts())
    state = store.load()
    state["features"]["network"] = {"enabled": True}
    store._write(state)
    ops = fleet.network_ops()

    def path() -> str:
        return store.load()["features"]["network"]["links"]["app-1|control-1"]["path"]

    ops.apply(redeploy=False)
    assert path() == "entered" and "encrypt" not in store.load()["features"]["network"]
    assert unencrypted_findings(store) == [["app-1", "control-1"]]
    assert any(line.endswith(", not encrypted") for line in ops.plan()[0].describe())
    ops.apply(encrypt=True, redeploy=False)
    assert path() == "tunnel"
    ops.apply(redeploy=False)
    assert path() == "tunnel", "a later change keeps the choice"
    ops.apply(encrypt=False, redeploy=False)
    assert path() == "entered"
    review = topology.review(store.load())
    assert unencrypted_findings(store) == [] and any(s["rule"] == "unencrypted-data-path" for s in review["skipped"])
    ops.rollback()
    assert path() == "tunnel" and store.load()["features"]["network"]["encrypt"] is True


def test_a_hand_made_tunnel_already_encrypts_the_data(store, tmp_path) -> None:  # noqa: F811
    hosts = Hosts()
    fleet = data_pair(store, tmp_path, hosts)
    plain = hosts.facts
    hosts.facts = lambda name: {**plain(name), "addresses": [{**a, "interface": "wg0", "kind": "wireguard"} for a in plain(name)["addresses"]]}
    plan, _ = fleet.network_ops().plan()
    assert (plan.links["app-1|control-1"]["path"], plan.links["app-1|control-1"]["encrypted"]) == ("entered", True)


def test_a_running_standby_and_a_running_cluster_keep_the_addresses_they_know_each_other_by(store) -> None:  # noqa: F811
    add(store, node("control-1", "control", "203.0.113.10"))
    for name, kind, last in (("db-1", "standby", 21), ("db-2", "witness", 22)):
        add(store, {**node(name, "database", f"203.0.113.{last}"), "database_member": kind, "private_address": f"10.0.0.{last}"})
    state = store.load()
    state["nodes"]["control-1"]["private_address"] = "10.0.0.10"
    facts = {name: {"mtu": 1500} for name in state["nodes"]}

    def paths(**section) -> tuple[set[str], network.Plan]:
        state["features"]["network"] = {"enabled": True, **section}
        plan = network.choose(state, facts, {})
        assert plan.refusals == []
        return {link["path"] for link in plan.links.values() if "database" in link["groups"]}, plan

    state["features"]["database_cluster"] = {"active": True}
    found, plan = paths(encrypt=True)
    assert found == {"entered"} and "Turn failover off" in plan.notes[0]
    state["features"]["database_cluster"] = {}
    found, plan = paths(encrypt=True)
    assert found == {"tunnel"} and plan.notes == []
    # Formed on the tunnel, the cluster stays there when encryption is turned off: its members know each other by those addresses.
    state["features"]["database_cluster"] = {"active": True}
    assert paths(encrypt=False, links=plan.links, nodes=plan.nodes, next_index=plan.next_index)[0] == {"tunnel"}

    state["features"]["database_cluster"] = {}
    for name in ("db-1", "db-2"):
        del state["nodes"][name]
    state["nodes"]["control-2"] = {**state["nodes"]["control-1"], "name": "control-2", "public_ipv4": "203.0.113.20"}
    facts["control-2"] = {"mtu": 1500}
    for addresses, expected in ((("10.0.0.10", "10.0.0.20"), "entered"), (("10.213.0.1", "10.213.0.2"), "tunnel")):
        state["ha"] = {"mode": "two-node", "active": "control-1", "standby": "control-2",
                       "replication_address": dict(zip(("control-1", "control-2"), addresses))}
        for encrypt in (True, False):
            state["features"]["network"] = {"enabled": True, "encrypt": encrypt}
            plan = network.choose(state, facts, {"control-1|control-2": ("10.0.0.10", "10.0.0.20", False)})
            assert plan.links["control-1|control-2"]["path"] == expected
            assert bool(plan.notes) == (encrypt and expected == "entered")


def test_a_new_proof_listener_replaces_the_one_an_earlier_attempt_left(tmp_path) -> None:
    """A tunnel is tried over one IP version and then the other, and one host serves several pairs on the same address and port."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = str(probe.getsockname()[1])
    host = [sys.executable, str(ROOT / "scripts/cdnfoundry_fleet/network_host.py")]
    environment = {**os.environ, "CDNF_NETWORK_DIR": str(tmp_path)}
    listeners = []
    try:
        for token in ("left-over", "wanted"):
            listeners.append(subprocess.Popen([*host, "serve", "127.0.0.1", port, token, "20"], stdout=subprocess.PIPE, text=True, env=environment))
            assert listeners[-1].stdout.readline() == "listening\n"
        checked = subprocess.run([*host, "check", "127.0.0.1", "127.0.0.1", port, "wanted", "6"], capture_output=True, text=True, check=False, env=environment)
        assert checked.returncode == 0, checked.stderr
        assert listeners[0].wait(5) != 0 and listeners[1].wait(5) == 0
    finally:
        for process in listeners:
            process.kill()
