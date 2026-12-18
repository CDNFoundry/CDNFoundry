"""The hub role: a node that runs the edge agent in relay mode, and the hub list its edge hosts receive."""
from __future__ import annotations

from pathlib import Path

import yaml

from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet.firewall import HUB_PORT, render_firewall_script
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

HUB_A = "0a1b2c3d-0000-4000-8000-00000000000a"
HUB_B = "0a1b2c3d-0000-4000-8000-00000000000b"


def prepare(store: FleetState, repo: Path) -> None:  # noqa: F811
    compose_path = repo / "compose.prod.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    compose["services"]["hub"] = {
        "image": "${CDNF_EDGE_AGENT_IMAGE:?required}", "profiles": ["hub"], "command": ["--hub"],
        "environment": {"EDGE_ID": "${EDGE_ID}", "EDGE_BOOTSTRAP_TOKEN": "${EDGE_BOOTSTRAP_TOKEN}", "EDGE_HUB_CACHE_MAX_BYTES": "${EDGE_HUB_CACHE_MAX_BYTES}"},
        "ports": ["${EDGE_HUB_PORT:?required}:8443"],
    }
    compose["services"].setdefault("edge-agent", {"image": "${CDNF_EDGE_AGENT_IMAGE:?required}", "profiles": ["edge"], "environment": {}})
    compose["services"]["edge-agent"]["environment"]["EDGE_HUBS"] = "${EDGE_HUBS}"
    compose_path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def enrolled(store: FleetState, name: str, ip: str, region: str, edge_id: str) -> None:  # noqa: F811
    spec = node(name, "hub", ip, region=region)
    spec["extra_env"] = {"EDGE_ID": edge_id}
    add(store, spec)


def test_a_hub_node_runs_only_the_hub_service_and_receives_the_public_identity_authority(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    prepare(store, source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    enrolled(store, "hub-eu-1", "192.0.2.50", "eu", HUB_A)
    with store.locked():
        Renderer(source_repo, store, tmp_path / "bundles").render(store.load())
    bundle = tmp_path / "bundles/hub-eu-1"
    compose = yaml.safe_load((bundle / "compose.yml").read_text(encoding="utf-8"))
    env = env_values(bundle / ".env.prod")

    assert set(compose["services"]) == {"hub"}
    assert env["EDGE_ID"] == HUB_A
    assert env["EDGE_HUB_PORT"] == str(HUB_PORT)
    assert (bundle / "pki/edge-identity-ca.crt").exists()
    assert not (bundle / "pki/edge-identity-ca.key").exists(), "a hub never holds the authority key"
    assert "--profile hub" in (bundle / "start.sh").read_text(encoding="utf-8")


def test_edge_hosts_get_their_regions_hubs_first_and_at_most_two(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    prepare(store, source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("edge-eu", "edge", "192.0.2.30", region="eu"))
    add(store, node("edge-us", "edge", "192.0.2.31", region="us"))
    enrolled(store, "hub-eu", "192.0.2.50", "eu", HUB_A)
    enrolled(store, "hub-us", "192.0.2.51", "us", HUB_B)
    spec = node("hub-us-2", "hub", "192.0.2.52", region="us")
    spec["extra_env"] = {"EDGE_ID": "0a1b2c3d-0000-4000-8000-00000000000c"}
    add(store, spec)
    with store.locked():
        Renderer(source_repo, store, tmp_path / "bundles").render(store.load())

    eu = env_values(tmp_path / "bundles/edge-eu/.env.prod")["EDGE_HUBS"].split(",")
    us = env_values(tmp_path / "bundles/edge-us/.env.prod")["EDGE_HUBS"].split(",")
    assert eu == [f"{HUB_A}=https://192.0.2.50:{HUB_PORT}", "0a1b2c3d-0000-4000-8000-00000000000b=https://192.0.2.51:" + str(HUB_PORT)]
    assert us[0].startswith(HUB_B) and us[1].startswith("0a1b2c3d-0000-4000-8000-00000000000c") and len(us) == 2
    assert "EDGE_HUBS" not in env_values(tmp_path / "bundles/control-1/.env.prod")
    assert (tmp_path / "bundles/edge-eu/pki/edge-identity-ca.crt").exists()


def test_a_fleet_without_hubs_leaves_every_edge_host_without_change_log_following(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    prepare(store, source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("edge-eu", "edge", "192.0.2.30"))
    with store.locked():
        Renderer(source_repo, store, tmp_path / "bundles").render(store.load())

    assert env_values(tmp_path / "bundles/edge-eu/.env.prod")["EDGE_HUBS"] == ""


def test_a_hub_not_yet_enrolled_is_not_offered_to_agents(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    prepare(store, source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("edge-eu", "edge", "192.0.2.30"))
    add(store, node("hub-eu", "hub", "192.0.2.50"))
    with store.locked():
        Renderer(source_repo, store, tmp_path / "bundles").render(store.load())

    assert env_values(tmp_path / "bundles/edge-eu/.env.prod")["EDGE_HUBS"] == ""


def test_the_firewall_admits_only_the_fleet_to_the_hub_port(store: FleetState) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("hub-eu", "hub", "192.0.2.50"))
    with store.locked():
        state = store.load()
    hub = render_firewall_script(state, state["nodes"]["hub-eu"])
    control = render_firewall_script(state, state["nodes"]["control-1"])

    assert f"{HUB_PORT}/tcp" in hub.split("FORWARDED_PORTS=")[1].splitlines()[0]
    assert f"{HUB_PORT}/tcp" not in control.split("FORWARDED_PORTS=")[1].splitlines()[0]
