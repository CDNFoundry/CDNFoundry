#!/usr/bin/env python3
"""Drive a rollout in waves over a simulated fleet of 330 hosts and check the two acceptance lines of the Fleet scale item.

The real Fleet engine, wave planner, bounds and health judgement run unchanged. Only the hosts are fake: every command and file
upload sleeps for the time a step of that kind takes on a real host (the table below), scaled down so the run takes about a minute.
Reported numbers are measured with a wall clock and divided by the scale, then compared with a model that uses the measured per-host
time. The model and the measurement share the step times, so this qualifies the scheduler, the bounds and the halts; it cannot
qualify the speed of real SSH, real image pulls or real hosts.

Run: python3 tests/e2e/fleet_rollout_330.py [--scale 0.02] [--json]
Needs no hosts, no Docker and no network. Exit code 0 only when every check passed.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import actions as a, rollout as ro  # noqa: E402
from cdnfoundry_fleet.ssh import Target  # noqa: E402

def _write_without_fsync(path: Path, data: Any, mode: int = 0o600) -> None:
    """The journal and the rollout record are written after every step. Their fsync costs about 25 ms here and is serialised by a lock;
    on a real host a step takes seconds, so it would not matter there but it would swamp a scaled-down simulation. Everything else is unchanged."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    temporary.replace(path)


a.atomic_json = _write_without_fsync
ro.atomic_json = _write_without_fsync

D1, D2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64
LIMIT_SECONDS = 2 * 3600
# Virtual seconds one step takes on a host. Pulls dominate: a release of about 1 GiB over a 100 Mbit/s link from a regional hub.
DRAIN_SECONDS = {"out": 345.0, "back": 20.0}  # leave DNS and wait for the TTL plus its margin, then return to DNS
STEP_SECONDS = {"pull": 45.0, "upload": 8.0, "activate": 35.0, "gate": 20.0, "provision": 3.0, "other": 1.0}


@dataclass
class R:
    code: int = 0
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0


class SimulatedHosts:
    def __init__(self, scale: float) -> None:
        self.scale = scale
        self.lock = threading.Lock()
        self.broken: set[str] = set()
        self.uploaded: list[str] = []
        self.spent: dict[str, float] = {}  # virtual seconds of steps per host
        self.active = 0
        self.peak = 0
        self.per_pop_peak = 0
        self.pops: dict[str, str] = {}
        self.active_pops: dict[str, int] = {}

    def pause(self, host: str, kind: str) -> None:
        seconds = STEP_SECONDS[kind]
        with self.lock:
            self.spent[host] = self.spent.get(host, 0.0) + seconds
        time.sleep(seconds * self.scale)

    def busy(self, host: str, enter: bool) -> None:
        with self.lock:
            pop = self.pops[host]
            delta = 1 if enter else -1
            self.active += delta
            self.active_pops[pop] = self.active_pops.get(pop, 0) + delta
            self.per_pop_peak = max(self.per_pop_peak, self.active_pops[pop])
            self.peak = max(self.peak, self.active)

    def run(self, target: Target, command: str, *, stdin=None, check=False, timeout=None) -> R:
        if "docker image inspect" in command:
            image = command.rsplit(" ", 1)[-1]
            return R(0, f"{image.split('@')[0]}@{image.split('@')[1]}\n")
        if command.startswith("docker pull"):
            self.pause(target.name, "pull")
        elif "{ ./start.sh; }" in command and ".next" in command:
            self.pause(target.name, "activate")
            if target.name in self.broken:
                self.busy(target.name, False)
                return R(1, "", "the new release did not start")
        else:
            self.pause(target.name, "other")
        return R()

    def upload_tree(self, target: Target, local: Path, remote: str, **_: Any) -> None:
        self.busy(target.name, True)  # from here to the end of its gate the host is out of the normal set
        self.pause(target.name, "upload")
        with self.lock:
            self.uploaded.append(target.name)


