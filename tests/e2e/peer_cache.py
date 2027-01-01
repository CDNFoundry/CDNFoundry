#!/usr/bin/env python3
"""One cache per PoP with real cells: three edge cells of one PoP and one origin, over IPv4 and IPv6.

The peer lists and certificates come from the Fleet code that renders them. Everything runs in disposable
containers on its own network; nothing else is touched. Build the image first and name it with
CDNF_PEER_RUNTIME_IMAGE.

    python3 tests/e2e/peer_cache.py                 # behaviour
    python3 tests/e2e/peer_cache.py --measure       # also the hop latency and the hit ratio comparison
"""
import argparse
import hashlib
import itertools
import json
import os
import pathlib
import random
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from cdnfoundry_fleet import peer_cache  # noqa: E402
from cdnfoundry_fleet.certs import PKI  # noqa: E402

IMAGE = os.environ.get("CDNF_PEER_RUNTIME_IMAGE", "cdnfoundry/edge-runtime:test")
ORIGIN_IMAGE = os.environ.get("CDNF_PEER_ORIGIN_IMAGE", "python:3.13-alpine")
# CDNF_PEER_CLASSIC=1 runs every cell with the classic key exchange only between hosts.
CLASSIC = os.environ.get("CDNF_PEER_CLASSIC") == "1"
RUN = f"cdnf-peer-{os.getpid()}"
OCTET = 20 + os.getpid() % 200
V4, V6 = f"10.231.{OCTET}", f"fd77:1:{OCTET:x}::"
NAMES = ("edge-a", "edge-b", "edge-c")
HOSTS = {"peer.example.test": "origin.test", "six.example.test": f"{V6}10"}
TOKEN = "peer-test-token"
SAMPLED = "sampled.example.test"
HOST_STATUS_PORT = 19081
HOST_PEER_PORT = peer_cache.port(1)
containers: list[str] = []


def run(*args, check=True, timeout=300):
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(args)}\n{result.stdout}\n{result.stderr}")
    return result


def v4(name):
    return f"{V4}.{11 + NAMES.index(name)}"


def v6(name):
    return f"{V6}{11 + NAMES.index(name)}"


def base(path, host="peer.example.test"):
    return f"http|{host}|{path}"


def owner(path, host="peer.example.test", names=NAMES):
    """The same choice peer_ring.owner makes."""
    resource = base(path, host)
    return max(names, key=lambda n: (hashlib.md5(n.encode() + b"\0" + resource.encode()).digest(), n))


def paths_owned_by(name, count, prefix):
    found, i = [], 0
    while len(found) < count:
        path = f"/{prefix}/{i}"
        if owner(path) == name:
            found.append(path)
        i += 1
    return found


def runtime_state(epoch=1):
    return {"schema_version": 1, "sequence": 1, "generation_id": "peer-e2e-1", "certificates": {}, "hosts": {host: {
        "domain": host, "domain_id": number, "revision": 1, "settings": {"enabled": True},
        "cache": {"enabled": True, "edge_ttl_seconds": 3600, "browser_ttl_seconds": 0, "maximum_object_bytes": 10485760,
                  "respect_origin_headers": True, "include_query_string": True, "epoch": epoch,
                  "profile": {"admissions_per_second": 100000, "maximum_object_bytes": 104857600}},
        "security": {"limits": {"requests_per_second": 100000, "request_burst": 100000, "connections_per_client": 4096,
                                "connections_per_domain": 100000, "cache_admissions_per_second": 100000, "origin_max_connections": 4096}},
        "compression": {"profile_name": "off"},
        "origin": {"host": origin, "port": 80, "scheme": "http", "host_header": "origin.test", "sni": None, "verify_tls": False,
                   "connect_timeout_ms": 1000, "response_timeout_ms": 3000, "retry_count": 0, "websocket": False,
                   "private_allowlist": [f"{V4}.0/24", f"{V6}/64"], "blocked_networks": [], "blocked_addresses": []},
        **({"raw_log": {"sample_percent": 1}} if host == SAMPLED else {}),
    } for number, (host, origin) in enumerate([*HOSTS.items(), (SAMPLED, "origin.test")], 1)}}


def fleet_state():
    state = {"nodes": {n: {"name": n, "role": "edge", "enabled": True, "pop": "pop-one"} for n in NAMES},
             "features": {"peer_cache": {"pops": ["pop-one"], "addresses": {n: {"ipv4": v4(n), "ipv6": v6(n)} for n in NAMES}}}}
    return state


