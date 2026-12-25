#!/usr/bin/env python3
"""The replicated DNS distribution on real software: one hidden primary (PowerDNS with the LMDB backend), an object store, and
several DNS nodes, each a real PowerDNS plus a real Lightning Stream, with DNSdist in front of one node.

It checks that zones and record changes reach every node (IPv4 and IPv6, UDP and TCP), measures how long a change takes to
reach every node, that a deletion reaches them, that a node keeps answering its last valid data while the object store is
unreachable or holds a snapshot it cannot load, that a replacement node fills itself, and that the DNSdist packet cache is
bounded (off by default, never caches ACME challenge names, keeps client networks apart).

Usage: python3 tests/e2e/dns_lightning_stream.py [--nodes 6] [--zones 300]
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import dns_lightning_lab as lab  # noqa: E402

PROPAGATION_BOUND_P95 = 5.0


def dnsdist_conf(directory: pathlib.Path, cache_entries: int) -> pathlib.Path:
    text = (lab.ROOT / "docker/dnsdist/dnsdist.conf").read_text()
    # One load generator per client address would be truncated by the per-source rule; the lab uses a few addresses only.
    path = directory / "dnsdist.conf"
    # The lab listens on both address families (an IPv4 and an IPv6 socket); in production Docker publishes the IPv6 port to the IPv4 listener.
    path.write_text(text.replace("setLocal('0.0.0.0:53')", "setLocal('0.0.0.0:53')\naddLocal('[::]:53')", 1))
    path.chmod(0o644)
    return path


def dnsdist_counters(address: str) -> dict[str, float]:
    with urllib.request.urlopen(f"http://{address}:8083/metrics", timeout=5) as response:
        text = response.read().decode()
    counters: dict[str, float] = {}
    for line in text.splitlines():
        match = re.match(r"^(dnsdist_[a-z_]+)(?:\{[^}]*\})? ([0-9.e+]+)$", line)
        if match:
            counters[match.group(1)] = counters.get(match.group(1), 0.0) + float(match.group(2))
    return counters


def client_query(env: lab.Lab, source_ip: str, server: str, name: str, qtype: str) -> list[str]:
    program = ("import sys,json; sys.path.insert(0,'/e2e'); import dns_lightning_lab as l; "
               f"print(json.dumps(l.query('{server}', '{name}', '{qtype}', timeout=3)))")
    result = lab.docker("run", "--rm", "--network", env.network, "--ip", source_ip, "-v", f"{lab.ROOT / 'tests/e2e'}:/e2e:ro", "python:3.13-alpine", "python3", "-c", program)
    return json.loads(result.stdout)["answers"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nodes", type=int, default=6)
    parser.add_argument("--zones", type=int, default=300)
    parser.add_argument("--trials", type=int, default=20)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    lab.build_lightning_stream_image()
    env = lab.Lab("cdnf-lsstream", "10.88.0.0/16", "fd88:15::/64")
    results: dict[str, object] = {}
    try:
        env.up()
        env.start_store()
        primary = env.start_primary()
        nodes = [env.start_node(index, alias="pdns-auth" if index == 0 else None) for index in range(args.nodes)]
        results["load"] = env.create_zones(primary, 0, args.zones, 8)
        zone = "z7.example.test."

        # 1. Every node serves the zones, over IPv4 and IPv6, UDP and TCP.
        started = time.time()
        reached = env.time_to_answer(nodes, f"h0.{zone}", "10.0.7.1", started, limit=90)
        assert all(value is not None for value in reached.values()), f"a node never received the zone: {reached}"
        for node in nodes:
            for tcp in (False, True):
                assert lab.query(env.address(node), f"h0.{zone}", "A", tcp=tcp)["answers"] == ["10.0.7.1"], (node, tcp)
            v6 = env.address(node, 6)
            assert v6, "the lab network gave the node no IPv6 address"
            assert lab.query(v6, f"www.{zone}", "AAAA", timeout=3)["answers"] == ["2001:db8::7"], node
            assert lab.query(v6, f"www.{zone}", "AAAA", tcp=True, timeout=3)["answers"] == ["2001:db8::7"], node
        results["first_zone_to_every_node_seconds"] = round(max(v for v in reached.values() if v is not None), 2)

        # 2. A record change reaches every node; the bound is the acceptance bound for the 95th percentile.
        seconds: list[float] = []
        for trial in range(args.trials):
            value = f"192.0.2.{trial + 10}"
            began = time.time()
            env.set_record(primary, zone, f"h0.{zone}", value)
            result = env.time_to_answer(nodes, f"h0.{zone}", value, began)
            assert all(v is not None for v in result.values()), f"change {trial} did not reach every node: {result}"
            seconds.extend(v for v in result.values() if v is not None)
        results["change_to_nodes_seconds"] = {"samples": len(seconds), "p50": round(lab.percentile(seconds, 0.5), 2),
                                              "p95": round(lab.percentile(seconds, 0.95), 2), "max": round(max(seconds), 2)}
        assert lab.percentile(seconds, 0.95) <= PROPAGATION_BOUND_P95, f"p95 {lab.percentile(seconds, 0.95):.2f}s exceeds {PROPAGATION_BOUND_P95}s"

        # 3. A deleted record and a deleted zone disappear from every node.
        status, _ = env.api(primary, "PATCH", f"/zones/{zone}", {"rrsets": [{"name": f"h1.{zone}", "type": "A", "changetype": "DELETE"}]})
        assert status == 204
        assert env.api(primary, "DELETE", "/zones/z8.example.test.")[0] == 204
        deadline = time.time() + 30
        while time.time() < deadline:
            gone = all(not env.answer(node, f"h1.{zone}") and lab.query(env.address(node), "h0.z8.example.test.", "A")["rcode"] in (2, 5) for node in nodes)
            if gone:
                break
            time.sleep(0.2)
        assert gone, "a deletion did not reach every node"

        # 4. The object store is unreachable: nodes keep answering their last valid data, writes queue on the primary, and
        # everything arrives when the store is back.
        store = env.name("store")
        lab.docker("pause", store)
        env.set_record(primary, zone, f"h0.{zone}", "192.0.2.200")
        time.sleep(8)
        assert all(env.answer(node, f"h0.{zone}") == [f"192.0.2.{args.trials + 9}"] for node in nodes), "a node lost its data while the store was unreachable"
        lab.docker("unpause", store)
        began = time.time()
        recovered = env.time_to_answer(nodes, f"h0.{zone}", "192.0.2.200", began, limit=90)
        assert all(v is not None for v in recovered.values()), f"nodes did not catch up after the store returned: {recovered}"
        results["catch_up_after_store_outage_seconds"] = round(max(v for v in recovered.values() if v is not None), 2)

        # 5. A snapshot that cannot be loaded does not damage a node: it keeps its last valid data. The garbage is a newer
        # snapshot of an instance that never existed, written straight into the bucket.
        filer = f"http://{env.address(store)}:8888/buckets/{lab.BUCKET}"
        garbage = "main__rogue__20991231-235959-000000000__GX.pb.gz"
        request = urllib.request.Request(f"{filer}/{garbage}", data=b"this is not a snapshot", method="PUT")
        urllib.request.urlopen(request, timeout=10).read()
        env.set_record(primary, zone, f"h0.{zone}", "192.0.2.201")
        time.sleep(8)
        served = [env.answer(node, f"h0.{zone}") for node in nodes]
        assert all(answer in (["192.0.2.200"], ["192.0.2.201"]) for answer in served), f"a node stopped answering with a corrupt snapshot present: {served}"
        results["corrupt_snapshot"] = "every node kept answering" + (" and applied the later change" if all(answer == ["192.0.2.201"] for answer in served) else " with its last valid data")
        urllib.request.urlopen(urllib.request.Request(f"{filer}/{garbage}", method="DELETE"), timeout=10).read()
        env.set_record(primary, zone, f"h0.{zone}", "192.0.2.202")
        again = env.time_to_answer(nodes, f"h0.{zone}", "192.0.2.202", time.time(), limit=90)
        assert all(v is not None for v in again.values()), f"nodes did not recover after the bad snapshot was removed: {again}"

        # 6. A replacement node fills itself from the object store alone.
        fresh = env.start_node(args.nodes)
        filled = env.time_to_answer([fresh], f"h0.{zone}", "192.0.2.202", time.time(), limit=120)
        assert filled[fresh] is not None, "a new node did not fill itself"
        assert lab.query(env.address(fresh), "h0.z250.example.test.", "A")["answers"] == ["10.0.250.1"] if args.zones > 250 else True
        results["new_node_fills_seconds"] = round(filled[fresh], 2)

        # 7. DNSdist in front of node 0: IPv4 and IPv6, UDP and TCP, with and without the packet cache.
        results["dnsdist"] = check_dnsdist(env, nodes[0], zone)
        results["status"] = "passed"
    finally:
        if not args.keep:
            env.cleanup()
    print(json.dumps(results, indent=2))
    return 0


def check_dnsdist(env: lab.Lab, node: str, zone: str) -> dict:
    out: dict[str, object] = {}
    conf = dnsdist_conf(env.directory, 0)
    for cache in (0, 20000):
        name = env.name("dnsdist", str(cache))
        lab.docker("run", "-d", "--name", name, "--network", env.network, "-e", f"DNSDIST_PACKET_CACHE_ENTRIES={cache}", "-e", "DNSDIST_PACKET_CACHE_MAX_TTL=3",
                   "-v", f"{conf}:/etc/dnsdist/dnsdist.conf:ro", "--entrypoint", "/usr/local/bin/dnsdist", lab.DNSDIST_IMAGE, "--supervised", "--disable-syslog")
        address = env.address(name)
        deadline = time.time() + 40
        while time.time() < deadline:
            try:
                if lab.query(address, f"h0.{zone}", "A", timeout=1)["answers"]:
                    break
            except OSError:
                pass
            time.sleep(0.5)
        try:
            answers = lab.query(address, f"h0.{zone}", "A")["answers"]
        except OSError:
            raise AssertionError("DNSdist did not answer:\n" + (lambda r: r.stdout[-1500:] + r.stderr[-1500:])(lab.docker("logs", name, check=False))) from None
        assert answers == ["192.0.2.202"], f"DNSdist (cache {cache}) answered {answers}"
        assert lab.query(address, f"h0.{zone}", "A", tcp=True)["answers"] == ["192.0.2.202"]
        v6 = env.address(name, 6)
        assert lab.query(v6, f"www.{zone}", "AAAA", timeout=3)["answers"] == ["2001:db8::7"], "an IPv6 query through DNSdist failed"
        before = dnsdist_counters(address)
        for _ in range(50):
            lab.query(address, f"h0.{zone}", "A")
        after = dnsdist_counters(address)
        hits = after.get("dnsdist_cache_hits", 0) - before.get("dnsdist_cache_hits", 0)
        out[f"cache_{cache}_hits_of_50"] = hits
        if cache == 0:
            assert hits == 0, "the packet cache is off by default and must not answer"
            lab.docker("rm", "-fv", name)
            continue
        assert hits >= 45, f"the packet cache answered only {hits} of 50 repeated queries"
        # A cached answer expires within the ceiling: the next change shows within maxTTL after the nodes have it.
        env.set_record(env.name("primary", "pdns"), zone, f"h0.{zone}", "192.0.2.203")
        began = time.time()
        shown = env.time_to_answer([name], f"h0.{zone}", "192.0.2.203", began, limit=30)
        assert shown[name] is not None, "a change never showed through the packet cache"
        out["change_through_cache_seconds"] = round(shown[name], 2)
        assert shown[name] <= 3 + 6, "the packet cache held an answer far past its ceiling"
        # ACME challenge names are never cached.
        env.api(env.name("primary", "pdns"), "PATCH", f"/zones/{zone}", {"rrsets": [{"name": f"_acme-challenge.{zone}", "type": "TXT", "ttl": 30, "changetype": "REPLACE", "records": [{"content": "\"one\"", "disabled": False}]}]})
        deadline = time.time() + 30
        while time.time() < deadline and lab.query(address, f"_acme-challenge.{zone}", "TXT")["answers"] != ["one"]:
            time.sleep(0.1)
        for _ in range(5):
            lab.query(address, f"_acme-challenge.{zone}", "TXT")
        challenge = dnsdist_counters(address)
        before_hits = challenge.get("dnsdist_cache_hits", 0)
        for _ in range(20):
            lab.query(address, f"_acme-challenge.{zone}", "TXT")
        assert dnsdist_counters(address).get("dnsdist_cache_hits", 0) == before_hits, "an ACME challenge name was served from the packet cache"
        out["acme_challenge_cached"] = False
        # Client networks are kept apart: a record that answers with the network the resolver sees must differ per network.
        env.api(env.name("primary", "pdns"), "PATCH", f"/zones/{zone}", {"rrsets": [{"name": f"net.{zone}", "type": "LUA", "ttl": 60, "changetype": "REPLACE", "records": [{"content": "TXT \"'net=' .. bestwho:toString()\"", "disabled": False}]}]})
        time.sleep(4)
        first = client_query(env, "10.88.10.5", address, f"net.{zone}", "TXT")
        second = client_query(env, "10.88.20.5", address, f"net.{zone}", "TXT")
        again = client_query(env, "10.88.10.6", address, f"net.{zone}", "TXT")
        assert first and second and first != second, f"two client networks shared one cached answer: {first} {second}"
        assert first == again, "two clients of one network got different answers"
        out["client_networks_kept_apart"] = [first, second]
        lab.docker("rm", "-fv", name)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
