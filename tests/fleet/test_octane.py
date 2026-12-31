"""The optional Octane mode of a control or application node: what renders, what stays the same, and switching back."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from test_application_nodes import app, compose, control, render
from test_fleet import add, node, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import checks, octane, release, topology
from cdnfoundry_fleet.common import ValidationError
from cdnfoundry_fleet.compose import load_yaml, merge_compose
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]


def files(bundle: Path) -> dict[str, bytes]:
    return {str(path.relative_to(bundle)): path.read_bytes() for path in sorted(bundle.rglob("*")) if path.is_file() and "pki" not in path.parts}


def switch(store: FleetState, name: str, mode: str) -> None:  # noqa: F811
    store.update_node(store.load(), name, {"application_server": mode})


def test_a_node_that_never_chose_a_mode_renders_exactly_as_before(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    bundles = render(store, tmp_path)
    for name in ("control-1", "app-1"):
        assert "application_server" not in store.load()["nodes"][name]
        services = compose(bundles, name)
        assert "octane" not in services and "command" not in services["web"]
        assert "octane" not in (bundles / name / "start.sh").read_text()


@pytest.mark.parametrize("name", ["control-1", "app-1"])
def test_octane_mode_adds_its_service_and_points_the_web_server_at_it(store, tmp_path, name) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    before = compose(render(store, tmp_path), name)
    switch(store, name, "octane")
    bundles = render(store, tmp_path)
    services = compose(bundles, name)
    service = services["octane"]
    assert service["command"] == ["cdnf-octane"] and service["mem_limit"] == "1g" and service["stop_signal"] == "SIGTERM"
    assert service["healthcheck"]["test"][0] == "CMD" and service["restart"] == "unless-stopped"
    assert service["environment"]["CDNF_APPLICATION_SERVER"] == "octane"
    assert service["networks"]["fpm"] == {"aliases": ["octane-app"]} and not service.get("ports")
    assert services["web"]["command"] == octane.WEB_COMMAND
    assert services["web"]["depends_on"]["octane"] == {"condition": "service_healthy"}
    # PHP-FPM keeps running for edge-control and the Fleet commands; nothing else of the node changes.
    assert services["core"] == before["core"]
    assert set(services) == set(before) | {"octane"}
    if name == "control-1":
        assert services["edge-control"] == before["edge-control"]
    else:
        assert set(service["depends_on"]) == {"mmdb-updater"} and f"control-db=10.20.0.1" in service["extra_hosts"]
    start = (bundles / name / "start.sh").read_text()
    # Octane answers before the web server is recreated: Compose would otherwise stop the old web server first.
    assert start.index("--wait-timeout 300 octane") < start.index("healthy_services=") and "--profile octane up -d --wait" in start


def test_switching_back_restores_the_bundle_and_removes_the_container_after_the_web_server(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    never = files(render(store, tmp_path) / "control-1")
    switch(store, "control-1", "octane")
    render(store, tmp_path)
    switch(store, "control-1", "fpm")
    bundle = render(store, tmp_path) / "control-1"
    after = files(bundle)
    start = after.pop("start.sh").decode()
    never.pop("start.sh")
    assert after == never
    # The container Compose no longer manages is removed only once the health wait has passed with the new web server.
    assert start.index("com.docker.compose.service=octane") > start.index("healthy_services=")
    assert "docker stop --time 75" in start


def test_the_manual_override_makes_the_change_fleet_renders(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    switch(store, "control-1", "octane")
    rendered = compose(render(store, tmp_path), "control-1")["web"]
    manual = merge_compose(load_yaml(ROOT / "compose.prod.yml"), load_yaml(ROOT / "compose.octane.yml"))["services"]["web"]
    for key in ("command", "depends_on"):
        assert rendered[key] == manual[key]


def test_a_release_holds_the_service_for_both_roles() -> None:
    assert "octane" in release.ROLE_PROFILES["control"] and "octane" in release.ROLE_PROFILES["application"]


def test_what_octane_mode_refuses(store) -> None:  # noqa: F811
    add(store, control())
    add(store, node("edge-1", "edge", "192.0.2.20"))
    with pytest.raises(ValidationError, match="only a control or application node"):
        switch(store, "edge-1", "octane")
    with pytest.raises(ValidationError, match="fpm or octane"):
        switch(store, "control-1", "swoole")


def test_both_nodes_of_a_control_pair_may_run_octane(store) -> None:  # noqa: F811
    add(store, control())
    switch(store, "control-1", "octane")
    state = store.load()
    state["nodes"]["control-2"] = {**state["nodes"]["control-1"], "name": "control-2", "private_address": "10.20.0.2",
                                   "hostname": "control-2.ops.example.com", "public_ipv4": "192.0.2.11"}
    state["ha"] = {"mode": "two-node", "active": "control-1", "standby": "control-2", "replication_address": {"control-1": "10.20.0.1", "control-2": "10.20.0.2"}}
    store.validate(state, require_secrets=False)


def test_doctor_reaches_octane_through_the_web_server() -> None:
    commands: list[str] = []

    class Transport:
        def run(self, target, command, **kwargs):
            commands.append(command)
            return type("Result", (), {"ok": False, "stdout": "", "stderr": ""})()

    check = checks.octane_check(Transport(), type("Target", (), {"name": "control-1"})())
    assert not check.ok and "exec -T web wget" in commands[0] and "http://octane-app:8000/up" in commands[0]


def test_the_topology_review_counts_the_extra_memory(store) -> None:  # noqa: F811
    add(store, control())
    hardware = {"control-1": {"cpu_cores": 8, "mem_total_mb": 8192}}
    hardware_findings = lambda: [f for f in topology.review(store.load(), hardware)["findings"] if f["rule"] == "hardware-minimum"]
    assert not hardware_findings()
    switch(store, "control-1", "octane")
    assert "9 GB" in hardware_findings()[0]["message"]


def test_every_manual_command_names_the_profile_of_the_services_octane_depends_on() -> None:
    """With the octane profile alone Compose refuses the project, because the services it depends on are not selected."""
    page = (ROOT / "docs/operations/octane.md").read_text(encoding="utf-8")
    commands = [line for line in page.splitlines() if line.startswith("docker compose") and "--profile octane" in line]
    assert len(commands) == 3
    assert all("--profile control " in line for line in commands)
