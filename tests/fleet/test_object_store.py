"""The change log's optional object store: off by default, and keys and configuration only while it is on."""
from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
import yaml

from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet.common import ValidationError
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState, object_store_enabled


def render(store: FleetState, repo: Path, tmp_path: Path, *, mode: str | None = None, hub: bool = False) -> Path:  # noqa: F811
    compose_path = repo / "compose.prod.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    compose["services"]["core"]["environment"].update({name: f"${{{name}}}" for name in (
        "OBJECT_STORE_ENABLED", "OBJECT_STORE_ENDPOINT", "OBJECT_STORE_ACCESS_KEY", "OBJECT_STORE_SECRET_KEY", "OBJECT_STORE_BUCKET")})
    compose["services"]["object-store"] = {"image": "store:1", "profiles": ["object-store"], "volumes": ["${OBJECT_STORE_S3_CONFIG_FILE:?required}:/run/secrets/object-store-s3.json:ro"]}
    compose_path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("edge-1", "edge", "192.0.2.30"))
    if hub:
        add(store, node("hub-1", "hub", "192.0.2.50"))
    if mode is not None:
        with store.locked():
            store.configure_feature(store.load(), "object_store", {"mode": mode})
    with store.locked():
        Renderer(repo, store, tmp_path / "bundles").render(store.load())
    return tmp_path / "bundles"


def test_the_object_store_is_off_by_default_and_renders_explicit_empty_values(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    bundles = render(store, source_repo, tmp_path)
    env = env_values(bundles / "control-1/.env.prod")

    assert env["OBJECT_STORE_ENABLED"] == "false"
    assert env["OBJECT_STORE_ENDPOINT"] == "" and env["OBJECT_STORE_ACCESS_KEY"] == "" and env["OBJECT_STORE_SECRET_KEY"] == ""
    assert not (bundles / "control-1/secrets/object-store-s3.json").exists()
    start = (bundles / "control-1/start.sh").read_text(encoding="utf-8")
    assert "object-store-s3.json" not in start
    assert "--profile object-store" not in start
    assert not (store.secret_path("object-store-access-key")).exists(), "no key is created while the store is off"


def test_enabled_mode_gives_the_control_node_the_keys_and_one_identity(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    bundles = render(store, source_repo, tmp_path, mode="enabled")
    env = env_values(bundles / "control-1/.env.prod")
    config = json.loads((bundles / "control-1/secrets/object-store-s3.json").read_text(encoding="utf-8"))

    assert env["OBJECT_STORE_ENABLED"] == "true"
    assert env["OBJECT_STORE_ENDPOINT"] == "http://object-store:8333"
    assert env["OBJECT_STORE_BUCKET"] == "cdnfoundry-change-log"
    assert env["OBJECT_STORE_S3_CONFIG_FILE"] == "./secrets/object-store-s3.json"
    credentials = config["identities"][0]["credentials"][0]
    assert credentials == {"accessKey": env["OBJECT_STORE_ACCESS_KEY"], "secretKey": env["OBJECT_STORE_SECRET_KEY"]}
    assert len(credentials["accessKey"]) == 64 and len(credentials["secretKey"]) == 64
    assert credentials["accessKey"] != credentials["secretKey"]
    assert stat.S_IMODE((bundles / "control-1/secrets/object-store-s3.json").stat().st_mode) == 0o640
    start = (bundles / "control-1/start.sh").read_text(encoding="utf-8")
    assert "--profile object-store" in start
    assert "chown 0:1000 secrets/object-store-s3.json" in start


def test_the_object_store_file_and_keys_stay_on_the_control_node(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    bundles = render(store, source_repo, tmp_path, mode="enabled")
    edge_env = env_values(bundles / "edge-1/.env.prod")

    assert not (bundles / "edge-1/secrets/object-store-s3.json").exists()
    assert "OBJECT_STORE_ACCESS_KEY" not in edge_env and "OBJECT_STORE_SECRET_KEY" not in edge_env


def test_auto_mode_turns_the_store_on_only_while_a_hub_node_exists(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    without = render(store, source_repo, tmp_path / "a")
    assert env_values(without / "control-1/.env.prod")["OBJECT_STORE_ENABLED"] == "false"

    with store.locked():
        assert not object_store_enabled(store.load())
    add(store, node("hub-1", "hub", "192.0.2.50"))
    with store.locked():
        assert object_store_enabled(store.load())
        Renderer(source_repo, store, tmp_path / "b").render(store.load())
    assert env_values(tmp_path / "b/control-1/.env.prod")["OBJECT_STORE_ENABLED"] == "true"


def test_disabled_mode_stays_off_even_with_a_hub(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    bundles = render(store, source_repo, tmp_path, mode="disabled", hub=True)

    assert env_values(bundles / "control-1/.env.prod")["OBJECT_STORE_ENABLED"] == "false"


def test_an_unknown_mode_is_refused(store: FleetState) -> None:  # noqa: F811
    with store.locked(), pytest.raises(ValidationError):
        store.configure_feature(store.load(), "object_store", {"mode": "sometimes"})
