#!/usr/bin/env python3
"""The regional cache tier with real cells: PoPs of two regions, their tier hosts and one origin, over IPv4 and IPv6.

The lists and certificates come from the Fleet code that renders them. The last part asks for the same objects as 150
PoPs in six regions at once: one real cell is the tier of each region, and each PoP is a client that sends what a real
PoP's cell was seen to send. Build the image first and name it with CDNF_TIER_RUNTIME_IMAGE.

    python3 tests/e2e/cache_tier.py
"""
import json
import os
import pathlib
import re
import socket
import ssl
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import peer_cache as harness
from peer_cache import RUN, V4, V6, cached_on, containers, get, origin_call, origin_log, purge, run, version, wait

from cdnfoundry_fleet import cache_tier, peer_cache
from cdnfoundry_fleet.certs import PKI

harness.IMAGE = IMAGE = os.environ.get("CDNF_TIER_RUNTIME_IMAGE", "cdnfoundry/edge-runtime:test")
AUTO, PINNED, ONLY_POPS = "peer.example.test", "pinned.example.test", "pops.example.test"
# name: (region, PoP, last octet)
HOSTS = {"fra-1": ("eu", "fra", 11), "fra-2": ("eu", "fra", 12), "par-1": ("eu", "par", 13), "sin-1": ("asia", "sin", 14),
         "eu-tier": ("eu", "hub-eu", 21), "asia-tier": ("asia", "hub-asia", 22)}
TIERS = ("eu-tier", "asia-tier")
REGIONS = ("eu", "asia", "us", "sa", "af", "oc")
POPS = 150
ORIGIN_TIMEOUT = 3


def ip4(name, hosts=HOSTS):
    return f"{V4}.{hosts[name][2]}"


def ip6(name, hosts=HOSTS):
    return f"{V6}{hosts[name][2]}"


def fleet_state(hosts, tiers):
    return {"nodes": {n: {"name": n, "role": "edge", "enabled": True, "region": region, "pop": pop, "bind_ipv4": "0.0.0.0",
                          "public_ipv4": ip4(n, hosts), "public_ipv6": ip6(n, hosts)} for n, (region, pop, _) in hosts.items()},
            "features": {"cache_tier": {"hosts": list(tiers)},
                         "peer_cache": {"pops": ["fra"], "addresses": {n: {"ipv4": ip4(n, hosts)} for n in hosts if hosts[n][1] == "fra"}}}}


def runtime_state(without=()):
    state = harness.runtime_state()
    template = state["hosts"][AUTO]
    hosts = {}
    for number, (host, shield) in enumerate(((AUTO, None), (PINNED, "asia"), (ONLY_POPS, None)), 1):
        if host not in without:
            hosts[host] = {**template, "domain": host, "domain_id": number, "cache": {**template["cache"], **({"origin_shield": shield} if shield else {})}}
    return {**state, "hosts": hosts}