def fleet(serving: int, pops: int) -> dict[str, dict[str, Any]]:
    """`serving` edge hosts in `pops` PoPs over five regions, plus seven hosts that hold state: 330 hosts with the defaults."""
    nodes: dict[str, dict[str, Any]] = {}
    for index in range(serving):
        pop = f"pop-{index % pops:03d}"
        name = f"edge-{index:03d}"
        nodes[name] = {"name": name, "role": "edge", "region": f"region-{(index % pops) % 5}", "pop": pop, "enabled": True}
    for role, count in (("control", 2), ("object-store", 3), ("usage", 1), ("monitoring", 1)):
        for number in range(count):
            name = f"{role}-{number + 1}"
            nodes[name] = {"name": name, "role": role, "region": "region-0", "pop": name, "enabled": True}
    return nodes


def manifest(version: str, digest: str) -> dict[str, Any]:
    roles = {role: {"images": ["image"]} for role in ("edge", "control", "object-store", "usage", "monitoring")}
    return {"release": version, "profile": "full", "ci_passed": True, "irreversible_migration": False, "mixed_versions_ok": True,
            "images": {"image": digest}, "configs": {}, "env_images": {}, "roles": roles}


def model(waves: list[ro.Wave], nodes: dict[str, dict[str, Any]], settings: dict[str, Any], per_host: float) -> float:
    """Seconds the waves should take: for each wave, rounds of the hosts that can run together, then the soak."""
    sizes = ro.pool_sizes(nodes)
    total = 0.0
    for wave in waves:
        capacity: dict[Any, int] = {}
        for host in wave.hosts:
            key = ro.pool_key(nodes[host])
            capacity[key] = ro.pool_limit(sizes[key], int(settings["pop_share_percent"]))
        together = max(1, min(wave.parallel, int(settings["parallel_total"]), sum(min(capacity[k], sum(1 for h in wave.hosts if ro.pool_key(nodes[h]) == k)) for k in capacity)))
        total += math.ceil(len(wave.hosts) / together) * per_host + settings["soak_seconds"]
    return total


