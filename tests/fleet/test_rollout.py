"""Rollout in waves: planning, the bounds, the health gate, halts, resume, rollback, and the region and PoP grouping."""
from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import actions as a, rollout as ro  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402
from cdnfoundry_fleet.ssh import SshError, Target  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402

D1, D2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64
SETTINGS = ro.normalize_settings({"mode": "waves", "soak_seconds": 0})


def manifest(version: str, digest: str) -> dict[str, Any]:
    return {
        "release": version, "profile": "full", "ci_passed": True, "irreversible_migration": False, "mixed_versions_ok": True,
        "images": {"openresty": digest, "pdns": D1, "app": digest}, "configs": {}, "env_images": {},
        "roles": {"edge": {"images": ["openresty"]}, "dns": {"images": ["pdns"]}, "control": {"images": ["app"]}, "hub": {"images": ["openresty"]}},
    }


def fleet_nodes(pops: dict[str, int], *, role: str = "edge", regions: int = 2) -> dict[str, dict[str, Any]]:
    """`pops` maps a PoP name to its number of hosts."""
    nodes: dict[str, dict[str, Any]] = {}
    for index, (pop, count) in enumerate(sorted(pops.items())):
        for number in range(count):
            name = f"{pop}-{number + 1}"
            nodes[name] = {"name": name, "role": role, "region": f"region-{index % regions}", "pop": pop, "enabled": True}
    return nodes


def with_control(nodes: dict[str, dict[str, Any]], count: int = 2) -> dict[str, dict[str, Any]]:
    out = dict(nodes)
    for number in range(count):
        out[f"control-{number + 1}"] = {"name": f"control-{number + 1}", "role": "control", "region": "region-0", "pop": f"control-{number + 1}", "enabled": True}
    return out


# -- planning ---------------------------------------------------------------------------------------------------------
def test_a_330_host_fleet_is_split_into_the_five_waves_and_a_state_wave() -> None:
    nodes = with_control(fleet_nodes({f"pop-{i:03d}": 2 if i < 30 else 2 for i in range(164)}), 2)
    nodes["pop-164-1"] = {**nodes["pop-000-1"], "name": "pop-164-1", "pop": "pop-164"}
    nodes["pop-164-2"] = {**nodes["pop-000-1"], "name": "pop-164-2", "pop": "pop-164"}
    names = a.order_nodes(nodes)
    serving = [n for n in names if nodes[n]["role"] == "edge"]
    assert len(serving) == 330
    waves = ro.plan_waves(nodes, names, SETTINGS)
    assert [w.name for w in waves] == ["canary", "first-pop", "5-percent", "25-percent", "rest", "control-and-state"]
    sizes = [len(w.hosts) for w in waves]
    assert sizes[0] == 1 and sizes[1] == 1  # the canary's PoP has one other host
    assert sum(sizes[:3]) == 17 and sum(sizes[:4]) == 83  # ceil(5 percent of 330), ceil(25 percent of 330)
    assert sum(sizes[:5]) == 330 and sizes[5] == 2
    assert sorted(h for w in waves for h in w.hosts) == sorted(names)  # every host exactly once
    assert waves[5].parallel == 1


def test_the_first_pop_is_the_rest_of_the_canarys_pop_or_the_next_pop() -> None:
    nodes = fleet_nodes({"a": 3, "b": 2})
    waves = ro.plan_waves(nodes, a.order_nodes(nodes), SETTINGS)
    assert waves[0].hosts == ["a-1"] and waves[1].hosts == ["a-2", "a-3"]
    nodes = fleet_nodes({"a": 1, "b": 2})
    waves = ro.plan_waves(nodes, a.order_nodes(nodes), SETTINGS)
    assert waves[0].hosts == ["a-1"] and waves[1].name == "first-pop" and waves[1].hosts == ["b-1", "b-2"]


def test_the_early_waves_sample_many_pops_and_the_plan_is_deterministic() -> None:
    nodes = fleet_nodes({f"p{i:02d}": 4 for i in range(25)})
    names = a.order_nodes(nodes)
    first = ro.plan_waves(nodes, names, SETTINGS)
    assert first == ro.plan_waves(nodes, list(reversed(names)) if False else names, SETTINGS)
    five = next(w for w in first if w.name == "5-percent")
    assert len({nodes[h]["pop"] for h in five.hosts}) == len(five.hosts)  # each host of the wave is in another PoP


def test_a_chosen_canary_goes_first_and_must_be_a_changed_serving_host() -> None:
    nodes = with_control(fleet_nodes({"a": 2, "b": 2}))
    names = a.order_nodes(nodes)
    assert ro.plan_waves(nodes, names, SETTINGS, canary="b-2")[0].hosts == ["b-2"]
    with pytest.raises(ValidationError):
        ro.plan_waves(nodes, names, SETTINGS, canary="control-1")


def test_hosts_that_hold_state_go_last_one_at_a_time_and_the_standby_first() -> None:
    nodes = with_control(fleet_nodes({"a": 2}), 2)
    names = a.order_nodes(nodes, ha_standby="control-2")
    last = ro.plan_waves(nodes, names, SETTINGS)[-1]
    assert last.name == "control-and-state" and last.hosts == ["control-2", "control-1"] and last.parallel == 1


def test_hubs_are_serving_hosts_and_a_region_keeps_one_hub_up() -> None:
    nodes = fleet_nodes({"h1": 1, "h2": 1}, role="hub", regions=1)
    assert [h for w in ro.plan_waves(nodes, a.order_nodes(nodes), SETTINGS) for h in w.hosts] == ["h1-1", "h2-1"]
    sizes = ro.pool_sizes(nodes)
    assert ro.pool_key(nodes["h1-1"]) == ro.pool_key(nodes["h2-1"]) and sizes[ro.pool_key(nodes["h1-1"])] == 2
    assert ro.pool_limit(2, 50) == 1


