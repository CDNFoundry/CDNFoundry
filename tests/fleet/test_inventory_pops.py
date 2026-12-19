"""The PoP of a host in the inventory and the rollout settings in the Fleet state."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import rollout as ro  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402


def test_an_inventory_without_pops_loads_with_each_host_as_its_own_pop(tmp_path: Path) -> None:
    store = FleetState(tmp_path)
    state = store.init({"operator_domain": "ops.example.test", "platform_domain": "cdn.example.test", "release": "v2.8.5"})
    state = store.add_node(state, {"name": "edge-1", "role": "edge", "region": "eu", "location": "fra", "public_ipv4": "192.0.2.10"})
    stored = json.loads(store.state_file.read_text())
    del stored["nodes"]["edge-1"]["pop"]  # what an inventory written before PoPs were recorded holds
    store.state_file.write_text(json.dumps(stored))
    loaded = store.load()
    assert loaded["nodes"]["edge-1"]["pop"] == "edge-1"
    state = store.update_node(loaded, "edge-1", {"pop": "fra"})
    assert state["nodes"]["edge-1"]["pop"] == "fra" and json.loads(store.state_file.read_text())["nodes"]["edge-1"]["pop"] == "fra"
    with pytest.raises(ValidationError):
        store.update_node(state, "edge-1", {"pop": "bad/pop"})


def test_rollout_settings_are_stored_in_the_features_and_validated(tmp_path: Path) -> None:
    store = FleetState(tmp_path)
    state = store.init({"operator_domain": "ops.example.test", "platform_domain": "cdn.example.test", "release": "v2.8.5"})
    assert ro.settings_of(state)["mode"] == "serial"
    state = store.configure_feature(state, "rollout", {"mode": "waves", "parallel_total": 20})
    assert ro.settings_of(store.load())["parallel_total"] == 20
    with pytest.raises(ValidationError):
        store.configure_feature(state, "rollout", {"parallel_total": 1000})