class Cluster(harness.Cluster):
    def write_tier(self, name, hosts=HOSTS, tiers=TIERS, family=None, mutate=None):
        state = fleet_state(hosts, tiers)
        document = cache_tier.tier_list(state, state["nodes"][name], 1)
        for members in document["regions"].values():
            for member in members:
                member["port"] = cache_tier.CONTAINER_PORT
                if family:
                    member["addresses"] = [a for a in member["addresses"] if (":" in a) == (family == 6)]
        if mutate:
            document = mutate(document)
        (self.work / name / "tier-list/tier.json").write_text(document if isinstance(document, str) else json.dumps(document))

    def start(self, name, hosts=HOSTS, tiers=TIERS):
        directory = self.work / name
        for part in ("runtime", "tier", "tier-list", "peer"):
            (directory / part).mkdir(parents=True, exist_ok=True)
        (directory / "runtime/cell.json").write_text(json.dumps(runtime_state((ONLY_POPS,) if name in tiers else ())))
        material = PKI(self.work / "pki").ensure_tier_certificate(name, list(self.fleet))
        for source, target in zip(material, ("ca.crt", "node.crt", "node.key"), strict=True):
            (directory / "tier" / target).write_bytes(source.read_bytes())
        self.write_tier(name, hosts, tiers, 4)
        options = ["-e", "EDGE_CACHE_TIER=true", "-v", f"{directory / 'tier'}:/run/cache-tier:ro", "-v", f"{directory / 'tier-list'}:/run/cache-tier-list:ro"]
        if name in tiers:
            options += ["-e", f"EDGE_TIER_LISTEN={cache_tier.CONTAINER_PORT},[::]:{cache_tier.CONTAINER_PORT}"]
        if hosts[name][1] == "fra":
            pop = [n for n in hosts if hosts[n][1] == "fra"]
            material = PKI(self.work / "pki").ensure_peer_certificate("fra", name, pop)
            for source, target in zip(material, ("ca.crt", "node.crt", "node.key"), strict=True):
                (directory / "peer" / target).write_bytes(source.read_bytes())
            state = fleet_state(hosts, tiers)
            document = peer_cache.peer_list(state, state["nodes"][name], 1)
            for member in document["members"]:
                member["port"] = peer_cache.CONTAINER_PORT
            (directory / "peer/peers.json").write_text(json.dumps(document))
            options += ["-e", "EDGE_PEER_CACHE=true", "-v", f"{directory / 'peer'}:/run/peer-cache:ro"]
        container = f"{RUN}-{name}"
        containers.append(container)
        run("docker", "run", "-d", "--name", container, "--network", self.network, "--ip", ip4(name, hosts), "--ip6", ip6(name, hosts), *options,
            "--add-host", "vector:127.0.0.1", "-e", f"EDGE_TELEMETRY_HOST={V4}.10",
            "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/cell.json", "-e", f"EDGE_STATUS_TOKEN={harness.TOKEN}",
            "-e", "EDGE_ACCESS_LOG_STDOUT=true", "-e", f"EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS={V4}.0/24,{V6}/64",
            "-v", f"{self.work / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{self.work / 'tls.key'}:/run/edge/tls.key:ro",
            "-v", f"{directory / 'runtime'}:/var/lib/cdnfoundry/runtime:ro", IMAGE)


def serving(name, hosts=HOSTS):
    wait(lambda: get(ip4(name, hosts), "/ready/0")[0] == 200, f"{name} serving")


def context(work, name, certificate=True):
    found = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    found.minimum_version = ssl.TLSVersion.TLSv1_2
    found.check_hostname = False
    found.load_verify_locations(work / name / "tier/ca.crt")
    if certificate:
        found.load_cert_chain(work / name / "tier/node.crt", work / name / "tier/node.key")
    return found


def ask_tier(address, tls, host, path, headers):
    """What a PoP's cell sends to a tier host."""
    lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Connection: close", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
    with socket.create_connection((address, cache_tier.CONTAINER_PORT), timeout=20) as raw, tls.wrap_socket(raw, server_hostname="peer.cdnfoundry.internal") as sock:
        sock.sendall("\r\n".join(lines).encode())
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    return data


class Recorder:
    """Stands in for a tier host and keeps the first request a cell sends it, then closes without an answer."""

    def __init__(self, work, maximum=None, ciphers=None):
        self.request = self.negotiated = None
        self.server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if maximum:
            self.server.maximum_version = maximum
        if ciphers:
            self.server.set_ciphers(ciphers)
        self.server.load_cert_chain(work / "eu-tier/tier/node.crt", work / "eu-tier/tier/node.key")
        self.socket = socket.create_server((f"{V4}.1", 0))
        self.port = self.socket.getsockname()[1]
        threading.Thread(target=self.listen, daemon=True).start()

    def listen(self):
        while True:
            try:
                raw, _ = self.socket.accept()
                with self.server.wrap_socket(raw, server_side=True) as tls:
                    self.negotiated = self.negotiated or (tls.version(), tls.cipher()[0])
                    data = b""
                    while b"\r\n\r\n" not in data and (chunk := tls.recv(65536)):
                        data += chunk
                    self.request = self.request or data.decode()
            except OSError:
                if self.socket.fileno() < 0:
                    return


