"""Host network mode of edge hosts: rendering, refusals, the staged switch, the return path and the checks around it."""
from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from test_bundle_compose import images
from test_fleet import add, node, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import host_network as hn, topology
from cdnfoundry_fleet.common import FleetError, RenderError, ValidationError
from cdnfoundry_fleet.firewall import render_firewall_script
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]
REAL = yaml.safe_load((ROOT / "compose.prod.yml").read_text(encoding="utf-8"))
STORE_ON = {"EDGE_RUNTIME_STORE": "true"}


def fleet(store: FleetState, extra: dict[str, str] | None = None) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("pop-2", "edge", "192.0.2.42"))
    pop = node("pop-1", "edge", "192.0.2.41")
    add(store, {**pop, "public_ipv6": "2001:db8::41", "extra_env": {**pop.get("extra_env", {}), **(STORE_ON if extra is None else extra)}})


def put(store: FleetState, stage: str | None) -> None:  # noqa: F811
    with store.locked():
        state = store.load()
        state["features"]["host_network"] = {"hosts": {"pop-1": {"stage": stage}} if stage else {}}
        store._write(state)


def test_the_cell_ports_match_the_compose_file() -> None:
    for number, cell in enumerate(hn.CELLS):
        assert REAL["services"][cell]["ports"] == [f"127.0.0.1:{hn.HTTP_PORT + number}:8081", f"127.0.0.1:{hn.HTTPS_PORT + number}:8444",
                                                   f"127.0.0.1:{hn.STATUS_PORT + number}:9080"]