def write_list(directory, name, family=None, mutate=None, port=None):
    state = fleet_state()
    if family:
        for entry in state["features"]["peer_cache"]["addresses"].values():
            entry.pop("ipv6" if family == 4 else "ipv4")
    document = peer_cache.peer_list(state, state["nodes"][name], 1)
    for member in document["members"]:
        member["port"] = port or peer_cache.CONTAINER_PORT
    if mutate:
        document = mutate(document)
    (directory / "peers.json").write_text(document if isinstance(document, str) else json.dumps(document))


class Cluster:
    def __init__(self, work: pathlib.Path):
        self.work, self.network = work, f"{RUN}-net"
        self.pki = PKI(work / "pki")

    def start_network(self):
        run("docker", "network", "create", "--ipv6", "--subnet", f"{V4}.0/24", "--subnet", f"{V6}/64", self.network)

    def origin(self):
        name = f"{RUN}-origin"
        containers.append(name)
        run("docker", "run", "-d", "--name", name, "--network", self.network, "--ip", f"{V4}.10", "--ip6", f"{V6}10",
            "--network-alias", "origin.test", "-v", f"{ROOT / 'tests/e2e/peer_cache_origin.py'}:/origin.py:ro", ORIGIN_IMAGE, "python", "-u", "/origin.py")

    def cell(self, name, *, peers=True, size=None, address=None, family=None, host_network=False):
        directory = self.work / name
        (directory / "peer").mkdir(parents=True, exist_ok=True)
        (directory / "runtime").mkdir(exist_ok=True)
        (directory / "runtime/cell.json").write_text(json.dumps(runtime_state()))
        ca, certificate, key = self.pki.ensure_peer_certificate("pop-one", name if name in NAMES else "edge-a", list(NAMES))
        for source, target in ((ca, "ca.crt"), (certificate, "node.crt"), (key, "node.key")):
            (directory / "peer" / target).write_bytes(source.read_bytes())
        if name in NAMES:
            write_list(directory / "peer", name, family, port=HOST_PEER_PORT if host_network else peer_cache.CONTAINER_PORT)
        container = f"{RUN}-{name}"
        containers.append(container)
        options = []
        if peers:
            options += ["-e", "EDGE_PEER_CACHE=true", "-v", f"{directory / 'peer'}:/run/peer-cache:ro"]
        if CLASSIC:
            options += ["-e", "EDGE_TLS_INTERNAL=classic"]
        if size:
            options += ["-e", f"EDGE_CACHE_MAX_SIZE={size}"]
        ip4 = address or v4(name)
        options += ["--ip", ip4, "--ip6", f"{V6}{ip4.rsplit('.', 1)[1]}"]
        command = []
        if host_network:
            # The container's own network stands for the host's: the real start script rewrites the listeners.
            (directory / "runtime/listen.txt").write_text(f"cell-01 {ip4}\n")
            options += ["--entrypoint", "/usr/local/bin/cdnfoundry-edge-host-network", "-e", "EDGE_CELL_NAME=cell-01",
                        "-e", "EDGE_LOOPBACK_HTTP_PORT=18081", "-e", "EDGE_LOOPBACK_HTTPS_PORT=18444",
                        "-e", f"EDGE_LOOPBACK_STATUS_PORT={HOST_STATUS_PORT}", "-e", "EDGE_CELL_SOCKET_DIR=/tmp",
                        "-e", f"EDGE_PEER_LISTEN={ip4}:{HOST_PEER_PORT}"]
            command = ["/usr/local/openresty/bin/openresty", "-g", "daemon off;"]
        run("docker", "run", "-d", "--name", container, "--network", self.network, *options, "--add-host", "vector:127.0.0.1",
            "-e", f"EDGE_TELEMETRY_HOST={V4}.10",
            "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/cell.json", "-e", f"EDGE_STATUS_TOKEN={TOKEN}",
            "-e", "EDGE_ACCESS_LOG_STDOUT=true", "-e", "EDGE_USAGE_BUCKET_SECONDS=10",
            "-e", f"EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS={V4}.0/24,{V6}/64",
            "-v", f"{self.work / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{self.work / 'tls.key'}:/run/edge/tls.key:ro",
            "-v", f"{directory / 'runtime'}:/var/lib/cdnfoundry/runtime:ro", IMAGE, *command)

    def remove(self):
        for container in containers:
            run("docker", "rm", "-f", "-v", container, check=False)
        containers.clear()


