"""The change log's private object store: the keys, the S3 configuration file, and who receives them."""
from __future__ import annotations

import json
import stat
from pathlib import Path

import yaml

from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState


def render(store: FleetState, repo: Path, tmp_path: Path) -> Path:  # noqa: F811
    compose_path = repo / "compose.prod.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    compose["services"]["core"]["environment"].update({name: f"${{{name}:?required}}" for name in (
        "OBJECT_STORE_ENDPOINT", "OBJECT_STORE_ACCESS_KEY", "OBJECT_STORE_SECRET_KEY", "OBJECT_STORE_BUCKET")})
    compose["services"]["object-store"] = {"image": "store:1", "profiles": ["control"], "volumes": ["${OBJECT_STORE_S3_CONFIG_FILE:?required}:/run/secrets/object-store-s3.json:ro"]}
    compose_path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("edge-1", "edge", "192.0.2.30"))
    with store.locked():
        Renderer(repo, store, tmp_path / "bundles").render(store.load())
    return tmp_path / "bundles"


def test_control_node_gets_the_object_store_keys_and_one_identity(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    bundles = render(store, source_repo, tmp_path)
    env = env_values(bundles / "control-1/.env.prod")
    config = json.loads((bundles / "control-1/secrets/object-store-s3.json").read_text(encoding="utf-8"))

    assert env["OBJECT_STORE_ENDPOINT"] == "http://object-store:8333"
    assert env["OBJECT_STORE_BUCKET"] == "cdnfoundry-change-log"
    assert env["OBJECT_STORE_S3_CONFIG_FILE"] == "./secrets/object-store-s3.json"
    credentials = config["identities"][0]["credentials"][0]
    assert credentials == {"accessKey": env["OBJECT_STORE_ACCESS_KEY"], "secretKey": env["OBJECT_STORE_SECRET_KEY"]}
    assert len(credentials["accessKey"]) == 64 and len(credentials["secretKey"]) == 64
    assert credentials["accessKey"] != credentials["secretKey"]
    mode = stat.S_IMODE((bundles / "control-1/secrets/object-store-s3.json").stat().st_mode)
    assert mode == 0o640


def test_the_object_store_file_stays_on_the_control_node_and_its_permissions_are_set_on_activation(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    bundles = render(store, source_repo, tmp_path)

    assert not (bundles / "edge-1/secrets/object-store-s3.json").exists()
    assert "chown 0:1000 secrets/object-store-s3.json" in (bundles / "control-1/start.sh").read_text(encoding="utf-8")