def test_a_host_without_a_stage_is_untouched_and_each_stage_rewrites_the_cells() -> None:
    base = {"services": {**{cell: {**REAL["services"][cell]} for cell in hn.CELLS}, "edge-agent": REAL["services"]["edge-agent"], "vector": REAL["services"]["vector"]}}
    state = {"features": {}}
    pop = {"name": "pop-1", "role": "edge", "extra_env": STORE_ON}
    untouched = yaml.safe_load(yaml.safe_dump(base))
    hn.apply_compose(state, pop, base, untouched)
    assert untouched == yaml.safe_load(yaml.safe_dump(base))

    for stage, switched in (("prepared", "false"), ("active", "true")):
        compose = yaml.safe_load(yaml.safe_dump(base))
        hn.apply_compose({"features": {"host_network": {"hosts": {"pop-1": {"stage": stage}}}}}, pop, base, compose)
        services = compose["services"]
        for number, cell in enumerate(hn.CELLS):
            service = services[cell]
            assert service["network_mode"] == "host" and not {"networks", "ports", "sysctls"} & set(service)
            assert service["entrypoint"] == [hn.START_SCRIPT] and service["command"][0].endswith("openresty")
            assert "NET_BIND_SERVICE" in service["cap_add"] and service["read_only"] and service["cap_drop"] == ["ALL"]
            assert service["environment"]["EDGE_LOOPBACK_HTTPS_PORT"] == str(hn.HTTPS_PORT + number)
            assert service["environment"]["EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS"] == "127.0.0.1/32"
            assert service["environment"]["EDGE_TELEMETRY_HOST"] == "172.29.250.254"
            assert f"{hn.SOCKET_VOLUME}:{hn.SOCKET_DIR}" in service["volumes"]
        assert services["edge-agent"]["environment"]["EDGE_HOST_NETWORK"] == switched
        assert services["vector"]["networks"]["edge"] == {"ipv4_address": "172.29.250.254"}
        assert hn.SOCKET_VOLUME in compose["volumes"]


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is required")
def test_docker_compose_accepts_the_bundle_and_a_host_without_the_store_is_refused(tmp_path: Path) -> None:
    store = FleetState(tmp_path / "state")  # noqa: F811
    state = store.init({"operator_domain": "ops.example.test", "platform_domain": "cdn.example.test", "release": "v2.0.0", "acme_email": "acme@example.test"})
    for name, role, address, extra in (("control-1", "control", "93.184.216.10", {}), ("pop-1", "dns-edge", "93.184.216.12", STORE_ON)):
        state = store.add_node(state, {"name": name, "role": role, "public_ipv4": address, "extra_env": {**images(), **extra}})
    store.configure_feature(state, "monitoring", {"mode": "colocated"})
    out = tmp_path / "bundles"
    Renderer(ROOT, store, out).render(store.load())
    off = (out / "pop-1/compose.yml").read_text(encoding="utf-8")
    assert hn.SOCKET_VOLUME not in off and "cdnfoundry-edge-host-network" not in off

    put(store, "active")
    Renderer(ROOT, store, out).render(store.load())
    done = subprocess.run(["docker", "compose", "--env-file", ".env.prod", "--profile", "*", "config", "--quiet"], cwd=out / "pop-1",
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr[-400:]
    assert "connlimit" in (out / "pop-1/firewall.sh").read_text(encoding="utf-8")

    with store.locked():
        state = store.load()
        del state["nodes"]["pop-1"]["extra_env"]["EDGE_RUNTIME_STORE"]
        store._write(state)
    with pytest.raises(RenderError, match="needs the runtime store"):
        Renderer(ROOT, store, out).render(store.load())


def test_the_state_accepts_only_known_stages() -> None:
    hn.validate({})
    for section in ({"hosts": {"pop-1": {}}}, {"hosts": {"pop-1": {"stage": "on"}}}, {"other": 1}):
        with pytest.raises(ValidationError):
            hn.validate({"host_network": section})


def test_the_firewall_limits_each_source_only_on_a_host_network_host(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    state = store.load()
    pop = {**state["nodes"]["pop-1"], "name": "pop-1"}
    assert "connlimit" not in render_firewall_script(state, pop)
    put(store, "active")
    script = render_firewall_script(store.load(), pop)
    assert "--connlimit-above 256" in script and "mask=64" in script
    assert script.index("-i lo -j RETURN") < script.index("connlimit-above")


def test_the_topology_review_flags_a_host_without_the_store(store: FleetState) -> None:  # noqa: F811
    fleet(store, extra={})
    assert not [f for f in topology.review(store.load())["findings"] if f["rule"] == "host-network-store"]
    put(store, "active")
    assert [f["nodes"] for f in topology.review(store.load())["findings"] if f["rule"] == "host-network-store"] == [["pop-1"]]


@dataclass
class Host:
    """A PoP as Fleet sees it: what the gateway and the cells report follows the deployed stage."""
    store: FleetState
    relayed: int = 4
    fail: set[str] = field(default_factory=set)  # stages whose deployment fails
    stuck: bool = False  # the agent publishes nothing, so the gateway and cells never change
    pending: list[Any] = field(default_factory=list)
    stage: str | None = None
    applied: list[str | None] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    holding: bool = False

    def say(self, message: str) -> None:
        pass

    def state(self) -> dict[str, Any]:
        return self.store.load()

    def installed(self) -> set[str]:
        return {"control-1", "pop-1"}

    def release_manifest(self) -> dict[str, Any]:
        return {"release": "v9.0.0"}

    def held_rollout(self) -> None:
        return None

    def config_plan(self) -> tuple[Any, dict[str, Any]]:
        return SimpleNamespace(steps=self.pending), {}

    def apply_config(self) -> Any:
        stage = hn.hosts(self.state()).get("pop-1", {}).get("stage")
        self.applied.append(stage)
        if stage in self.fail:
            self.fail.discard(stage)
            return SimpleNamespace(ok=False, failed="pop-1", detail="the health gate failed")
        if not self.stuck:
            self.holding = stage == "active" and self.relayed > 0
        return SimpleNamespace(ok=True, failed=None, detail="")

    def run_on(self, name: str, command: str) -> str:
        if command.endswith("/metrics"):
            return f"cdnfoundry_gateway_listeners {0 if self.holding else self.relayed}\n"
        held = "a" * 64 if self.holding else hn.NO_ADDRESSES
        return "\n".join([held, *[hn.NO_ADDRESSES] * (len(hn.CELLS) - 1)])


def switch(action: Any, host: Host, answers: Any = None) -> dict[str, Any]:
    with host.store.locked():
        return action(host, "pop-1", prober=answers or (lambda *_: {"TCP 192.0.2.41 port 443": True}), sleep=lambda _: None)


def test_enable_deploys_the_new_path_before_the_gateway_releases_and_disable_walks_back(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    host = Host(store)
    assert switch(hn.enable, host) == {"node": "pop-1", "stage": "active", "cells": ["cell-01"]}
    assert host.applied == ["prepared", "active"] and hn.hosts(store.load()) == {"pop-1": {"stage": "active"}}
    assert switch(hn.disable, host) == {"node": "pop-1", "stage": None}
    assert host.applied[2:] == ["prepared", None] and not hn.hosts(store.load())


@pytest.mark.parametrize("failing", ["prepared", "active"])
def test_a_failed_step_returns_the_host_to_the_gateway_path(store: FleetState, failing: str) -> None:  # noqa: F811
    fleet(store)
    host = Host(store, fail={failing})
    with pytest.raises(FleetError, match="back on the gateway path"):
        switch(hn.enable, host)
    assert not hn.hosts(store.load()) and host.applied[-1] is None


def test_an_agent_that_publishes_nothing_is_rolled_back(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    host = Host(store, stuck=True)
    with pytest.raises(FleetError, match="gateway still holds"):
        switch(hn.enable, host)
    assert not hn.hosts(store.load())


def test_disable_keeps_the_cells_on_the_addresses_until_the_gateway_takes_them_back(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    host = Host(store)
    switch(hn.enable, host)
    host.stuck = True
    with pytest.raises(FleetError, match="gateway holds no listener yet"):
        switch(hn.disable, host)
    assert hn.hosts(store.load()) == {"pop-1": {"stage": "prepared"}} and host.applied[-1] == "prepared"


def test_a_public_address_that_stops_answering_is_rolled_back(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    host = Host(store)

    def answers(*_: Any) -> dict[str, bool]:
        return {"TCP 192.0.2.41 port 443": hn.hosts(host.state()).get("pop-1", {}).get("stage") != "active"}

    with pytest.raises(FleetError, match="stopped answering"):
        switch(hn.enable, host, answers)
    assert not hn.hosts(store.load())


@pytest.mark.parametrize(("name", "extra", "pending", "reason"), [
    ("control-1", None, [], "not an enabled edge host"),
    ("pop-1", {}, [], "needs the runtime store"),
    ("pop-2", None, [], "needs the runtime store"),
    ("pop-1", None, ["step"], "not deployed yet"),
])
def test_enable_refuses_before_touching_anything(store: FleetState, name: str, extra: dict[str, str] | None, pending: list[Any], reason: str) -> None:  # noqa: F811
    fleet(store, extra=extra)
    host = Host(store, pending=pending)
    with pytest.raises(ValidationError, match=reason), host.store.locked():
        hn.enable(host, name, prober=lambda *_: {}, sleep=lambda _: None)
    assert not host.applied


@dataclass
class QuicHost(Host):
    """A PoP whose cells open UDP 443 only when the deployment says so and the release can."""
    offers: bool = True
    http3: list[bool] = field(default_factory=list)

    def apply_config(self) -> Any:
        state = self.state()
        self.http3.append(hn.serves_http3(state, {"name": "pop-1", "role": "edge"}))
        return super().apply_config()

    def run_on(self, name: str, command: str) -> str:
        if command.startswith("ss "):
            listening = self.offers and hn.serves_http3(self.state(), {"name": "pop-1", "role": "edge"})
            return "UNCONN 0 0 192.0.2.41:443 0.0.0.0:*\n" if listening else ""
        return super().run_on(name, command)


def test_http3_is_refused_until_the_cells_hold_the_addresses(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    host = QuicHost(store)
    with pytest.raises(ValidationError, match="needs host network mode"):
        switch(hn.enable_http3, host)
    put(store, "prepared")
    with pytest.raises(ValidationError, match="needs host network mode"):
        switch(hn.enable_http3, host)
    assert not host.applied
    for section in ({"stage": "prepared", "http3": True}, {"stage": "active", "http3": False}, {"stage": "active", "http3": "yes"}):
        with pytest.raises(ValidationError):
            hn.validate({"host_network": {"hosts": {"pop-1": section}}})


def test_http3_is_switched_on_off_and_dropped_with_the_mode(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    host = QuicHost(store)
    switch(hn.enable, host)
    assert switch(hn.enable_http3, host) == {"node": "pop-1", "stage": "active", "http3": True}
    assert hn.hosts(store.load()) == {"pop-1": {"stage": "active", "http3": True}}
    switch(hn.enable, host)  # running it again keeps what the host serves
    assert hn.hosts(store.load())["pop-1"]["http3"] is True
    with host.store.locked():
        assert hn.disable_http3(host, "pop-1")["http3"] is False
    assert hn.hosts(store.load()) == {"pop-1": {"stage": "active"}}
    switch(hn.enable_http3, host)
    switch(hn.disable, host)
    assert not hn.hosts(store.load()) and host.http3[-2:] == [False, False]


def test_a_host_that_opens_no_udp_port_is_returned_to_tcp_only(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    host = QuicHost(store, offers=False)
    switch(hn.enable, host)
    with pytest.raises(FleetError, match="nothing listens on UDP 443.*HTTP/3 is off"):
        switch(hn.enable_http3, host)
    assert hn.hosts(store.load()) == {"pop-1": {"stage": "active"}} and host.http3[-1] is False


def test_only_an_http3_host_gets_the_quic_listeners_and_the_udp_limit(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    pop = {**store.load()["nodes"]["pop-1"], "name": "pop-1"}
    base = {"services": {**{cell: {**REAL["services"][cell]} for cell in hn.CELLS}, "edge-agent": REAL["services"]["edge-agent"]}}
    for settings, expected in (({"stage": "active"}, False), ({"stage": "active", "http3": True}, True)):
        state = store.load()
        state["features"]["host_network"] = {"hosts": {"pop-1": settings}}
        compose = yaml.safe_load(yaml.safe_dump(base))
        hn.apply_compose(state, pop, base, compose)
        assert ("EDGE_HTTP3" in compose["services"]["cell-01"]["environment"]) is expected
        script = render_firewall_script(state, pop)
        assert ("-p udp --dport 443 -m conntrack --ctstate NEW -m connlimit --connlimit-above 256" in script) is expected
        assert script.count("connlimit-above") == (2 if expected else 1)


def test_the_topology_review_warns_about_a_low_packet_filter_rate(store: FleetState) -> None:  # noqa: F811
    fleet(store)

    def found(settings: dict[str, Any], rate: int) -> list[str]:
        state = store.load()
        state["features"]["host_network"] = {"hosts": {"pop-1": settings}}
        state["features"]["packet_filter"] = {"hosts": {"pop-1": {"udp_per_second": rate}}}
        return [f["severity"] for f in topology.review(state)["findings"] if f["rule"] == "http3-packet-filter"]

    assert found({"stage": "active", "http3": True}, 500) == ["warning"]
    assert not found({"stage": "active", "http3": True}, 10000) and not found({"stage": "active"}, 500)