def get(address, path, host="peer.example.test", client="198.51.100.7", headers=(), method="GET", timeout=20):
    """One visitor request on the listener that takes the client address from the gateway (PROXY protocol)."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect((address, 8081))
        destination = "192.0.2.1"
        lines = [f"{method} {path} HTTP/1.1", f"Host: {host}", "Connection: close", *headers, "", ""]
        sock.sendall(f"PROXY TCP4 {client} {destination} 40000 80\r\n".encode() + "\r\n".join(lines).encode())
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    status = int(head.split()[1]) if head else 0
    return status, head.decode("latin1").lower(), body


def version(body):
    return body.split()[0].decode()


def origin_call(path):
    with urllib.request.urlopen(f"http://{V4}.10{path}", timeout=10) as response:
        return response.read()


def origin_log(path=None):
    entries = json.loads(origin_call("/_log"))
    return [e for e in entries if path is None or e["path"] == path]


def cached_on(name, path, host="peer.example.test"):
    needle = f"KEY: {base(path, host)}|"
    return run("docker", "exec", f"{RUN}-{name}", "grep", "-rlF", needle, "/var/cache/nginx/content", check=False).returncode == 0


def control(name, payload):
    run("docker", "exec", f"{RUN}-{name}", "wget", "-q", "-O-", f"--header=X-Edge-Status-Token: {TOKEN}",
        "--header=Content-Type: application/json", f"--post-data={json.dumps(payload)}", "http://127.0.0.1:9080/control")


def purge(name, kind, purge_id, keys=(), epoch=1, host="peer.example.test"):
    control(name, {"task_id": f"{kind}-{purge_id}-{name}", "action": "cache_purge", "domain": host, "type": kind,
                   "cache_epoch": epoch, "purge_id": purge_id, "cache_keys": list(keys)})


def access_log(name):
    return [json.loads(line) for line in run("docker", "logs", f"{RUN}-{name}", check=False).stdout.splitlines() if line.startswith("{")]


def usage(name, port=9080):
    out = run("docker", "exec", f"{RUN}-{name}", "wget", "-q", "-O-", f"--header=X-Edge-Status-Token: {TOKEN}", f"http://127.0.0.1:{port}/usage").stdout
    return json.loads(out)["data"]["buckets"]


def wait(condition, what, seconds=30):
    deadline = time.time() + seconds
    while True:
        try:
            if condition():
                return
        except OSError:
            pass
        if time.time() > deadline:
            raise AssertionError(f"timed out: {what}")
        time.sleep(0.25)


def serving(name, address=None):
    wait(lambda: get(address or v4(name), "/ready/0")[0] == 200, f"{name} serving")


def peers_up(*names):
    # A probe runs every second; wait for two rounds after the listeners answer.
    for name in names:
        wait(lambda name=name: run("docker", "exec", f"{RUN}-{name}", "nc", "-z", "127.0.0.1", "8445", check=False).returncode == 0, f"{name} peer listener")
    time.sleep(2.5)


def behaviour(cluster: Cluster):
    results = []

    def passed(text):
        results.append(text)
        print("ok:", text, flush=True)

    for name in NAMES:
        cluster.cell(name, family=4)
    for name in NAMES:
        serving(name)
    peers_up(*NAMES)
    origin_call("/_reset")

    # One origin fetch per object, whichever host is asked, and concurrently.
    paths = [f"/one/{i}" for i in range(45)]
    for i, path in enumerate(paths):
        for name in random.sample(NAMES, 3):
            status, _, body = get(v4(name), path, client=f"198.51.100.{1 + i % 200}")
            assert status == 200 and version(body) == "v1", (status, body)
    burst = [f"/burst/{i}" for i in range(20)]
    with ThreadPoolExecutor(24) as pool:
        statuses = list(pool.map(lambda job: get(v4(job[1]), job[0])[0], [(p, n) for p in burst for n in NAMES for _ in range(2)]))
    assert set(statuses) == {200}
    counts = {p: len(origin_log(p)) for p in paths + burst}
    assert set(counts.values()) == {1}, {p: c for p, c in counts.items() if c != 1}
    assert {owner(p) for p in paths} == set(NAMES)
    assert not any(e["internal"] for e in origin_log()), {h for e in origin_log() for h in e["internal"]}
    client_requests = 3 * 45 + 6 * 20
    passed(f"one origin fetch for each of {len(counts)} objects requested on all 3 hosts, {client_requests} requests")

    # The client address, scheme and country of the host the visitor reached are what the origin and the log see.
    first = origin_log("/one/0")[0]
    assert first["for"] == "198.51.100.1" and "proto=http" in first["forwarded"], first
    passed("the origin sees the visitor's address and scheme through the hop")

    # Usage and telemetry once, on the receiving host; a peer's answer from cache is a hit.
    time.sleep(2)  # the stdout access log is flushed once a second
    readiness = sum(1 for n in NAMES for e in access_log(n) if e["path"].startswith("/ready/"))
    logged = [e for n in NAMES for e in access_log(n) if not e["path"].startswith("/ready/")]
    assert len(logged) == client_requests, (len(logged), client_requests)
    hits = sum(1 for e in logged if e["cache_status"] == "HIT")
    assert hits >= client_requests - len(counts) - 20, (hits, client_requests)
    sequential = [e for e in logged if e["path"].startswith("/one/")]
    assert sum(1 for e in sequential if e["cache_status"] == "HIT") == 90 and all(e["origin_response_time"] in ("", "-") for e in sequential if e["cache_status"] == "HIT")
    time.sleep(12)
    totals = [b for n in NAMES for b in usage(n)]
    fetched = sum(int(v) for bucket in totals for k, v in walk(bucket) if k == "or")
    counted = sum(int(v) for bucket in totals for k, v in walk(bucket) if k == "r")
    assert counted == client_requests + readiness, (counted, client_requests, readiness, totals[:2])
    # Every line that is not a hit stands for one object the origin was asked for, directly or through its owner.
    reached = sum(1 for n in NAMES for e in access_log(n) if e["cache_status"] != "HIT")
    assert fetched == reached and len(counts) <= fetched <= len(counts) + readiness, (fetched, reached, len(counts), readiness)
    passed(f"usage counts {fetched} origin requests for {len(counts)} objects and the readiness checks: an answer from the owner's cache is not one")
    passed(f"usage counts {counted} requests for {client_requests + readiness} requests made, and the access logs hold one line each")

    # A domain that keeps a sample of its raw rows: every request is still counted once, on the host it reached.
    total, sampled = 0, [f"/sampled/{i}" for i in range(12)]
    for path in sampled:
        for name in NAMES:
            assert get(v4(name), path, host=SAMPLED)[0] == 200
            total += 1

    def records():
        return [r for r in json.loads(origin_call("/_counts")) if r["hostname"] == SAMPLED]

    wait(lambda: sum(r["requests"] for r in records()) >= total, "request counts delivered")
    time.sleep(4)
    assert sum(r["requests"] for r in records()) == total, (sum(r["requests"] for r in records()), total)
    by_status = {status: sum(r["requests"] for r in records() if r["cache_status"] == status) for status in ("HIT", "MISS")}
    assert by_status == {"HIT": total - len(sampled), "MISS": len(sampled)}, by_status
    assert sum(r["origin_latency_samples"] for r in records()) == len(sampled), records()
    time.sleep(2)
    rows = [e for n in NAMES for e in access_log(n) if e["hostname"] == SAMPLED]
    assert len(rows) < total and all(e["counted"] == 1 for e in rows), rows
    passed(f"with row sampling on, {total} requests are counted {total} times, {by_status['HIT']} of them as hits, and {len(rows)} raw rows are written")

    # A repeatedly requested object is also kept on the receiving host; a single request is not.
    mine = paths_owned_by("edge-b", 2, "hot")
    cold, hot = mine
    get(v4("edge-a"), cold)
    assert cached_on("edge-b", cold) and not cached_on("edge-a", cold)
    for _ in range(4):
        get(v4("edge-a"), hot)
    assert cached_on("edge-b", hot) and not cached_on("edge-a", hot)
    for _ in range(3):
        get(v4("edge-a"), hot)
    assert cached_on("edge-a", hot)
    passed("a repeatedly requested object has a second copy on the receiving host; a single request leaves none")

    # Uncacheable requests do not take the hop; private responses are stored nowhere.
    for path, headers in (("/cookie/1", ("Cookie: session=1",)), ("/auth/1", ("Authorization: Bearer x",)), ("/range/1", ("Range: bytes=0-3",))):
        for name in NAMES:
            assert get(v4(name), path, headers=headers)[0] in (200, 206)
        assert len(origin_log(path)) == 3 and not any(cached_on(n, path) for n in NAMES), path
    for name in NAMES:
        get(v4(name), "/private/1")
        get(v4(name), "/private/1")
    assert len(origin_log("/private/1")) == 6 and not any(cached_on(n, "/private/1") for n in NAMES)
    passed("cookie, authorization, range and private requests behave as on one host and are stored nowhere")

    # Purge: one URL, on a host that applies it before the owner does.
    target = paths_owned_by("edge-b", 1, "purge")[0]
    for _ in range(7):
        get(v4("edge-a"), target)
        get(v4("edge-c"), target)
    assert all(cached_on(n, target) for n in NAMES)
    origin_call("/_reset?version=2")
    purge("edge-a", "urls", 100, [base(target)])
    assert version(get(v4("edge-a"), target)[2]) == "v2", "the owner has not applied the purge, and must not undo it"
    assert version(get(v4("edge-a"), target)[2]) == "v2"
    assert version(get(v4("edge-c"), target)[2]) == "v1", "a host that has not applied the purge still serves its copy"
    purge("edge-b", "urls", 100, [base(target)])
    purge("edge-c", "urls", 100, [base(target)])
    for name in NAMES:
        for _ in range(2):
            assert version(get(v4(name), target)[2]) == "v2", name
    passed("a URL purge removes the owner's object and every hot copy, and a peer that has not applied it cannot refill the old one")

    # Full purge: the epoch.
    for _ in range(7):
        get(v4("edge-a"), target)
        get(v4("edge-c"), target)
    origin_call("/_reset?version=3")
    purge("edge-c", "all", 101, epoch=2)
    assert version(get(v4("edge-c"), target)[2]) == "v3"
    purge("edge-a", "all", 101, epoch=2)
    purge("edge-b", "all", 101, epoch=2)
    for name in NAMES:
        assert version(get(v4(name), target)[2]) == "v3", name
    passed("a full purge removes every copy through the epoch")

    # A forged peer request.
    status, _, _ = get(v4("edge-a"), "/forged/1", headers=("X-CDNF-Peer-Key: http|peer.example.test|/one/0|e1|g0|p0", "X-CDNF-Peer-Request: 1", "X-CDNF-Peer-Settings: x"))
    assert status == 200 and origin_log("/forged/1") and not origin_log("/forged/1")[0]["internal"]
    refused = []
    good = cluster.work / "edge-a/peer"
    other = PKI(cluster.work / "pki").ensure_peer_certificate("pop-two", "edge-a", ["edge-a"])
    for label, certificate, key in (("no certificate", None, None), ("another PoP's certificate", other[1], other[2]), ("this PoP's certificate", good / "node.crt", good / "node.key")):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.check_hostname = False
        context.load_verify_locations(good / "ca.crt")
        if certificate:
            context.load_cert_chain(certificate, key)
        try:
            with socket.create_connection((v4("edge-b"), 8445), timeout=5) as raw, context.wrap_socket(raw, server_hostname="peer.cdnfoundry.internal") as tls:
                tls.sendall(b"GET /anything HTTP/1.1\r\nHost: unknown.example.test\r\nX-CDNF-Peer-Key: http|unknown.example.test|/|e1|g0|p0\r\nX-CDNF-Peer-Settings: x\r\nConnection: close\r\n\r\n")
                answer = tls.recv(200)
        except (ssl.SSLError, ConnectionError, TimeoutError):
            answer = b""
        refused.append((label, answer))
        assert not answer.startswith(b"HTTP/1.1 200") and not answer, (label, answer)
    assert not any(e["host"] == "unknown.example.test" for e in origin_log())

    def handshake(protocol, certificate=True, ciphers=None):
        """The version and the answer of the peer listener, or None when it refuses."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = context.maximum_version = protocol
        context.check_hostname = False
        context.load_verify_locations(good / "ca.crt")
        if ciphers:
            context.set_ciphers(ciphers)
        if certificate:
            context.load_cert_chain(good / "node.crt", good / "node.key")
        try:
            with socket.create_connection((v4("edge-b"), 8445), timeout=5) as raw, context.wrap_socket(raw, server_hostname="peer.cdnfoundry.internal") as tls:
                tls.sendall(b"GET /peer-health HTTP/1.1\r\nHost: peer\r\nConnection: close\r\n\r\n")
                answer = tls.recv(200)
                return (tls.version(), answer.split(b"\r\n")[0]) if answer else None
        except (ssl.SSLError, ConnectionError, TimeoutError):
            return None

    for protocol, label in ((ssl.TLSVersion.TLSv1_3, "TLSv1.3"), (ssl.TLSVersion.TLSv1_2, "TLSv1.2")):
        found = handshake(protocol)
        assert found and found[0] == label and b" 20" in found[1], (label, found)
        assert handshake(protocol, certificate=False) is None, label
    for weak in ("AES128-GCM-SHA256", "ECDHE-ECDSA-AES128-SHA", "ECDHE-RSA-AES128-SHA"):
        assert handshake(ssl.TLSVersion.TLSv1_2, ciphers=f"{weak}@SECLEVEL=0") is None, weak
    for group, accepted in (("X25519MLKEM768", not CLASSIC), ("X25519", True)):
        said = run("docker", "exec", f"{RUN}-edge-a", "sh", "-c", f"/usr/local/openresty/openssl3/bin/openssl s_client -connect {v4('edge-b')}:8445 -groups {group} </dev/null 2>&1", check=False).stdout
        assert ("Cipher is TLS_" in said) == accepted, (group, accepted, said[-800:])
    passed("the peer listener takes TLS 1.3 and 1.2 with this PoP's certificate, and no suite without forward secrecy or authenticated encryption")
    passed("a visitor's internal headers are ignored; the peer listener closes on no certificate, another PoP's, and an unknown domain")

    # Never a loop: the two hosts disagree about the owner.
    def rename(document):
        # edge-b believes the hash favours edge-a for a key edge-a gives to edge-b.
        names = {"edge-a": "edge-b", "edge-b": "edge-a", "edge-c": "edge-c"}
        for member in document["members"]:
            member["name"] = names[member["name"]]
        document["self"] = names[document["self"]]
        return document

    write_list(cluster.work / "edge-b/peer", "edge-b", 4, rename)
    time.sleep(7)
    loop = paths_owned_by("edge-b", 1, "loop")[0]
    started = time.time()
    assert get(v4("edge-a"), loop)[0] == 200 and time.time() - started < 2
    assert len(origin_log(loop)) == 1 and cached_on("edge-b", loop)
    write_list(cluster.work / "edge-b/peer", "edge-b", 4)
    passed("hosts that disagree about the owner still ask the origin once: a peer's request is never forwarded")

    # An invalid list keeps the previous one.
    write_list(cluster.work / "edge-a/peer", "edge-a", 4, lambda d: "{not json")
    time.sleep(7)
    still = paths_owned_by("edge-b", 1, "invalid")[0]
    get(v4("edge-a"), still)
    assert cached_on("edge-b", still) and not cached_on("edge-a", still)
    write_list(cluster.work / "edge-a/peer", "edge-a", 4, lambda d: {**d, "members": d["members"] + [{"name": "x", "addresses": ["127.0.0.1"], "port": 8445}]})
    time.sleep(7)
    still = paths_owned_by("edge-b", 2, "invalid")[1]
    get(v4("edge-a"), still)
    assert cached_on("edge-b", still)
    write_list(cluster.work / "edge-a/peer", "edge-a", 4)
    passed("an unreadable or refused peer list keeps the previous valid one")

    # IPv6 between the hosts and to the origin.
    for name in NAMES:
        write_list(cluster.work / name / "peer", name, 6)
    time.sleep(8)
    origin_call("/_reset")
    six = [f"/six/{i}" for i in range(15)]
    for path in six:
        for name in NAMES:
            for host in HOSTS:
                assert get(v6(name), path, host=host)[0] == 200
    assert {(e["host"], e["path"]) for e in origin_log()} and len(origin_log()) == len(six) * 2, len(origin_log())
    passed("one fetch per object with the hosts speaking IPv6 to each other, the client and an IPv6 origin")
    for name in NAMES:
        write_list(cluster.work / name / "peer", name, 4)
    time.sleep(8)

    # A drained owner is left out.
    control("edge-b", {"task_id": "drain-1", "action": "drain"})
    time.sleep(3)
    drained = paths_owned_by("edge-b", 1, "drain")[0]
    assert get(v4("edge-a"), drained)[0] == 200 and not cached_on("edge-b", drained)
    control("edge-b", {"task_id": "undrain-1", "action": "undrain"})
    time.sleep(3)
    passed("a drained owner is not asked")

    # Owner killed, then hung, while visitors keep asking.
    for label, stop, start in (("killed", ("kill",), ("start",)), ("hung", ("pause",), ("unpause",))):
        origin_call("/_reset")
        victims = paths_owned_by("edge-b", 150, label)
        survivors = [p for p in (f"/kept-{label}/{i}" for i in range(400)) if owner(p) != "edge-b"][:30]
        for path in survivors:
            get(v4("edge-a"), path)
        failures, latencies, stopped = [], [], threading.Event()

        def visit(job):
            index, path = job
            started = time.time()
            status = get(v4("edge-a" if index % 2 else "edge-c"), path)[0]
            latencies.append(time.time() - started)
            if status != 200:
                failures.append((path, status))
            time.sleep(0.02)

        with ThreadPoolExecutor(8) as pool:
            work = pool.map(visit, enumerate(victims))
            time.sleep(0.5)
            run("docker", *stop, f"{RUN}-edge-b")
            list(work)
        assert not failures, failures[:5]
        assert max(latencies) < 7, max(latencies)
        # Only the stopped host's keys moved: the others are still answered from their owners' caches.
        for path in survivors:
            get(v4("edge-a"), path)
        assert all(len(origin_log(p)) == 1 for p in survivors)
        passed(f"owner {label} under traffic: {len(victims)} requests, no error, slowest {max(latencies) * 1000:.0f} ms; other hosts' objects did not move")
        run("docker", *start, f"{RUN}-edge-b")
        serving("edge-b")
        peers_up("edge-b")
    back = paths_owned_by("edge-b", 1, "back")[0]
    get(v4("edge-a"), back)
    assert cached_on("edge-b", back) and not cached_on("edge-a", back)
    passed("a returned host takes its keys back")

    # Host network mode: each cell binds its own peer port on the host's private address.
    for name in NAMES:
        cluster.remove_one(name)
    for name in NAMES:
        cluster.cell(name, family=4, host_network=True)

    def visit_host(name, path):
        with urllib.request.urlopen(urllib.request.Request(f"http://{v4(name)}{path}", headers={"Host": "peer.example.test"}), timeout=10) as response:
            return response.status, response.read()

    for name in NAMES:
        wait(lambda name=name: visit_host(name, "/ready/0")[0] == 200, f"{name} serving on the host network")
    time.sleep(3.5)
    origin_call("/_reset")
    hosted = [f"/hostnet/{i}" for i in range(12)]
    for path in hosted:
        for name in NAMES:
            assert visit_host(name, path)[0] == 200
    assert len(origin_log()) == len(hosted), len(origin_log())
    assert run("docker", "exec", f"{RUN}-edge-a", "nc", "-z", "127.0.0.1", "8445", check=False).returncode != 0, "the shared default port is open"
    passed("in host network mode the cells share their caches on their own private ports, and the default port stays closed")
    return results


