#!/usr/bin/env python3
"""How the replicated DNS distribution behaves as the zone count grows, on real software.

One hidden primary (PowerDNS LMDB plus Lightning Stream), an object store, and a few real DNS nodes. Zones are loaded in
steps. After each step the script records the load rate, the size of the primary's database and of the newest snapshots,
how long a new node needs to serve the newest zone, and how long a record change takes to reach every node.

Lightning Stream copies whole snapshots of each database, not per-zone differences, so the size of a snapshot and the time to
apply it grow with the zone count. The numbers this script prints are measurements at the sizes the host could hold; an
extrapolation to a larger size is labelled as one by whoever quotes it.

Usage: python3 tests/e2e/dns_lightning_scale.py --steps 5000,20000,50000 --records 10 --nodes 3
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import dns_lightning_lab as lab  # noqa: E402


def snapshot_sizes(env: lab.Lab, primary: str) -> dict[str, float]:
    stream = primary.replace("-pdns", "-stream")
    sizes: dict[str, float] = {}
    request = lab.urllib.request.Request(f"http://{env.address(stream)}:8500/metrics")
    with lab.urllib.request.urlopen(request, timeout=10) as response:
        for line in response.read().decode().splitlines():
            if line.startswith("lightningstream_syncer_snapshots_generated_last_size_bytes{"):
                name = line.split('lmdb="')[1].split('"')[0]
                sizes[name] = float(line.rsplit(" ", 1)[1])
    return sizes


def database_bytes(env: lab.Lab, container: str) -> int:
    out = lab.docker("exec", container, "sh", "-c", "du -sb /var/lib/powerdns-lmdb | cut -f1").stdout.strip()
    return int(out or 0)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--steps", default="5000,20000")
    parser.add_argument("--records", type=int, default=10, help="records per zone, SOA and NS included")
    parser.add_argument("--nodes", type=int, default=3)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--trials", type=int, default=6)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    lab.build_lightning_stream_image()
    env = lab.Lab("cdnf-lsscale", "10.89.0.0/16", "fd89:15::/64")
    report: list[dict[str, object]] = []
    try:
        env.up()
        env.start_store()
        primary = env.start_primary(pdns_memory="4g", stream_memory="4g")
        nodes = [env.start_node(index, pdns_memory="2g", stream_memory="2g") for index in range(args.nodes)]
        loaded = 0
        for step in (int(item) for item in args.steps.split(",")):
            row: dict[str, object] = {"zones": step}
            row["load"] = env.create_zones(primary, loaded, step - loaded, args.records, args.workers)
            loaded = step
            last = f"z{step - 1}.example.test."
            began = time.time()
            reached = env.time_to_answer(nodes, f"h0.{last}", f"10.{((step - 1) >> 8) & 255}.{(step - 1) & 255}.1", began, limit=1800)
            row["newest_zone_reaches_every_node_seconds"] = {key: (round(value, 1) if value else None) for key, value in reached.items()}
            time.sleep(3)
            row["snapshot_bytes"] = snapshot_sizes(env, primary)
            row["primary_database_bytes"] = database_bytes(env, env.name("primary", "stream"))
            seconds: list[float] = []
            for trial in range(args.trials):
                value = f"192.0.2.{trial + 20}"
                began = time.time()
                env.set_record(primary, last, f"h0.{last}", value)
                result = env.time_to_answer(nodes, f"h0.{last}", value, began, limit=600)
                seconds.extend(v for v in result.values() if v is not None)
                if any(v is None for v in result.values()):
                    row["missed_change"] = True
            if seconds:
                row["change_to_nodes_seconds"] = {"samples": len(seconds), "p50": round(lab.percentile(seconds, 0.5), 2), "p95": round(lab.percentile(seconds, 0.95), 2), "max": round(max(seconds), 2)}
            # A new node has to fill itself from the store.
            began = time.time()
            extra = env.start_node(len(env.nodes))
            fill = env.time_to_answer([extra], f"h0.{last}", f"192.0.2.{args.trials + 19}", began, limit=3600)
            row["new_node_fills_seconds"] = round(fill[extra], 1) if fill[extra] else None
            report.append(row)
            print(json.dumps(row), flush=True)
            lab.docker("rm", "-fv", extra, extra.replace("-pdns", "-stream"), check=False)
            env.nodes.remove(extra)
    finally:
        if not args.keep:
            env.cleanup()
    print(json.dumps({"status": "passed", "steps": report}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