def run_rollout(scale: float, *, broken: set[str] | None = None, breach: set[str] | None = None, serving: int = 323, pops: int = 150, drain: bool = False) -> dict[str, Any]:
    nodes = fleet(serving, pops)
    settings = ro.normalize_settings({"mode": "waves"})
    hosts = SimulatedHosts(scale)
    hosts.broken = broken or set()
    hosts.pops = {n: v["pop"] for n, v in nodes.items()}
    with tempfile.TemporaryDirectory(prefix="cdnf-rollout-sim-") as tmp:
        root = Path(tmp)
        for name in nodes:
            (root / "bundles" / name).mkdir(parents=True)
            (root / "bundles" / name / "start.sh").write_text("x")
        targets = {n: Target(n, "127.0.0.1") for n in nodes}

        def gate(name: str) -> tuple[bool, str]:
            hosts.pause(name, "gate")
            hosts.busy(name, False)
            return True, ""

        def provision(name: str) -> tuple[bool, str]:
            hosts.pause(name, "provision")
            return True, ""

        class Dns:
            def out(self, name: str, _say: Any) -> tuple[bool, str]:
                time.sleep(DRAIN_SECONDS["out"] * scale)
                return True, ""

            def back(self, name: str, _say: Any) -> tuple[bool, str]:
                time.sleep(DRAIN_SECONDS["back"] * scale)
                return True, ""

        engine = a.Engine(hosts, targets, nodes, root / "bundles", a.Journal(root / "journal.json"), gate=gate, provision=provision, drain=Dns() if drain else None)
        new = manifest("2.0.1", D2)
        plan = a.plan_upgrade(nodes, manifest("2.0.0", D1), new, drain=drain)
        waves = ro.plan_waves(nodes, list(dict.fromkeys(s.node for s in plan.steps)), settings)
        record = ro.Record(root / "rollout.json")
        record.start("simulation", waves)
        readings: list[list[str]] = []

        def health(wave_hosts: list[str]) -> tuple[bool, str]:
            readings.append(list(wave_hosts))
            reading = ro.read_wave(wave_hosts, settings, lambda promql: 9.0 if breach and "5xx" in promql and breach & set(wave_hosts) else (0.2 if "5xx" in promql else None))
            return ro.judge(reading, settings)

        def sleeper(seconds: float) -> None:
            time.sleep(seconds * scale)

        started = time.monotonic()
        outcome = engine.apply_waves(plan, new, waves, settings, record, health=health, sleep=sleeper, log=lambda _m: None)
        wall = time.monotonic() - started
        wave_states = [w["state"] for w in record.load()["waves"]]
    per_host = sum(hosts.spent.values()) / max(1, len(hosts.spent))
    return {
        "hosts": len(nodes), "waves": [(w.name, len(w.hosts)) for w in waves], "ok": outcome.ok, "halted": outcome.halted,
        "failed": outcome.failed, "detail": outcome.detail, "rolled_back": outcome.rolled_back, "changed": sorted(set(hosts.uploaded)),
        "uploads": len(hosts.uploaded), "wall_seconds": wall, "measured_virtual_seconds": (wall / scale) if scale else 0.0, "model_seconds": model(waves, nodes, settings, per_host),
        "per_host_step_seconds": per_host, "peak_hosts_at_once": hosts.peak, "wave_states": wave_states,
        "pop_peak": hosts.per_pop_peak, "settings": settings, "wave_hosts": [w.hosts for w in waves],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--scale", type=float, default=0.02, help="wall seconds per simulated second (default 0.02)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    checks: list[tuple[str, bool, str]] = []
    report: dict[str, Any] = {}

    good = run_rollout(args.scale)
    report["good_release"] = {k: v for k, v in good.items() if k not in {"changed", "wave_hosts"}}
    checks.append(("a good release reaches all 330 hosts", good["ok"] and good["uploads"] == 330 and len(good["changed"]) == 330, f"{good['uploads']} hosts changed"))
    checks.append(("without leaving DNS it finishes in under two hours", good["measured_virtual_seconds"] < LIMIT_SECONDS, f"{good['measured_virtual_seconds'] / 60:.0f} min measured, {good['model_seconds'] / 60:.0f} min modelled"))
    checks.append(("no more than 12 hosts change at once", good["peak_hosts_at_once"] <= 12, f"peak {good['peak_hosts_at_once']}"))
    checks.append(("no PoP has more than one host out at once", good["pop_peak"] <= 1, f"peak {good['pop_peak']}"))

    drained = run_rollout(args.scale / 5, drain=True)
    report["good_release_leaving_dns"] = {k: v for k, v in drained.items() if k not in {"changed", "wave_hosts"}}
    checks.append(("with each PoP out of DNS for its restart it finishes in under six hours", drained["ok"] and drained["measured_virtual_seconds"] < 6 * 3600, f"{drained['measured_virtual_seconds'] / 60:.0f} min measured"))

    zero = run_rollout(0.0)  # the same rollout with every sleep removed: what the engine itself costs on this machine
    report["engine_overhead_wall_seconds"] = zero["wall_seconds"]
    checks.append(("the engine's own cost without any step time is small", zero["wall_seconds"] < 30, f"{zero['wall_seconds']:.1f} s of wall time for 330 hosts with every sleep removed"))

    canary = good["wave_hosts"][0][0]
    bad = run_rollout(args.scale, broken={canary})
    report["bad_canary"] = {k: v for k, v in bad.items() if k not in {"wave_hosts"}}
    checks.append(("a bad release halts after the canary", bad["halted"] and bad["changed"] == [canary], f"changed {bad['changed']}"))
    checks.append(("the canary is returned", bad["rolled_back"] == [canary], str(bad["rolled_back"])))

    mate = good["wave_hosts"][1][0]
    pop = run_rollout(args.scale, broken={mate})
    report["bad_first_pop"] = {k: v for k, v in pop.items() if k not in {"wave_hosts"}}
    allowed = set(good["wave_hosts"][0]) | set(good["wave_hosts"][1])
    checks.append(("a bad release halts in the first PoP", pop["halted"] and set(pop["changed"]) <= allowed, f"{len(pop['changed'])} hosts touched, all within the canary and the first PoP"))

    breach = run_rollout(args.scale, breach={canary})
    report["breached_limit"] = {k: v for k, v in breach.items() if k not in {"wave_hosts"}}
    checks.append(("an error rate over the limit halts after the canary and returns it", breach["halted"] and breach["changed"] == [canary] and breach["rolled_back"] == [canary], breach["detail"]))

    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    return 0 if all(ok for _n, ok, _d in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
