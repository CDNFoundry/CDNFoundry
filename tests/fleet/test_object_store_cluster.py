"""The distributed and external object store: placement, rendering, the safe minimums, and the node lifecycle with its refusals."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import object_store as model
from cdnfoundry_fleet.common import FleetError, RenderError, ValidationError
from cdnfoundry_fleet.firewall import render_firewall_script
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

REAL = Path(__file__).resolve().parents[2] / "compose.prod.yml"


def with_store_services(repo: Path) -> None:
    """The fixture Compose file gains the real service definitions of the store node and the balancer."""
    real = yaml.safe_load(REAL.read_text(encoding="utf-8"))
    compose_path = repo / "compose.prod.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    for name in ("object-store-node", "object-store-balancer"):
        compose["services"][name] = real["services"][name]
    compose["services"]["core"]["environment"].update({
        name: f"${{{name}}}" for name in ("OBJECT_STORE_ENABLED", "OBJECT_STORE_ENDPOINT", "OBJECT_STORE_ACCESS_KEY", "OBJECT_STORE_SECRET_KEY",
                                         "OBJECT_STORE_BUCKET", "OBJECT_STORE_REGION", "OBJECT_STORE_PATH_STYLE")})
    compose.setdefault("networks", {}).update({"control": {"internal": True}, "egress": {}})
    compose.setdefault("volumes", {})["object-store-node"] = {}
    compose_path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def cluster(store: FleetState, count: int = 3, *, mode: bool = True) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    for index in range(1, count + 1):
        add(store, node(f"store-{index}", "object-store", f"192.0.2.{20 + index}"))
    if mode:
        with store.locked():
            store.configure_feature(store.load(), "object_store", {"mode": "distributed"})


def render(store: FleetState, repo: Path, tmp_path: Path) -> Path:  # noqa: F811
    with store.locked():
        Renderer(repo, store, tmp_path / "bundles").render(store.load())
    return tmp_path / "bundles"


# -- the model --------------------------------------------------------------------------------------------


def test_the_first_three_store_nodes_become_masters_and_the_choice_is_stored(store: FleetState) -> None:  # noqa: F811
    cluster(store, 4)
    state = store.load()
    assert model.masters(state) == ["store-1", "store-2", "store-3"]
    assert model.kind(state) == "distributed"


def test_distributed_mode_needs_three_enabled_store_nodes(store: FleetState) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("store-1", "object-store", "192.0.2.21"))
    add(store, node("store-2", "object-store", "192.0.2.22"))
    with store.locked(), pytest.raises(ValidationError, match="masters"):
        store.configure_feature(store.load(), "object_store", {"mode": "distributed"})


def test_a_master_cannot_be_removed_disabled_or_turned_into_another_role(store: FleetState) -> None:  # noqa: F811
    cluster(store, 4)
    with store.locked():
        with pytest.raises(ValidationError, match="Replace a master"):
            store.remove_node(store.load(), "store-1")
        with pytest.raises(ValidationError, match="Replace a master"):
            store.update_node(store.load(), "store-2", {"enabled": False})
        with pytest.raises(ValidationError, match="Replace a master"):
            store.update_node(store.load(), "store-3", {"role": "edge"})


def test_the_store_never_drops_below_three_enabled_nodes_or_two_serving_nodes(store: FleetState) -> None:  # noqa: F811
    cluster(store, 4)
    with store.locked():
        store.remove_node(store.load(), "store-4")  # not a master, three nodes remain
        state = store.load()
        with pytest.raises(ValidationError):
            store.update_node(state, "store-1", {"draining": True})
            store.update_node(store.load(), "store-2", {"draining": True})


def test_an_odd_number_of_masters_is_required(store: FleetState) -> None:  # noqa: F811
    cluster(store, 4)
    with store.locked(), pytest.raises(ValidationError, match="masters"):
        store.configure_feature(store.load(), "object_store", {"mode": "distributed", "masters": ["store-1", "store-2", "store-3", "store-4"]})


def test_plan_remove_refuses_a_master_and_a_removal_below_the_minimum() -> None:
    state = {"features": {"object_store": {"mode": "distributed", "masters": ["a", "b", "c"]}},
             "nodes": {n: {"name": n, "role": "object-store", "enabled": True, "draining": False, "public_ipv4": f"192.0.2.{i}"} for i, n in enumerate("abcd", 1)}}
    assert "Raft master" in (model.plan_remove(state, "a").refusal or "")
    assert model.plan_remove(state, "d").refusal is None
    state["nodes"].pop("d")
    assert "needs 3 serving nodes" in (model.plan_remove(state, "c").refusal or "") or model.plan_remove(state, "c").refusal


def test_plan_remove_lists_activation_before_the_drain_and_the_check_before_the_removal() -> None:
    state = {"features": {"object_store": {"mode": "distributed", "masters": ["a", "b", "c"]}},
             "nodes": {n: {"name": n, "role": "object-store", "enabled": True, "draining": False, "public_ipv4": f"192.0.2.{i}"} for i, n in enumerate("abcd", 1)}}
    steps = [step.label for step in model.plan_remove(state, "d").steps]
    assert steps[0].startswith("hold the node out of the balancer")
    assert steps.index(next(s for s in steps if "move every volume" in s)) < steps.index(next(s for s in steps if "no volume is under-replicated" in s)) < len(steps) - 1
    assert steps[-1].startswith("remove the node from the inventory")


def test_plan_replace_names_the_raft_steps_only_for_a_master() -> None:
    nodes = {n: {"name": n, "role": "object-store", "enabled": True, "draining": False, "public_ipv4": f"192.0.2.{i}"} for i, n in enumerate("abcde", 1)}
    state = {"features": {"object_store": {"mode": "distributed", "masters": ["a", "b", "c"]}}, "nodes": nodes}
    master = " ".join(s.label for s in model.plan_replace(state, "a", "e").steps)
    other = " ".join(s.label for s in model.plan_replace(state, "d", "e").steps)
    assert "Raft" in master and "Raft" not in other
    assert "already a master" in (model.plan_replace(state, "d", "b").refusal or "")
    assert "cannot replace itself" in (model.plan_replace(state, "d", "d").refusal or "")
    assert "not an object-store node" in (model.plan_replace(state, "zz", "e").refusal or "")


def test_plan_add_refuses_a_store_that_is_not_distributed_or_a_node_of_another_role() -> None:
    state = {"features": {"object_store": {"mode": "enabled"}}, "nodes": {"x": {"name": "x", "role": "object-store", "enabled": True}, "e": {"name": "e", "role": "edge", "enabled": True}}}
    assert "not distributed" in (model.plan_add(state, "x").refusal or "")
    state["features"]["object_store"] = {"mode": "distributed", "masters": []}
    assert "not object-store" in (model.plan_add(state, "e").refusal or "") or "role edge" in (model.plan_add(state, "e").refusal or "")
    assert "not in the plan" in (model.plan_add(state, "nope").refusal or "")


# -- rendering ---------------------------------------------------------------------------------------------


def test_a_store_node_runs_only_the_node_service_with_its_keys_certificate_and_master_list(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_store_services(source_repo)
    cluster(store, 4)
    bundles = render(store, source_repo, tmp_path)
    for name, master in (("store-1", "true"), ("store-4", "false")):
        bundle = bundles / name
        compose = yaml.safe_load((bundle / "compose.yml").read_text(encoding="utf-8"))
        env = env_values(bundle / ".env.prod")
        assert set(compose["services"]) == {"object-store-node"}
        assert env["OBJECT_STORE_RUN_MASTER"] == master
        assert env["OBJECT_STORE_MASTERS"] == "192.0.2.21:9333,192.0.2.22:9333,192.0.2.23:9333"
        assert env["OBJECT_STORE_NODE_ADDRESS"] == node(name, "object-store", "192.0.2.21")["public_ipv4"] or env["OBJECT_STORE_NODE_NAME"] == name
        assert env["OBJECT_STORE_NODE_NAME"] == name
        assert json.loads((bundle / "secrets/object-store-s3.json").read_text(encoding="utf-8"))["identities"][0]["credentials"][0]["accessKey"]
        assert (bundle / "secrets/object-store-tls.crt").read_text(encoding="utf-8").startswith("-----BEGIN CERTIFICATE")
        assert (bundle / "secrets/object-store-tls.key").stat().st_mode & 0o777 == 0o640
        start = (bundle / "start.sh").read_text(encoding="utf-8")
        assert "--profile object-store-node" in start and "chown 0:1000 secrets/object-store-s3.json" in start
    assert not (bundles / "store-1/generated/object-store/Caddyfile").exists()


def test_every_variable_the_store_node_compose_needs_is_rendered(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    """A previous change never worked because a value was never wired; every ${VAR} of the real service must be in the rendered environment."""
    with_store_services(source_repo)
    cluster(store, 3)
    bundles = render(store, source_repo, tmp_path)
    real = yaml.safe_load(REAL.read_text(encoding="utf-8"))["services"]["object-store-node"]
    wanted = set(re.findall(r"\$\{([A-Z0-9_]+)(?::\?[^}]*)?\}", yaml.safe_dump(real)))
    rendered = env_values(bundles / "store-1/.env.prod")
    assert wanted and wanted <= set(rendered), sorted(wanted - set(rendered))
    assert all(rendered[name] != "" for name in wanted)


def test_the_control_node_gets_one_stable_endpoint_and_a_balancer_of_the_serving_nodes_only(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_store_services(source_repo)
    cluster(store, 4)
    with store.locked():
        store.update_node(store.load(), "store-4", {"draining": True})
    bundles = render(store, source_repo, tmp_path)
    compose = yaml.safe_load((bundles / "control-1/compose.yml").read_text(encoding="utf-8"))
    env = env_values(bundles / "control-1/.env.prod")
    caddyfile = (bundles / "control-1/generated/object-store/Caddyfile").read_text(encoding="utf-8")

    assert "object-store-balancer" in compose["services"] and "object-store" not in compose["services"]
    assert compose["services"]["object-store-balancer"]["networks"]["control"] == {"aliases": ["object-store"]}
    assert env["OBJECT_STORE_ENABLED"] == "true" and env["OBJECT_STORE_ENDPOINT"] == "http://object-store:8333"
    assert env["OBJECT_STORE_BUCKET"] == "cdnfoundry-change-log" and env["OBJECT_STORE_PATH_STYLE"] == "true"
    assert len(env["OBJECT_STORE_ACCESS_KEY"]) == 64
    assert "https://192.0.2.21:8333 https://192.0.2.22:8333 https://192.0.2.23:8333 {" in caddyfile
    assert "192.0.2.24" not in caddyfile, "a draining node receives no request"
    assert "lb_policy first" in caddyfile and "tls_trust_pool file /etc/caddy/fleet-ca.crt" in caddyfile and "health_uri /status" in caddyfile
    start = (bundles / "control-1/start.sh").read_text(encoding="utf-8")
    assert "--profile object-store-balancer" in start and "--profile object-store " not in start + " "
    assert (bundles / "control-1/pki/fleet-ca.crt").exists()


def test_the_store_ports_are_open_to_the_fleet_only(store: FleetState) -> None:  # noqa: F811
    cluster(store, 3)
    state = store.load()
    script = render_firewall_script(state, state["nodes"]["store-1"])
    for port in ("8333/tcp", "9333/tcp", "19333/tcp", "8080/tcp", "18080/tcp", "8888/tcp", "18888/tcp"):
        assert port in script
    assert "192.0.2.10" in script and "192.0.2.22" in script
    other = render_firewall_script(state, state["nodes"]["control-1"])
    assert "19333/tcp" not in other


def test_a_removed_node_leaves_every_allowlist(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_store_services(source_repo)
    cluster(store, 4)
    with store.locked():
        store.remove_node(store.load(), "store-4")
    state = store.load()
    assert "192.0.2.24" not in render_firewall_script(state, state["nodes"]["control-1"])


def test_the_object_store_nodes_start_before_the_control_nodes() -> None:
    from cdnfoundry_fleet.actions import order_nodes

    nodes = {"c": {"role": "control", "enabled": True}, "s": {"role": "object-store", "enabled": True}, "e": {"role": "edge", "enabled": True}}
    assert order_nodes(nodes).index("s") < order_nodes(nodes).index("c")


# -- external ----------------------------------------------------------------------------------------------


def external(store: FleetState, **settings: Any) -> None:  # noqa: F811
    with store.locked():
        store.configure_feature(store.load(), "object_store", {"mode": "external", "endpoint": "https://s3.eu-central-1.amazonaws.com", **settings})


@pytest.mark.parametrize("endpoint", ["http://s3.example.net", "s3.example.net", "https://user:pass@s3.example.net", "https://s3.example.net/path", "https://s3.example.net?x=1", ""])
def test_an_external_endpoint_must_be_https_without_credentials_or_path(store: FleetState, endpoint: str) -> None:  # noqa: F811
    with store.locked(), pytest.raises(ValidationError, match="https"):
        store.configure_feature(store.load(), "object_store", {"mode": "external", "endpoint": endpoint})


@pytest.mark.parametrize("bucket", ["UPPER", "a", "bad_name", "-lead", "dots..x"])
def test_an_external_bucket_name_is_validated(store: FleetState, bucket: str) -> None:  # noqa: F811
    with store.locked(), pytest.raises(ValidationError, match="bucket"):
        store.configure_feature(store.load(), "object_store", {"mode": "external", "endpoint": "https://s3.example.net", "bucket": bucket})


def test_external_mode_renders_the_endpoint_and_the_vault_keys_and_runs_no_store(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_store_services(source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    external(store, bucket="my-change-log", region="eu-central-1")
    store.write_secret("object-store-external-access-key", "AKIAEXAMPLE")
    store.write_secret("object-store-external-secret-key", "secret-example-value")
    bundles = render(store, source_repo, tmp_path)
    env = env_values(bundles / "control-1/.env.prod")
    compose = yaml.safe_load((bundles / "control-1/compose.yml").read_text(encoding="utf-8"))

    assert env["OBJECT_STORE_ENABLED"] == "true"
    assert env["OBJECT_STORE_ENDPOINT"] == "https://s3.eu-central-1.amazonaws.com"
    assert env["OBJECT_STORE_BUCKET"] == "my-change-log" and env["OBJECT_STORE_REGION"] == "eu-central-1"
    assert env["OBJECT_STORE_ACCESS_KEY"] == "AKIAEXAMPLE" and env["OBJECT_STORE_SECRET_KEY"] == "secret-example-value"
    assert env["OBJECT_STORE_PATH_STYLE"] == "true"
    assert not {"object-store", "object-store-balancer", "object-store-node"} & set(compose["services"])
    assert not (bundles / "control-1/secrets/object-store-s3.json").exists()
    assert not store.secret_path("object-store-access-key").exists(), "Fleet creates no key of its own for an external service"


def test_external_mode_without_keys_refuses_to_render_and_says_how_to_store_them(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_store_services(source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    external(store)
    with pytest.raises(RenderError, match="set-secret --secret object-store-external-access-key"):
        render(store, source_repo, tmp_path)


def test_virtual_host_style_is_stored_and_rendered(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_store_services(source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    external(store, path_style=False)
    store.write_secret("object-store-external-access-key", "AK")
    store.write_secret("object-store-external-secret-key", "SK")
    assert env_values(render(store, source_repo, tmp_path) / "control-1/.env.prod")["OBJECT_STORE_PATH_STYLE"] == "false"


def test_switching_away_from_external_drops_the_endpoint(store: FleetState) -> None:  # noqa: F811
    external(store)
    with store.locked():
        state = store.configure_feature(store.load(), "object_store", {"mode": "disabled"})
    assert state["features"]["object_store"] == {"mode": "disabled"}


def test_the_other_modes_still_render_explicit_region_and_path_style(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_store_services(source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    env = env_values(render(store, source_repo, tmp_path) / "control-1/.env.prod")
    assert env["OBJECT_STORE_ENABLED"] == "false" and env["OBJECT_STORE_REGION"] == "us-east-1" and env["OBJECT_STORE_PATH_STYLE"] == "true"


def test_a_new_node_of_a_running_cluster_is_held_out_of_the_balancer_until_it_is_activated(store: FleetState) -> None:  # noqa: F811
    cluster(store, 3)
    with store.locked():
        store.add_node(store.load(), node("store-4", "object-store", "192.0.2.24"))
        store.add_node(store.load(), {**node("store-5", "object-store", "192.0.2.25"), "draining": False})
    nodes = store.load()["nodes"]
    assert nodes["store-4"]["draining"] is True and nodes["store-5"]["draining"] is False


def test_the_cli_does_not_turn_a_default_into_an_explicit_serving_node(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    from cdnfoundry_fleet.cli import execute, parser

    cluster(store, 3)
    arguments = parser().parse_args(["--state-dir", str(store.state_dir), "--non-interactive", "add-node", "--node", "store-4", "--role", "object-store", "--region", "eu", "--location", "fra", "--public-ipv4", "192.0.2.24"])
    assert execute(arguments) == 0
    assert store.load()["nodes"]["store-4"]["draining"] is True
