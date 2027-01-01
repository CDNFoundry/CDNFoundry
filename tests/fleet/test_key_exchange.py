"""The key exchange setting: nothing by default, what `classic` gives each service, and that a host may differ."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from test_fleet import add, node, source_repo, store  # noqa: F401  (fixtures)
from test_peer_cache import change, files, render, with_cells

from cdnfoundry_fleet import key_exchange, monitoring_cluster
from cdnfoundry_fleet.cli import main
from cdnfoundry_fleet.common import ValidationError
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]


def choose(store: FleetState, direction: str, value: str, host: str | None = None) -> None:  # noqa: F811
    change(store, lambda s: key_exchange.change(s, direction, value, host))


def test_auto_gives_no_service_anything_and_classic_reaches_every_reader() -> None:
    state = {"features": {}, "nodes": {"edge-1": {"name": "edge-1"}, "edge-2": {"name": "edge-2"}}}
    names = ("cell-01", "cell-08", "edge-agent", "dns-agent", "hub", "origin-probe", "edge-control", "vector")

    def given(current: dict, host: str = "edge-1") -> dict:
        compose = {"services": {name: {} for name in names}}
        key_exchange.apply_compose(current, {"name": host}, compose)
        return {name: service for name, service in compose["services"].items() if service}

    assert given(state) == {}
    visitors = key_exchange.change(state, "visitors", "classic")
    assert given(visitors) == {name: {"environment": {"EDGE_TLS_VISITORS": "classic"}} for name in ("cell-01", "cell-08")}
    origins = key_exchange.change(state, "origins", "classic")
    assert set(given(origins)) == {"cell-01", "cell-08", "edge-agent", "origin-probe"}
    internal = given(key_exchange.change(state, "internal", "classic"))
    assert set(internal) == {"cell-01", "cell-08", "edge-agent", "dns-agent", "hub", "edge-control"}
    assert internal["edge-control"]["command"][:3] == ["nginx", "-c", "/etc/nginx/cdnf/classic.conf"]
    # A host may differ in both ways, and `inherit` forgets that.
    one = key_exchange.change(visitors, "visitors", "auto", "edge-2")
    assert given(one, "edge-2") == {} and given(one)
    assert given(key_exchange.change(one, "visitors", "inherit", "edge-2"), "edge-2")
    assert key_exchange.change(visitors, "visitors", "auto")["features"]["key_exchange"] == {}


def test_the_services_named_here_exist_and_the_images_know_the_values() -> None:
    services = yaml.safe_load((ROOT / "compose.prod.yml").read_text(encoding="utf-8"))["services"]
    for _, readers in key_exchange.VARIABLES.values():
        assert set(readers) <= set(services)
    assert set(key_exchange.GATEWAYS) | {"edge-control"} <= set(services)
    readers = (ROOT / "docker/openresty/entrypoint.sh").read_text() + (ROOT / "edge-agent/key_exchange.go").read_text()
    for variable, _ in key_exchange.VARIABLES.values():
        assert variable in readers
    assert key_exchange.EDGE_CONTROL_COMMAND[2] in (ROOT / "docker/nginx/Dockerfile.production").read_text()


@pytest.mark.parametrize("name", ["Caddyfile", "Caddyfile.telemetry"])
def test_every_public_name_of_a_gateway_reads_the_choice(name: str) -> None:
    text = (ROOT / "deploy/production" / name).read_text()
    assert text.count("import /etc/caddy/allowlists/key-exchange*.caddy") == len(re.findall(r"^(?:https://)?\{\$[A-Z_]+_HOSTNAME\}[:0-9]* \{$", text, re.M))


def test_panels_are_written_for_the_gateway_and_read_back(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_cells(source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("edge-1", "edge", "192.0.2.41"))
    services = {"caddy": {}}
    for value, expected in (("classic", "curves x25519 secp256r1 secp384r1"), ("auto", "# auto")):
        choose(store, "panels", value)
        key_exchange.write_files(store.load(), {"name": "control-1"}, services, tmp_path / "out")
        assert expected in (tmp_path / "out" / key_exchange.GATEWAY_FILE).read_text()
    before = files(render(store, source_repo, tmp_path, "edge-1"))
    assert "EDGE_TLS" not in before["compose.yml"] and not any("key-exchange" in path for path in before)
    choose(store, "origins", "classic", "edge-1")
    after = files(render(store, source_repo, tmp_path, "edge-1"))
    assert after["compose.yml"].count("EDGE_TLS_ORIGINS: classic") == 3  # two cells and the agent
    assert monitoring_cluster.loki_gateway_config(key_exchange.CADDY_CURVES).count("curves") == 1
    assert "curves" not in monitoring_cluster.loki_gateway_config()


def test_wrong_choices_are_refused_and_a_removed_host_leaves_none(store: FleetState) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("edge-1", "edge", "192.0.2.41"))
    state = store.load()
    for arguments in (("mail", "classic"), ("visitors", "only"), ("visitors", "inherit"), ("visitors", "classic", "edge-9")):
        with pytest.raises(ValidationError):
            key_exchange.change(state, *arguments)
    for bad in ({"fleet": {"visitors": "inherit"}}, {"nodes": {"edge-9": {"visitors": "classic"}}}, {"other": {}}, []):
        with pytest.raises(ValidationError):
            key_exchange.validate({**state, "features": {"key_exchange": bad}})
    choose(store, "visitors", "classic", "edge-1")
    store.remove_node(store.load(), "edge-1")
    assert key_exchange.status(store.load())[0]["hosts_that_differ"] == {}


def test_the_command_writes_the_choice(store: FleetState, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    base = ["key-exchange"]
    where = ["--state-dir", str(store.state_dir)]
    assert main([*base, "set", "internal", "classic", *where]) == 0
    assert key_exchange.setting(store.load(), "control-1", "internal") == "classic"
    assert "apply-config" in capsys.readouterr().err
    assert main([*base, "set", "internal", *where]) != 0
    assert main([*base, "status", *where]) == 0
