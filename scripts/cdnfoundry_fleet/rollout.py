"""Rollout in waves: how a release reaches many hosts without putting a bad release on all of them.

A wave is a list of hosts that change together. The serving hosts (DNS, edge, DNS and edge, hub) go in five waves: one
canary host, the rest of its PoP, then enough other hosts to reach 5 percent, 25 percent, and finally all of them. The
hosts that hold state (usage database, object store, control, monitoring) form one last wave that changes one host at a
time, in the order of the one-host-at-a-time upgrade (the HA standby of the control plane before its active node).

Inside a wave, hosts run side by side within two bounds: a total, and a share of each pool. A pool is the hosts of one
role in one PoP (the hubs of one region for hubs). The share bound never takes the last host of a pool of two or more out
of service. After every wave Fleet waits a soak period, then reads the error rate, the latency, and the lag of the hosts
that changed. A reading over a limit halts the rollout: the wave that breached is returned to the previous release, the
earlier waves stay as they are, and no later host is touched.

Everything here is pure or takes its inputs as arguments, so the planner, the limits, and the gate are tested without hosts.
"""
from __future__ import annotations

import math
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import ha
from .common import FleetError, ValidationError, atomic_json, load_json, utc_now

SERVING_ROLES = ("dns", "dns-edge", "edge", "hub")
CORE_ROLES = ("usage", "object-store", "database", "clickhouse-keeper", "clickhouse", "control", "application", "observability", "monitoring")
ROLLOUT_MODES = ("serial", "waves")
WAVE_FRACTIONS = (5, 25)  # cumulative share of the serving hosts after the third and the fourth wave

# name: (default, smallest, largest). Defaults keep a 330 host release inside two hours (see docs/operations/fleet-rollout.md).
SETTINGS: dict[str, tuple[float, float, float]] = {
    "parallel_total": (12, 1, 64),
    "pop_share_percent": (34, 1, 50),
    "soak_seconds": (120, 0, 3600),
    "error_rate_percent": (2.0, 0.1, 100),
    "p95_latency_ms": (2000, 50, 60000),
    "store_lag_seconds": (120, 5, 3600),
}
INTEGER_SETTINGS = {"parallel_total", "pop_share_percent", "soak_seconds", "p95_latency_ms", "store_lag_seconds"}
# The Prometheus metric that carries the lag of a host's runtime store. It is the age of the last heartbeat until the edge agent publishes a store lag of its own.
STORE_LAG_METRIC = "cdnfoundry_edge_heartbeat_age_seconds"


class RolloutError(FleetError):
    pass


def default_settings() -> dict[str, Any]:
    return {"mode": "serial", "drain": True, **{key: (int(low[0]) if key in INTEGER_SETTINGS else low[0]) for key, low in SETTINGS.items()}}


def normalize_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """The rollout settings with every value checked against its bounds. An unknown key or a value out of bounds is refused."""
    raw = dict(raw or {})
    out = default_settings()
    mode = raw.pop("mode", out["mode"])
    if mode not in ROLLOUT_MODES:
        raise ValidationError(f"Invalid rollout mode: {mode!r}; use one of {', '.join(ROLLOUT_MODES)}")
    out["mode"] = mode
    drain = raw.pop("drain", out["drain"])
    if not isinstance(drain, bool):
        raise ValidationError("Rollout setting drain must be true or false")
    out["drain"] = drain
    for key, value in raw.items():
        if key not in SETTINGS:
            raise ValidationError(f"Unknown rollout setting: {key}")
        default, low, high = SETTINGS[key]
        try:
            number = int(value) if key in INTEGER_SETTINGS else float(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"Rollout setting {key} must be a number") from exc
        if isinstance(value, bool) or not (low <= number <= high):
            raise ValidationError(f"Rollout setting {key} must be between {low:g} and {high:g}")
        out[key] = number
    return out


def settings_of(state: dict[str, Any]) -> dict[str, Any]:
    return normalize_settings(state.get("features", {}).get("rollout"))


# -- inventory grouping -----------------------------------------------------------------------------------------------
def group_of(node: dict[str, Any]) -> tuple[str, str]:
    return node["region"], node.get("pop") or node["name"]