def behaviour(cluster):
    def passed(text):
        print("ok:", text, flush=True)

    pops = ("fra-1", "fra-2", "par-1", "sin-1")
    # The tier first: a PoP that finds its tier not ready goes to the origin for 10 seconds.
    for group in (TIERS, pops):
        for name in group:
            cluster.start(name)
        for name in group:
            serving(name)
    harness.peers_up("fra-1", "fra-2")
    origin_call("/_reset")

    # One fetch per region, and one for a pinned domain.
    paths = [f"/one/{i}" for i in range(12)]
    for path in paths:
        for host in (AUTO, PINNED):
            for name in pops:
                status, _, body = get(ip4(name), path, host=host)
                assert status == 200 and version(body) == "v1", (name, host, status)
    # The origin sees one Host for every domain, so they are counted together: 2 regions, plus 1 pinned.
    assert {p: len(origin_log(p)) for p in paths} == {p: 3 for p in paths}, {p: len(origin_log(p)) for p in paths}
    for path in paths:
        assert cached_on("eu-tier", path, AUTO) and cached_on("asia-tier", path, AUTO)
        assert cached_on("asia-tier", path, PINNED) and not cached_on("eu-tier", path, PINNED)
        assert cached_on("par-1", path, AUTO), "a PoP keeps its own copy of what the tier gave it"
    assert not any(e["internal"] for e in origin_log())
    passed(f"4 hosts in 3 PoPs and 2 regions: {len(paths)} objects fetched once per region, and once for a domain pinned to one region")

    time.sleep(2)
    rows = [e for n in ("par-1", "sin-1") for e in harness.access_log(n) if e["path"].startswith("/one/")]
    assert len(rows) == 4 * len(paths)
    par = [e for e in rows if e["hostname"] == AUTO and e["cache_status"] == "HIT"]
    assert len(par) == len(paths) and all(e["origin_response_time"] in ("", "-") for e in par), (len(par), len(paths))
    assert not any(e["path"].startswith("/one/") for n in TIERS for e in harness.access_log(n)), "the tier writes no line for a PoP's request"
    passed("an answer the tier had in its cache is reported as a hit, once, by the PoP the visitor reached")

    first = [e for e in origin_log("/one/0")][0]
    assert first["for"] == "198.51.100.7" and "proto=http" in first["forwarded"], first
    passed("the origin sees the visitor's address and scheme through both hops")

    # Requests at the same moment.
    origin_call("/_reset")
    burst = [f"/burst/{i}" for i in range(10)]
    with ThreadPoolExecutor(16) as pool:
        assert set(pool.map(lambda job: get(ip4(job[1]), job[0], host=PINNED)[0], [(p, n) for p in burst for n in pops for _ in range(2)])) == {200}
    assert {len(origin_log(p)) for p in burst} == {1}, {p: len(origin_log(p)) for p in burst}
    passed("80 requests at once for 10 new objects of a pinned domain reach the origin 10 times")

    # Requests the cache does not serve go to the origin from the PoP.
    for path, headers in (("/cookie/1", ("Cookie: session=1",)), ("/auth/1", ("Authorization: Bearer x",)), ("/range/1", ("Range: bytes=0-3",))):
        for name in pops:
            assert get(ip4(name), path, headers=headers)[0] in (200, 206)
        assert len(origin_log(path)) == len(pops) and not any(cached_on(n, path) for n in HOSTS), path
    for _ in range(2):
        get(ip4("par-1"), "/private/1")
    assert len(origin_log("/private/1")) == 2 and not any(cached_on(n, "/private/1") for n in HOSTS)
    passed("cookie, authorization, range and private requests are stored nowhere")

    # A purge the PoP applied and the tier did not yet.
    assert version(get(ip4("par-1"), "/one/3")[2]) == "v1"
    origin_call("/_reset?version=2")
    purge("par-1", "urls", 100, [harness.base("/one/3", AUTO)], host=AUTO)
    for _ in range(2):
        assert version(get(ip4("par-1"), "/one/3")[2]) == "v2", "the tier must not put the old object back"
    purge("eu-tier", "all", 101, epoch=2, host=AUTO)
    purge("par-1", "all", 101, epoch=2, host=AUTO)
    assert version(get(ip4("par-1"), "/one/4")[2]) == "v2"
    passed("a purge the tier has not applied yet is not undone by it, for one URL and for the whole domain")

    # A hostname the tier host does not hold.
    origin_call("/_reset")
    for i in range(3):
        assert get(ip4("par-1"), f"/missing/{i}", host=ONLY_POPS)[0] == 200
    assert len(origin_log()) == 3
    passed("a hostname the tier host does not hold is fetched by the PoP")

    # Who may ask, and no second hop.
    good = context(cluster.work, "par-1")
    stranger = PKI(cluster.work / "pki").ensure_peer_certificate("fra", "fra-1", ["fra-1", "fra-2"])
    other = context(cluster.work, "par-1", certificate=False)
    other.load_cert_chain(stranger[1], stranger[2])
    for label, tls in (("no certificate", context(cluster.work, "par-1", certificate=False)), ("a PoP cache certificate", other)):
        try:
            answer = ask_tier(ip4("eu-tier"), tls, AUTO, "/x", {})
        except (ssl.SSLError, ConnectionError, TimeoutError):
            answer = b""
        assert not answer, (label, answer)
    try:
        socket.create_connection((ip4("par-1"), cache_tier.CONTAINER_PORT), timeout=3).close()
        raise AssertionError("a host outside the tier listens")
    except OSError:
        pass

    def to_recorder(document):
        document["regions"] = {"eu": [{"name": "eu-tier", "addresses": [f"{V4}.1"], "port": recorder.port}]}
        return document

    # A tier host behind a network that only lets TLS 1.2 through, one that offers only a suite without forward secrecy, and a current one.
    for index, (maximum, ciphers, expected) in enumerate(((ssl.TLSVersion.TLSv1_2, None, "TLSv1.2"), (ssl.TLSVersion.TLSv1_2, "AES128-SHA@SECLEVEL=0", None), (None, None, "TLSv1.3"))):
        recorder = Recorder(cluster.work, maximum, ciphers)
        cluster.write_tier("par-1", mutate=to_recorder)
        time.sleep(6)
        path = "/recorded/1" if expected == "TLSv1.3" else f"/recorded/old-{index}"
        assert get(ip4("par-1"), path)[0] == 200, "a tier that closes the connection leaves the PoP to the origin"
        head, negotiated = recorder.request, recorder.negotiated
        recorder.socket.close()
        assert (negotiated or (None,))[0] == expected and bool(head) == bool(expected), (expected, negotiated, head)
        assert expected is None or "GCM" in negotiated[1] or "CHACHA20" in negotiated[1], negotiated
    passed("the hop uses TLS 1.3, takes TLS 1.2 with forward secrecy when that is all there is, and refuses an older suite")
    headers = {k: v for k, v in (line.split(": ", 1) for line in head.split("\r\n")[1:] if ": " in line) if k.lower() not in ("host", "connection")}
    lowered = {k.lower(): v for k, v in headers.items()}
    assert lowered["x-cdnf-peer-key"].startswith("http|peer.example.test|/recorded/1|e2|"), lowered
    origin_call("/_reset")

    def as_pop(address, tls, host, path, epoch=1):
        key = re.sub(r"\|e\d+\|", f"|e{epoch}|", lowered["x-cdnf-peer-key"]).replace(AUTO, host).replace("/recorded/1", path)
        sent = {**{k: v for k, v in headers.items() if k.lower() != "x-cdnf-peer-key"}, "X-CDNF-Peer-Key": key}
        return ask_tier(address, tls, host, path, sent)

    answer = as_pop(ip4("eu-tier"), good, PINNED, "/no-second-hop")
    assert answer.startswith(b"HTTP/1.1 200") and len(origin_log("/no-second-hop")) == 1 and not cached_on("asia-tier", "/no-second-hop", PINNED)
    unknown = as_pop(ip4("eu-tier"), good, "unknown.example.test", "/x")
    assert not unknown, unknown
    passed("only a certificate of the tier opens the listener, a tier host never asks another region, and an unknown hostname is closed")

    # An unusable list keeps the previous one.
    cluster.write_tier("par-1", family=4)
    time.sleep(6)
    for broken in (lambda d: "{not json", lambda d: {**d, "regions": {"eu": [{"name": "x", "addresses": ["127.0.0.1"], "port": 8446}]}}):
        cluster.write_tier("par-1", mutate=broken)
        time.sleep(6)
        path = f"/list/{time.time()}"
        assert get(ip4("par-1"), path)[0] == 200 and cached_on("eu-tier", path)
    passed("an unreadable or refused tier list keeps the previous valid one")

    # IPv6 between the PoP and the tier.
    cluster.write_tier("par-1", family=6)
    time.sleep(6)
    assert get(ip6("par-1"), "/six/1")[0] == 200 and cached_on("eu-tier", "/six/1") and len(origin_log("/six/1")) == 1
    cluster.write_tier("par-1", family=4)
    time.sleep(6)
    passed("the hop works over IPv6")

    # The tier host stops, then hangs, while visitors keep asking.
    for label, stop, start in (("killed", "kill", "start"), ("hung", "pause", "unpause")):
        origin_call("/_reset")
        latencies, failures = [], []

        def visit(job):
            index, name = job
            started = time.time()
            status = get(ip4(name), f"/{label}/{index}")[0]
            latencies.append(time.time() - started)
            if status != 200:
                failures.append((index, status))

        with ThreadPoolExecutor(6) as pool:
            work = pool.map(visit, [(i, ("fra-1", "fra-2", "par-1")[i % 3]) for i in range(120)])
            time.sleep(0.2)
            run("docker", stop, f"{RUN}-eu-tier")
            list(work)
        assert not failures, failures[:5]
        after = time.time()
        assert get(ip4("par-1"), f"/{label}/after")[0] == 200 and time.time() - after < 1, "the stopped tier is left out"
        # A hung tier host is given the origin's own time once, then the origin is asked.
        assert max(latencies) < ORIGIN_TIMEOUT + 2, max(latencies)
        assert len(origin_log(f"/{label}/after")) == 1
        passed(f"tier host {label} under traffic: 120 requests, no error, slowest {max(latencies) * 1000:.0f} ms, then direct to the origin")
        run("docker", start, f"{RUN}-eu-tier")
        serving("eu-tier")
        time.sleep(10.5)
        path = f"/{label}/back"
        assert get(ip4("par-1"), path)[0] == 200 and cached_on("eu-tier", path), "a returned tier host is asked again"
    passed("a returned tier host is asked again after 10 seconds")
    return as_pop