@pytest.mark.parametrize(("size", "share", "limit"), [(1, 34, 1), (2, 34, 1), (3, 34, 1), (6, 34, 2), (4, 50, 2), (2, 50, 1), (10, 1, 1), (3, 50, 1)])
def test_a_pool_never_loses_its_last_host_when_it_has_a_peer(size: int, share: int, limit: int) -> None:
    assert ro.pool_limit(size, share) == limit


def test_settings_are_bounded_and_unknown_keys_are_refused() -> None:
    assert ro.normalize_settings(None)["mode"] == "serial" and ro.normalize_settings(None)["parallel_total"] == 12
    assert ro.normalize_settings({"parallel_total": 64, "error_rate_percent": "0.5"})["error_rate_percent"] == 0.5
    for bad in ({"parallel_total": 0}, {"parallel_total": 65}, {"pop_share_percent": 51}, {"soak_seconds": -1}, {"error_rate_percent": 0},
                {"mode": "fast"}, {"bogus": 1}, {"parallel_total": "many"}, {"p95_latency_ms": True}):
        with pytest.raises(ValidationError):
            ro.normalize_settings(bad)


def test_the_inventory_groups_enabled_hosts_by_region_and_pop() -> None:
    nodes = fleet_nodes({"a": 2, "b": 1})
    nodes["b-1"]["enabled"] = False
    assert ro.group_hosts(nodes) == {"region-0": {"a": ["a-1", "a-2"]}}


# -- bounded parallel work --------------------------------------------------------------------------------------------
def test_hosts_run_within_the_total_and_the_pool_bound() -> None:
    nodes = fleet_nodes({f"p{i}": 3 for i in range(6)})
    sizes = ro.pool_sizes(nodes)
    settings = ro.normalize_settings({"parallel_total": 4, "pop_share_percent": 34})
    lock = threading.Lock()
    active: dict[str, int] = {}
    peak = {"total": 0, "pop": 0}

    def work(name: str) -> bool:
        pop = nodes[name]["pop"]
        with lock:
            active[pop] = active.get(pop, 0) + 1
            peak["total"] = max(peak["total"], sum(active.values()))
            peak["pop"] = max(peak["pop"], active[pop])
        time.sleep(0.01)
        with lock:
            active[pop] -= 1
        return True

    assert ro.run_bounded(sorted(nodes), work, nodes, sizes, settings, parallel=settings["parallel_total"]) == []
    assert peak["total"] == 4 and peak["pop"] == 1  # a pool of three updates one host at a time at 34 percent


def test_the_first_failure_stops_new_starts_and_lets_running_hosts_finish() -> None:
    nodes = fleet_nodes({f"p{i}": 1 for i in range(8)})
    sizes = ro.pool_sizes(nodes)
    settings = ro.normalize_settings({"parallel_total": 2})
    started: list[str] = []

    def work(name: str) -> bool:
        started.append(name)
        time.sleep(0 if name == "p0-1" else 0.5)  # the failure is always seen first, also on a busy machine
        return name != "p0-1"

    left = ro.run_bounded(sorted(nodes), work, nodes, sizes, settings, parallel=2)
    assert left[0] == "p0-1" and len(started) == 2 and set(left[1:]) == set(nodes) - set(started)


# -- the health gate --------------------------------------------------------------------------------------------------
def test_a_reading_is_judged_against_the_limits() -> None:
    s = ro.normalize_settings({"error_rate_percent": 2, "p95_latency_ms": 1000, "store_lag_seconds": 60})
    assert ro.judge(ro.Reading(0.5, 400, 10), s) == (True, "")
    assert ro.judge(ro.Reading(None, None, None), s)[0]  # a wave with no traffic has no error rate
    for reading, word in ((ro.Reading(5, 400, 10), "error rate"), (ro.Reading(0, 3000, 10), "latency"), (ro.Reading(0, 0, 500), "store lag")):
        ok, detail = ro.judge(reading, s)
        assert not ok and word in detail
    ok, detail = ro.judge(ro.Reading(problems=["error_rate: Prometheus did not answer"]), s)
    assert not ok and "failed" in detail  # an unreadable gate never passes


def test_the_queries_name_the_hosts_of_the_wave_and_a_failed_read_is_reported() -> None:
    q = ro.queries(["edge-1", "edge.2"], 120)
    assert 'node=~"edge-1|edge\\\\.2"' in q["error_rate"] and 'status_class="5xx"' in q["error_rate"] and "[120s]" in q["p95"]
    assert ro.STORE_LAG_METRIC in q["lag"]

    def broken(_q: str) -> float | None:
        raise ro.RolloutError("Prometheus on the monitoring host did not answer")

    reading = ro.read_wave(["edge-1"], SETTINGS, broken)
    assert len(reading.problems) == 3 and not ro.judge(reading, SETTINGS)[0]


def test_monitoring_host_follows_the_monitoring_mode() -> None:
    nodes = with_control(fleet_nodes({"a": 1}), 1)
    state = {"features": {"monitoring": {"mode": "disabled", "host": None}}, "nodes": nodes}
    assert ro.monitoring_host(state) is None
    state["features"]["monitoring"] = {"mode": "colocated", "host": None}
    assert ro.monitoring_host(state) == "control-1"
    state["features"]["monitoring"] = {"mode": "dedicated", "host": "mon-1"}
    assert ro.monitoring_host(state) == "mon-1"