def group_hosts(nodes: dict[str, dict[str, Any]]) -> dict[str, dict[str, list[str]]]:
    """Enabled hosts by region and PoP: {region: {pop: [host, ...]}}, every level sorted."""
    grouped: dict[str, dict[str, list[str]]] = {}
    for name, node in sorted(nodes.items()):
        if not node.get("enabled", True):
            continue
        region, pop = group_of(node)
        grouped.setdefault(region, {}).setdefault(pop, []).append(name)
    return {region: dict(sorted(pops.items())) for region, pops in sorted(grouped.items())}


def pool_key(node: dict[str, Any]) -> tuple[str, str, str]:
    """The hosts that must not all be out at once: one role in one PoP. Hubs serve a region, so a hub's pool is its region."""
    if node["role"] == "hub":
        return ("region", node["region"], "hub")
    return ("pop", node.get("pop") or node["name"], node["role"])


def pool_sizes(nodes: dict[str, dict[str, Any]]) -> dict[tuple[str, str, str], int]:
    sizes: dict[tuple[str, str, str], int] = {}
    for node in nodes.values():
        if node.get("enabled", True):
            key = pool_key(node)
            sizes[key] = sizes.get(key, 0) + 1
    return sizes


def pool_limit(size: int, share_percent: int) -> int:
    """How many hosts of a pool may update at once: the share, at least one, and never the whole pool when it has a peer."""
    limit = max(1, size * share_percent // 100)
    return min(limit, size - 1) if size >= 2 else 1


# -- planning ---------------------------------------------------------------------------------------------------------
@dataclass
class Wave:
    name: str
    hosts: list[str]
    parallel: int  # the most hosts of this wave that run at once, before the pool bounds

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "hosts": list(self.hosts), "parallel": self.parallel}


def _spread(hosts: list[str], nodes: dict[str, dict[str, Any]]) -> list[str]:
    """Hosts one PoP at a time in turn, so an early wave samples many PoPs and regions instead of filling one."""
    queues: dict[tuple[str, str], list[str]] = {}
    for name in hosts:
        queues.setdefault(group_of(nodes[name]), []).append(name)
    ordered = [queues[key] for key in sorted(queues)]
    out: list[str] = []
    while any(ordered):
        for queue in ordered:
            if queue:
                out.append(queue.pop(0))
    return out


def plan_waves(nodes: dict[str, dict[str, Any]], names: list[str], settings: dict[str, Any], *, canary: str | None = None) -> list[Wave]:
    """Split the hosts an update changes (`names`, already in upgrade order) into waves. Pure and deterministic."""
    serving = [n for n in names if nodes[n]["role"] in SERVING_ROLES]
    core = [n for n in names if nodes[n]["role"] in CORE_ROLES]
    waves: list[Wave] = []
    total_parallel = int(settings["parallel_total"])
    if serving:
        if canary is not None and canary not in serving:
            raise ValidationError(f"{canary} is not a serving host this update changes")
        # A host that carries traffic is the better first test: prefer an edge, then any serving host, in PoP order.
        by_pop = sorted(serving, key=lambda n: (group_of(nodes[n]), n))
        first = canary or next((n for n in by_pop if nodes[n]["role"] in {"edge", "dns-edge"}), by_pop[0])
        waves.append(Wave("canary", [first], 1))
        rest = [n for n in serving if n != first]
        pop = group_of(nodes[first])
        mates = [n for n in rest if group_of(nodes[n]) == pop]
        if not mates and rest:
            next_pop = min(group_of(nodes[n]) for n in rest)
            mates = [n for n in rest if group_of(nodes[n]) == next_pop]
        if mates:
            waves.append(Wave("first-pop", mates, total_parallel))
        rest = _spread([n for n in rest if n not in mates], nodes)
        reached = 1 + len(mates)
        for index, percent in enumerate(WAVE_FRACTIONS):
            take = max(0, math.ceil(len(serving) * percent / 100) - reached)
            chunk, rest = rest[:take], rest[take:]
            if chunk:
                waves.append(Wave(f"{percent}-percent", chunk, total_parallel))
                reached += len(chunk)
        if rest:
            waves.append(Wave("rest", rest, total_parallel))
    if core:
        waves.append(Wave("control-and-state", core, 1))
    return waves