def walk(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            if isinstance(inner, (dict, list)):
                yield from walk(inner)
            else:
                yield key, inner
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner)


def hit_ratio(addresses, objects, size, warm, measured, weights, seed):
    """The share of requests the origin did not see, for visitors spread evenly over the hosts."""
    choose = random.Random(seed)
    wanted = choose.choices(range(objects), weights=weights, k=warm + measured)
    jobs = [(f"/w{seed}/{i}?size={size}", addresses[choose.randrange(len(addresses))]) for i in wanted]

    def ask(numbered):
        number, job = numbered
        status, _, body = get(job[1], job[0], client=visitor(number))
        assert status == 200 and len(body) == size, (status, len(body))

    with ThreadPoolExecutor(16) as pool:
        list(pool.map(ask, enumerate(jobs[:warm], 1)))
        origin_call("/_reset")
        list(pool.map(ask, enumerate(jobs[warm:], warm + 1)))
    return 1 - len(origin_log()) / measured


def visitor(number):
    """Many visitors, so the measurement does not run into the edge's limit for one address."""
    return f"203.{number >> 16 & 255}.{number >> 8 & 255}.{number & 255}"


def measure(cluster: Cluster):
    # Latency of the hop: one request at a time, one host pair.
    for name in NAMES:
        cluster.remove_one(name)
    for name in NAMES:
        cluster.cell(name, family=4)
    for name in NAMES:
        serving(name)
    peers_up(*NAMES)

    numbers = itertools.count(1)

    def timed(address, paths):
        out = []
        for path in paths:
            started = time.perf_counter()
            answer = get(address, path, client=visitor(next(numbers)))
            assert answer[0] == 200, (path, len(out), answer)
            out.append((time.perf_counter() - started) * 1000)
        return out

    remote = paths_owned_by("edge-b", 400, "latency")
    local = paths_owned_by("edge-a", 400, "latency-local")
    rows = {
        "miss to origin, own key": timed(v4("edge-a"), local),
        "hit on this host": timed(v4("edge-a"), local),
        "miss to origin through the owner": timed(v4("edge-a"), remote),
    }
    time.sleep(2)
    rows["hit on the owner, through the hop"] = timed(v4("edge-a"), remote)
    for label, values in rows.items():
        values.sort()
        print(f"latency {label}: median {statistics.median(values):.2f} ms, p95 {values[int(len(values) * .95)]:.2f} ms, {len(values)} requests")

    # The hit ratio: 3 hosts with one cache each against one host with three times the cache.
    size = 100 * 1024
    one_area_mib = 1024 * 1024 // 13568  # the standard area of a cell with EDGE_CACHE_MAX_SIZE=1g
    objects = 2 * one_area_mib * 1024 * 1024 // size
    print(f"working set {objects} objects of 100 KiB; standard area {one_area_mib} MiB per host, {3 * 1024 * 1024 // 13568} MiB for the single host")
    for label, weights in (("uniform", [1] * objects), ("zipf 0.8", [1 / (r + 1) ** 0.8 for r in range(objects)])):
        for setup in ("one host with 3x cache", "3 hosts, one cache per PoP", "3 hosts, separate caches"):
            for name in (*NAMES, "single"):
                cluster.remove_one(name)
            if setup.startswith("one"):
                cluster.cell("single", peers=False, size="3g", address=f"{V4}.20")
                wait(lambda: get(f"{V4}.20", "/ready/0")[0] == 200, "single serving")
                addresses = [f"{V4}.20"]
            else:
                for name in NAMES:
                    cluster.cell(name, peers="PoP" in setup, size="1g", family=4)
                for name in NAMES:
                    serving(name)
                if "PoP" in setup:
                    peers_up(*NAMES)
                addresses = [v4(n) for n in NAMES]
            started = time.time()
            ratio = hit_ratio(addresses, objects, size, 8 * objects, 8 * objects, weights, 7)
            # The cache manager trims every few seconds, so say how far over its size a cache ran.
            names = ["single"] if setup.startswith("one") else NAMES
            held = [run("docker", "exec", f"{RUN}-{n}", "du", "-sm", "/var/cache/nginx/content/standard").stdout.split()[0] for n in names]
            print(f"hit ratio {label}, {setup}: {ratio * 100:.1f} % ({8 * objects} measured requests after {8 * objects} warm-up, "
                  f"{time.time() - started:.0f} s; standard area on disk afterwards {', '.join(held)} MiB)", flush=True)


def remove_one(self, name):
    container = f"{RUN}-{name}"
    if container in containers:
        run("docker", "rm", "-f", "-v", container, check=False)
        containers.remove(container)


Cluster.remove_one = remove_one


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--measure", action="store_true")
    parser.add_argument("--only-measure", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix=RUN) as directory:
        work = pathlib.Path(directory)
        work.chmod(0o755)
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=peer.example.test",
            "-keyout", str(work / "tls.key"), "-out", str(work / "tls.crt"))
        (work / "tls.key").chmod(0o644)
        cluster = Cluster(work)
        try:
            cluster.start_network()
            cluster.origin()
            wait(lambda: origin_call("/_reset") == b"ok", "origin")
            if not args.only_measure:
                behaviour(cluster)
            if args.measure or args.only_measure:
                measure(cluster)
        except BaseException:
            for container in containers:
                print(f"--- {container}", run("docker", "logs", "--tail", "40", container, check=False).stderr[-1500:], file=sys.stderr)
            raise
        finally:
            cluster.remove()
            run("docker", "network", "rm", cluster.network, check=False)


if __name__ == "__main__":
    main()