def acceptance(cluster, as_pop):
    """150 PoPs, six regions, one tier host each."""
    hosts = {f"tier-{region}": (region, f"hub-{region}", 31 + i) for i, region in enumerate(REGIONS)}
    for name in list(HOSTS):
        cluster.remove_one(name)
    for name in hosts:
        cluster.start(name, hosts, tuple(hosts))
    for name in hosts:
        serving(name, hosts)
    origin_call("/_reset")
    tls = context(cluster.work, "tier-eu")
    objects = [f"/accept/{i}" for i in range(8)]
    started = time.time()
    with ThreadPoolExecutor(100) as pool:
        jobs = [(path, host, REGIONS[pop % 6] if host == AUTO else "asia") for path in objects for host in (AUTO, PINNED) for pop in range(POPS)]
        answers = list(pool.map(lambda job: as_pop(ip4(f"tier-{job[2]}", hosts), tls, job[1], job[0]), jobs))
    elapsed = time.time() - started
    good = sum(1 for a in answers if a.startswith(b"HTTP/1.1 200"))
    assert good == len(jobs), (good, len(jobs))
    counts = {p: len(origin_log(p)) for p in objects}
    # Both domains share the origin: at most 6 for the regions and 1 for the pinned domain.
    assert set(counts.values()) == {7}, counts
    origin_call("/_reset")
    with ThreadPoolExecutor(100) as pool:
        list(pool.map(lambda pop: as_pop(ip4("tier-asia", hosts), tls, PINNED, "/pinned-only"), range(POPS)))
    assert len(origin_log("/pinned-only")) == 1
    assert elapsed < 60, elapsed
    print(f"ok: {POPS} PoPs in 6 regions asked for {len(objects)} new objects in {elapsed:.1f} s: 6 origin requests for each object, and 1 for each object of a pinned domain", flush=True)


def main():
    with tempfile.TemporaryDirectory(prefix=RUN) as directory:
        work = pathlib.Path(directory)
        work.chmod(0o755)
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=peer.example.test",
            "-keyout", str(work / "tls.key"), "-out", str(work / "tls.crt"))
        (work / "tls.key").chmod(0o644)
        cluster = Cluster(work)
        cluster.fleet = [*HOSTS, *(f"tier-{region}" for region in REGIONS)]
        try:
            cluster.start_network()
            cluster.origin()
            wait(lambda: origin_call("/_reset") == b"ok", "origin")
            acceptance(cluster, behaviour(cluster))
        except BaseException:
            for container in containers:
                print(f"--- {container}", run("docker", "logs", "--tail", "30", container, check=False).stderr[-1500:], flush=True)
            raise
        finally:
            cluster.remove()
            run("docker", "network", "rm", cluster.network, check=False)


if __name__ == "__main__":
    main()