def remaining_waves(record: dict[str, Any] | None, names: list[str]) -> list[Wave] | None:
    """The waves of a held rollout when every host still to change sits in one that has not passed; None means plan them again."""
    if not record:
        return None
    open_hosts = {h for w in record["waves"] if w["state"] != "passed" for h in w["hosts"]}
    if not set(names) <= open_hosts:
        return None
    return [Wave(w["name"], list(w["hosts"]), w["parallel"]) for w in record["waves"]]


def describe_waves(waves: list[Wave], nodes: dict[str, dict[str, Any]], settings: dict[str, Any]) -> list[str]:
    out = [f"  rollout in {len(waves)} waves; up to {settings['parallel_total']} hosts at a time and {settings['pop_share_percent']} percent of a pool; "
           f"{settings['soak_seconds']}s soak after each wave"]
    for number, wave in enumerate(waves, 1):
        pops = sorted({group_of(nodes[n])[1] for n in wave.hosts})
        shown = ", ".join(wave.hosts[:6]) + (f" and {len(wave.hosts) - 6} more" if len(wave.hosts) > 6 else "")
        out.append(f"  wave {number} ({wave.name}): {len(wave.hosts)} host{'s' if len(wave.hosts) != 1 else ''} in {len(pops)} PoP{'s' if len(pops) != 1 else ''}: {shown}")
    return out


# -- bounded parallel execution ---------------------------------------------------------------------------------------
def run_bounded(hosts: list[str], work: Callable[[str], bool], nodes: dict[str, dict[str, Any]], sizes: dict[tuple[str, str, str], int],
                settings: dict[str, Any], *, parallel: int, stop: Callable[[], bool] = lambda: False) -> list[str]:
    """Run `work(host)` for the hosts of one wave, a few at a time, and return the hosts that did not succeed or were not started.

    A host starts only when fewer than `parallel` hosts run and its pool has room under `pool_limit`. The first failure, or `stop()`,
    stops new starts; the hosts already running finish. Returns the failed hosts followed by the hosts left untouched.
    """
    running: dict[Any, str] = {}
    in_pool: dict[tuple[str, str, str], int] = {}
    pending = list(hosts)
    failed: list[str] = []
    bound = max(1, min(parallel, int(settings["parallel_total"])))
    with ThreadPoolExecutor(max_workers=bound) as pool:
        while True:
            halted = bool(failed) or stop()
            if not halted:
                for name in list(pending):
                    if len(running) >= bound:
                        break
                    key = pool_key(nodes[name])
                    if in_pool.get(key, 0) >= pool_limit(sizes.get(key, 1), int(settings["pop_share_percent"])):
                        continue
                    pending.remove(name)
                    in_pool[key] = in_pool.get(key, 0) + 1
                    running[pool.submit(work, name)] = name
            if not running:
                if pending and not halted:
                    raise RolloutError("No host of the wave can start under the pool bounds")
                break
            done, _ = wait(set(running), return_when=FIRST_COMPLETED)
            for future in done:
                name = running.pop(future)
                in_pool[pool_key(nodes[name])] -= 1
                try:
                    ok = future.result()
                except BaseException:
                    ok = False
                if not ok:
                    failed.append(name)
    return failed + pending


# -- the record of a rollout that is not finished ---------------------------------------------------------------------
class Record:
    """What a rollout has done, kept so that a stopped or halted rollout can resume or be rolled back from another process."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> dict[str, Any] | None:
        return load_json(self.path) if self.path.exists() else None

    def start(self, manifest_digest: str, waves: list[Wave], *, kind: str = "release") -> dict[str, Any]:
        data = self.load()
        same = bool(data) and data["manifest"] == manifest_digest
        if same and [w["hosts"] for w in data["waves"]] == [w.hosts for w in waves]:
            data["halted"] = None
            self._save(data)
            return data
        # New waves for the same target keep the list of hosts already changed, so a rollback still returns them.
        data = {"kind": kind, "manifest": manifest_digest, "started_at": utc_now(), "halted": None,
                "waves": [{**w.as_dict(), "state": "pending", "detail": ""} for w in waves], "changed": data["changed"] if same else []}
        self._save(data)
        return data

    def mark(self, index: int, state: str, detail: str = "") -> None:
        with self._lock:
            data = self.load() or {}
            data["waves"][index]["state"], data["waves"][index]["detail"] = state, detail
            if state == "halted":
                data["halted"] = {"wave": data["waves"][index]["name"], "detail": detail, "at": utc_now()}
            self._save(data)

    def changed(self, host: str, present: bool) -> None:
        with self._lock:
            data = self.load() or {}
            hosts = [h for h in data.get("changed", []) if h != host]
            data["changed"] = hosts + ([host] if present else [])
            self._save(data)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(self.path, data, 0o600)


# -- the health gate between waves ------------------------------------------------------------------------------------
@dataclass
class Reading:
    error_rate_percent: float | None = None
    p95_latency_ms: float | None = None
    store_lag_seconds: float | None = None
    problems: list[str] = field(default_factory=list)  # a measurement that could not be read


def host_matcher(hosts: list[str]) -> str:
    import re

    # The matcher sits inside a PromQL string: a regex backslash is written twice, and `-` needs no escape.
    return "|".join(re.escape(h).replace("\\-", "-").replace("\\", "\\\\") for h in hosts)


def queries(hosts: list[str], window: int) -> dict[str, str]:
    """PromQL for the hosts of a wave. Edge metrics carry the `node` label of the scrape, the heartbeat carries `pop`."""
    match = host_matcher(hosts)
    sel = f'node=~"{match}"'
    return {
        "error_rate": f'100 * sum(rate(cdnf_edge_requests_total{{{sel},status_class="5xx"}}[{window}s])) / sum(rate(cdnf_edge_requests_total{{{sel}}}[{window}s]))',
        "p95": f'1000 * histogram_quantile(0.95, sum by (le) (rate(cdnf_edge_request_duration_seconds_bucket{{{sel}}}[{window}s])))',
        "lag": f'max({STORE_LAG_METRIC}{{pop=~"{match}"}})',
    }


def read_wave(hosts: list[str], settings: dict[str, Any], query: Callable[[str], float | None]) -> Reading:
    """Read the three limits for the hosts of a wave. `query` returns None when Prometheus has no value."""
    window = max(60, min(900, int(settings["soak_seconds"]) or 60))
    reading = Reading()
    for key, attribute in (("error_rate", "error_rate_percent"), ("p95", "p95_latency_ms"), ("lag", "store_lag_seconds")):
        try:
            value = query(queries(hosts, window)[key])
        except FleetError as exc:
            reading.problems.append(f"{key}: {exc}")
            continue
        if value is not None and not math.isnan(value):
            setattr(reading, attribute, value)
    return reading


def judge(reading: Reading, settings: dict[str, Any]) -> tuple[bool, str]:
    """Pass or fail a reading against the limits. A value that is absent passes (a wave with no traffic has no error rate); a read that failed does not."""
    if reading.problems:
        return False, "the health reading failed: " + "; ".join(reading.problems)
    breaches: list[str] = []
    if reading.error_rate_percent is not None and reading.error_rate_percent > settings["error_rate_percent"]:
        breaches.append(f"error rate {reading.error_rate_percent:.2f} percent is over the limit of {settings['error_rate_percent']} percent")
    if reading.p95_latency_ms is not None and reading.p95_latency_ms > settings["p95_latency_ms"]:
        breaches.append(f"95th percentile latency {reading.p95_latency_ms:.0f} ms is over the limit of {settings['p95_latency_ms']} ms")
    if reading.store_lag_seconds is not None and reading.store_lag_seconds > settings["store_lag_seconds"]:
        breaches.append(f"store lag {reading.store_lag_seconds:.0f} s is over the limit of {settings['store_lag_seconds']} s")
    return (not breaches), "; ".join(breaches)


def monitoring_host(state: dict[str, Any]) -> str | None:
    """The host that runs Prometheus, or None when monitoring is off."""
    feature = state["features"]["monitoring"]
    nodes = state["nodes"]
    if feature["mode"] == "dedicated":
        return feature.get("host")
    if feature["mode"] == "colocated":
        owner = ha.telemetry_owner(state)
        if owner:
            return owner
        return next((n for n, node in sorted(nodes.items()) if node["role"] == "control" and node.get("enabled", True)), None)
    return None
