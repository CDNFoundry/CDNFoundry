#!/usr/bin/env python3
"""The private network on real WireGuard interfaces, with every host a disposable container that has its own network.

Fleet's own engine drives it: it reads the hosts, proves private paths, installs the tunnels, checks them, rotates keys,
adds a node, fails a change and undoes one. Only the host package bootstrap is skipped, and there is no Docker or service
manager inside a host, so deploying bundles and the boot unit are not covered here.

The layout: `control` and `near` share a LAN. `far` is elsewhere and holds the same private address as `near`. `sixonly`
has its IPv4 UDP to the control node dropped. `edge6` and `hub6` have no usable public IPv4. `db1`, `db2`, `app1` are a
database standby, a witness, and an application node; `app1` joins the LAN of `control` for the encryption check.

Needs Docker and a kernel with WireGuard already loaded. Run: python3 tests/e2e/private_network.py
Everything it creates is named with one random prefix and removed at the end.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from cdnfoundry_fleet import actions, database_cluster, network, peer_cache  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402
from cdnfoundry_fleet.engine import FleetEngine  # noqa: E402
from cdnfoundry_fleet.ssh import Result, SshError, Target  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402

RUN = "cdnf-mesh-" + secrets.token_hex(3)
PREBUILT = os.environ.get("CDNF_MESH_IMAGE", "")
IMAGE = PREBUILT or RUN + "-host"
SUBNET = secrets.randbelow(200) + 20
WAN4, WAN6 = f"198.18.{SUBNET}", f"2001:db8:{SUBNET:x}::"
LAN, OTHER_LAN, BEHIND = f"10.231.{SUBNET}", f"10.232.{SUBNET}", f"10.233.{SUBNET}"
HOSTS = {"control-1": 10, "near": 11, "far": 12, "sixonly": 13, "edge6": 14, "hub6": 15, "db1": 16, "db2": 17, "app1": 18, "late": 19, "edge2": 20}
CREATED: list[str] = []
SEEN: list[bytes] = []
# The image of every simulated host. CDNF_MESH_IMAGE names one built from this beforehand.
HOST_DOCKERFILE = "FROM alpine:3.24\nRUN apk add --no-cache python3 wireguard-tools iproute2 iptables ip6tables\n"


def docker(*args: str, check: bool = True, stdin: bytes | None = None, timeout: int = 600) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, input=stdin, timeout=timeout, check=False)
    if check and done.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:6])} failed: {done.stderr.decode(errors='replace')[-800:]}")
    return done.stdout.decode(errors="replace").strip()


def pinned(service: str) -> str:
    text = (ROOT / "compose.prod.yml").read_text(encoding="utf-8")
    block = text[text.index(f"\n  {service}:\n"):]
    return re.search(r"image: (\S+@sha256:[0-9a-f]{64})", block).group(1)


def name(host: str) -> str:
    return f"{RUN}-{host}"


def sh(host: str, command: str, check: bool = True, stdin: bytes | None = None) -> str:
    return docker("exec", "-i", name(host), "sh", "-c", command, check=check, stdin=stdin)


class Containers:
    """Fleet's SSH transport, answered by `docker exec`."""

    def run(self, target: Target, command: str, *, stdin: bytes | None = None, check: bool = False, timeout: int | None = None) -> Result:
        if command == "sh -s" and stdin == actions.PREREQUISITES:
            return Result(0, "", "")
        done = subprocess.run(["docker", "exec", "-i", name(target.name), "sh", "-c", command], input=stdin or b"", capture_output=True,
                              timeout=timeout or 120, check=False)
        SEEN.extend([stdin or b"", done.stdout, done.stderr, command.encode()])
        result = Result(done.returncode, done.stdout.decode(errors="replace"), done.stderr.decode(errors="replace"))
        if check and not result.ok:
            raise SshError(f"{target.name}: `{command[:80]}` failed: {(result.stderr or result.stdout).strip()[-400:]}")
        return result


def network_create(label: str, *options: str) -> None:
    docker("network", "create", *options, f"{RUN}-{label}")
    CREATED.append(f"network:{RUN}-{label}")


def run_container(label: str, *options: str) -> None:
    docker("run", "-d", "--name", name(label), *options)
    CREATED.append(f"container:{name(label)}")


def setup() -> None:
    if not PREBUILT:
        build = Path(tempfile.mkdtemp(prefix="cdnf-mesh-build-"))
        (build / "Dockerfile").write_text(HOST_DOCKERFILE, encoding="utf-8")
        docker("build", "-q", "-t", IMAGE, str(build))
        CREATED.append(f"image:{IMAGE}")
    network_create("wan", "--ipv6", "--subnet", f"{WAN4}.0/24", "--subnet", f"{WAN6}/64")
    network_create("lan", "--subnet", f"{LAN}.0/24")
    network_create("otherlan", "--subnet", f"{OTHER_LAN}.0/24")
    network_create("behind", "--subnet", f"{BEHIND}.0/24")
    for host, last in HOSTS.items():
        run_container(host, "--network", f"{RUN}-wan", "--ip", f"{WAN4}.{last}", "--ip6", f"{WAN6}{last:x}", "--cap-add", "NET_ADMIN",
                      "--sysctl", "net.ipv6.conf.all.disable_ipv6=0", "--sysctl", "net.ipv4.ip_forward=1", IMAGE, "sleep", "3600")
    docker("network", "connect", "--ip", f"{LAN}.2", f"{RUN}-lan", name("control-1"))
    docker("network", "connect", "--ip", f"{LAN}.3", f"{RUN}-lan", name("near"))
    docker("network", "connect", "--ip", f"{OTHER_LAN}.3", f"{RUN}-otherlan", name("far"))
    sh("far", f"ip addr add {LAN}.3/24 dev eth1")
    sh("sixonly", f"iptables -t raw -I PREROUTING -s {WAN4}.10 -p udp -j DROP; iptables -t raw -I OUTPUT -d {WAN4}.10 -p udp -j DROP")
    # A service published by Docker on `far`: the address is translated and forwarded to a container behind the host.
    docker("network", "connect", "--ip", f"{BEHIND}.2", f"{RUN}-behind", name("far"))
    run_container("behind", "--network", f"{RUN}-behind", "--ip", f"{BEHIND}.9", IMAGE, "sleep", "3600")


def inventory(state_dir: Path) -> FleetState:
    store = FleetState(state_dir)
    store.init({"operator_domain": "ops.example.com", "platform_domain": "example.net", "release": "v1.2.1", "acme_email": "ops@example.com"})
    roles = {"control-1": "control", "near": "dns", "far": "dns", "sixonly": "dns", "edge6": "edge", "hub6": "hub", "db1": "database", "db2": "database", "app1": "application", "edge2": "edge"}
    state = store.load()
    state["features"]["monitoring"] = {"mode": "colocated", "host": None}
    state["features"]["network"] = {"enabled": True}
    store._write(state)
    for host, role in roles.items():
        add(store, host, role)
    state = store.load()
    for node in state["nodes"].values():
        node["draining"] = False
    store._write(state)
    return store


def add(store: FleetState, host: str, role: str) -> None:
    last = HOSTS[host]
    payload = {"name": host, "role": role, "region": "eu", "location": host, "public_ipv4": f"{WAN4}.{last}", "public_ipv6": f"{WAN6}{last:x}", "bind_ipv4": "0.0.0.0"}
    if host in {"edge6", "hub6"}:
        # No usable public IPv4: a private address stands where a public one would.
        payload["public_ipv4"] = f"10.255.{SUBNET}.{last}"
    if host in {"edge6", "edge2"}:
        payload["pop"] = "sin"  # two edge hosts of one PoP, with no private network between them
    if host == "hub6":
        payload["extra_env"] = {"EDGE_ID": "hub6"}
    if role == "database":
        payload["database_member"] = "standby" if host == "db1" else "witness"
    with store.locked():
        store.add_node(store.load(), payload)


def listen(host: str, port: int, size: int = 16, delay: float = 0.0, address: str = "0.0.0.0") -> None:
    """A server that sends `size` MiB of a fixed pattern to each connection, pausing `delay` seconds after every MiB."""
    code = ("import socket,sys,threading,time\n"
            "s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind((sys.argv[1],int(sys.argv[2]))); s.listen(16)\n"
            "def serve(c):\n"
            "    for i in range(int(sys.argv[3])):\n"
            "        c.sendall(bytes([i%251])*(1<<20)); time.sleep(float(sys.argv[4]))\n"
            "    c.close()\n"
            "while True:\n"
            "    threading.Thread(target=serve,args=(s.accept()[0],),daemon=True).start()\n")
    sh(host, f"cat > /tmp/listen.py", stdin=code.encode())
    sh(host, f"nohup python3 /tmp/listen.py {address} {port} {size} {delay} >/dev/null 2>&1 &")


def fetch(host: str, address: str, port: int, timeout: int = 4) -> int:
    """The bytes received and checked, or -1 when the connection is refused or filtered."""
    code = ("import socket,sys\n"
            f"try: c=socket.create_connection(({address!r},{port}),timeout={timeout})\n"
            "except OSError: print(-1); raise SystemExit\n"
            "c.settimeout(30); n=0\n"
            "while True:\n"
            "    d=c.recv(65536)\n"
            "    if not d: break\n"
            "    for k in (0,len(d)-1): assert d[k]==((n+k)>>20)%251, 'corrupt'\n"
            "    n+=len(d)\n"
            "print(n)\n")
    return int(sh(host, "python3 -", stdin=code.encode()).splitlines()[-1])


def step(text: str) -> None:
    print(f"== {text}", flush=True)


def address(state, host: str) -> str:
    return state["features"]["network"]["nodes"][host]["address4"]


def postgres_and_etcd(state) -> None:
    """Streaming replication and a three-member etcd cluster whose traffic crosses the tunnel, with the rendered etcd settings."""
    step("PostgreSQL replication and etcd over the tunnel")
    database = pinned("control-db")
    etcd = pinned("etcd")
    control, standby = address(state, "control-1"), address(state, "db1")
    state = json.loads(json.dumps(state))
    state["features"]["database_cluster"] = {"active": True}
    for host in ("control-1", "db1", "db2"):
        node = state["nodes"][host]
        environment = database_cluster._etcd_environment(state, node)
        assert environment["ETCD_INITIAL_ADVERTISE_PEER_URLS"] == f"http://{address(state, host)}:2380"
        options = [item for key, value in environment.items() for item in ("-e", f"{key}={value}")]
        run_container(f"etcd-{host}", "--network", f"container:{name(host)}", *options, "-e", "ETCD_DATA_DIR=/tmp/etcd", etcd)
    deadline = time.monotonic() + 90
    while True:
        health = docker("exec", name("etcd-control-1"), "/usr/local/bin/etcdctl", "endpoint", "health", "--cluster", check=False)
        if health.count("is healthy") == 3:
            break
        assert time.monotonic() < deadline, f"etcd did not form a cluster over the tunnel: {health} {docker('logs', '--tail', '5', name('etcd-control-1'), check=False)}"
        time.sleep(2)
    run_container("pg-primary", "--network", f"container:{name('control-1')}", "-e", "POSTGRES_PASSWORD=e2e-only", database,
                  "-c", "port=5440", "-c", "listen_addresses=*", "-c", "wal_level=replica")

    def psql(container: str, port: int, query: str, check: bool = True) -> str:
        return docker("exec", name(container), "psql", "-h", "127.0.0.1", "-p", str(port), "-U", "postgres", "-tAc", query, check=check)

    deadline = time.monotonic() + 90
    while psql("pg-primary", 5440, "select 1", check=False) != "1":
        assert time.monotonic() < deadline, "the primary did not start"
        time.sleep(2)
    docker("exec", name("pg-primary"), "sh", "-c", 'echo "host replication postgres 0.0.0.0/0 scram-sha-256" >> "$PGDATA/pg_hba.conf"')
    psql("pg-primary", 5440, "select pg_reload_conf()")
    run_container("pg-standby", "--network", f"container:{name('db1')}", "-e", "PGPASSWORD=e2e-only", "--user", "postgres", database, "sh", "-c",
                  f"rm -rf /tmp/standby && pg_basebackup -h {control} -p 5440 -U postgres -D /tmp/standby -R -X stream && exec postgres -D /tmp/standby -c port=5441")
    psql("pg-primary", 5440, "create table t as select repeat('x', 1000) as v from generate_series(1, 100000)")
    deadline = time.monotonic() + 90
    while psql("pg-standby", 5441, "select count(*) from t", check=False) != "100000":
        assert time.monotonic() < deadline, "the standby did not receive the rows: " + docker("logs", "--tail", "10", name("pg-standby"), check=False)
        time.sleep(2)
    sender = psql("pg-primary", 5440, "select client_addr from pg_stat_replication")
    assert sender == standby, f"replication arrives from {sender}, not from the tunnel address {standby}"


def read_on_the_wire(host: str, text: str, action) -> int:
    """How many packets on the host's network, outside its tunnel interface, show `text` while `action` runs."""
    code = ("import socket,sys,time\n"
            "s=socket.socket(socket.AF_PACKET,socket.SOCK_RAW,socket.ntohs(3)); s.settimeout(0.2); open('/tmp/sniffing','w').close()\n"
            "end=time.monotonic()+5; found=seen=0\n"
            "while time.monotonic()<end:\n"
            "    try: data,where=s.recvfrom(65535)\n"
            "    except TimeoutError: continue\n"
            "    if where[0] in ('lo','cdnf0'): continue\n"
            "    seen+=1; found+=sys.argv[1].encode() in data\n"
            "assert seen, 'nothing was captured'\n"
            "print(found)\n")
    sh(host, "rm -f /tmp/sniffing; cat > /tmp/sniff.py", stdin=code.encode())
    found: list[str] = []
    sniffer = threading.Thread(target=lambda: found.append(sh(host, f"python3 /tmp/sniff.py {text}")))
    sniffer.start()
    sh(host, "for i in $(seq 50); do [ -f /tmp/sniffing ] && exit 0; sleep 0.1; done; exit 1")
    action()
    sniffer.join()
    return int(found[0])


def encrypted_data(store: FleetState, fleet: FleetEngine) -> None:
    """A real Valkey between two hosts of one LAN: its commands are readable on the wire until the data is sent through the tunnel."""
    step("encryption of data between hosts that share a private network")
    ops = fleet.network_ops()
    docker("network", "connect", "--ip", f"{LAN}.4", f"{RUN}-lan", name("app1"))
    valkey = pinned("redis")
    run_container("valkey", "--network", f"container:{name('control-1')}", valkey, "valkey-server", "--protected-mode", "no")
    run_container("valkey-client", "--network", f"container:{name('app1')}", valkey, "sleep", "600")

    def client(*command: str) -> str:
        target = store.load()["features"]["network"]["links"]["app1|control-1"]["addresses"]["control-1"]
        return docker("exec", name("valkey-client"), *command[:1], "-h", target, *command[1:])

    for encrypt, path in ((None, "private"), (True, "tunnel"), (False, "private")):
        ops.apply(encrypt=encrypt)
        link = store.load()["features"]["network"]["links"]["app1|control-1"]
        assert (link["path"], link["encrypted"]) == (path, path == "tunnel"), link
        marker = "session-" + secrets.token_hex(8)
        seen = read_on_the_wire("control-1", marker, lambda: client("valkey-cli", "set", "key", marker))
        assert client("valkey-cli", "get", "key") == marker
        assert (seen == 0) == (path == "tunnel"), f"{seen} packets show the command on the {path} path"
        speed = client("valkey-benchmark", "-t", "ping_mbulk", "-c", "1", "-n", "5000", "-q").splitlines()[-1].split("\r")[-1]
        print(f"   {path}: {seen} readable packets; one connection: {speed.strip()}", flush=True)


def shared_cache(store: FleetState, fleet: FleetEngine) -> None:
    """The hosts of a PoP that share a cache reach each other's listeners with no address entered, and only then."""
    step("one cache per PoP: paths and ports without an entered address")

    def switch(enabled: bool) -> None:
        with store.locked():
            store._write(peer_cache.set_enabled(store.load(), "sin", enabled))
        fleet.sync_network()

    switch(True)
    state = store.load()
    addresses = {host: peer_cache.dial(state, other, host) for host, other in (("edge2", "edge6"), ("edge6", "edge2"))}
    assert addresses == {host: [address(state, host)] for host in ("edge2", "edge6")}, addresses
    assert peer_cache.ready(state, "sin")
    for host, other in (("edge2", "edge6"), ("edge6", "edge2")):
        listen(host, 18601)
        listen(host, 18609)
        assert fetch(other, addresses[host][0], 18601) == 16 << 20, f"{other} cannot reach the peer listener of {host}"
        assert fetch(other, addresses[host][0], 18609) == -1, "a port beyond the peer listeners answers"
    assert fetch("far", addresses["edge2"][0], 18601) == -1, "a host outside the PoP reaches a peer listener"
    switch(False)
    assert "edge2|edge6" not in store.load()["features"]["network"]["links"]
    assert fetch("edge6", addresses["edge2"][0], 18601) == -1, "the port stays open after the cache is off"


def main() -> None:
    setup()
    store = inventory(Path(tempfile.mkdtemp(prefix="cdnf-mesh-state-")) / "state")
    fleet = FleetEngine(store.state_dir, ROOT, store.state_dir.parent / "bundles", transport=Containers(), say=lambda line: print("   " + line, flush=True))
    fleet.targets = lambda state=None: {host: Target(host, "192.0.2.1") for host in (state or store.load())["nodes"]}  # type: ignore[method-assign]
    ops = fleet.network_ops()

    step("plan")
    plan, _ = ops.plan()
    assert plan.refusals == [], plan.refusals
    assert plan.links["control-1|near"] == {"path": "private", "addresses": {"control-1": f"{LAN}.2", "near": f"{LAN}.3"}, "groups": []}
    assert plan.links["control-1|far"]["path"] == "tunnel", "the same private address elsewhere was taken for the same network"

    step("apply")
    ops.apply()
    state = store.load()
    links = state["features"]["network"]["links"]
    assert links["control-1|far"]["family"] == 4
    assert links["control-1|sixonly"]["family"] == 6, "IPv4 carries nothing to this host, so the tunnel dials IPv6"
    assert links["edge6|hub6"]["path"] == "tunnel" and links["edge6|hub6"]["family"] == 6
    assert "wireguard" not in sh("near", "ip -d link show"), "a host with only private paths gets no tunnel"
    assert "mtu 1420" in sh("far", "ip link show cdnf0")

    step("what a peer may reach")
    far = address(state, "far")
    listen("far", 9100, 64)
    listen("far", 5555)
    assert fetch("control-1", far, 9100) == 64 << 20, "a large transfer must pass the tunnel"
    assert fetch("control-1", far, 5555) == -1, "a port no role needs answers a peer"
    assert fetch("edge6", address(state, "hub6"), 9100) == -1
    listen("hub6", 8443)
    assert fetch("edge6", address(state, "hub6"), 8443) == 16 << 20, "the IPv6-only pair"
    # The public side: a host on the wan that routes the tunnel address to `far` itself gets nothing.
    sh("near", f"ip route replace {far}/32 via {WAN4}.12")
    assert fetch("near", far, 9100) == -1, "the tunnel address answers on a public interface"
    sh("near", f"ip route del {far}/32")
    assert fetch("near", f"{WAN4}.12", 5555) == 16 << 20, "the control of the test: the public address itself is not filtered by the tunnel rules"

    step("the forwarded path of published ports")
    sh("far", "iptables -C FORWARD -j DOCKER-USER 2>/dev/null || iptables -I FORWARD -j DOCKER-USER")
    iface = sh("far", f"ip -o -4 addr show | awk '/{BEHIND}\\./ {{print $2}}'")
    for port in (8083, 5555):
        sh("far", f"iptables -t nat -A PREROUTING -p tcp -d {far} --dport {port} -j DNAT --to-destination {BEHIND}.9:{port}")
        listen("behind", port)
    sh("far", f"iptables -t nat -A POSTROUTING -o {iface.split('@')[0]} -j MASQUERADE")
    assert fetch("control-1", far, 8083) == 16 << 20, "a published port a role needs"
    assert fetch("control-1", far, 5555) == -1, "a published port no role needs is forwarded"

    step("application listeners")
    listen("control-1", 5432)
    listen("app1", 8080)
    assert fetch("app1", address(state, "control-1"), 5432) == 16 << 20
    assert fetch("control-1", address(state, "app1"), 8080) == 16 << 20
    assert fetch("far", address(state, "control-1"), 5432) == -1, "only the application node reaches the database listener"

    encrypted_data(store, fleet)
    state = store.load()

    postgres_and_etcd(state)

    shared_cache(store, fleet)

    step("key rotation and a new node during a transfer")
    sh("far", "pkill -f '[l]isten.py 0.0.0.0 9100'; true")
    listen("far", 9100, 400, 0.05)
    outcome: list[object] = []
    transfer = threading.Thread(target=lambda: outcome.append(fetch("control-1", far, 9100)))
    transfer.start()
    time.sleep(3)
    before = sh("far", "wg show cdnf0 public-key")
    ops.rotate(["far"])
    assert sh("far", "wg show cdnf0 public-key") != before
    assert transfer.is_alive(), "the transfer ended before the rotation could be judged"
    add(store, "late", "dns")
    index = sh("far", "cat /sys/class/net/cdnf0/ifindex")
    fleet.sync_network()
    assert sh("far", "cat /sys/class/net/cdnf0/ifindex") == index and sh("control-1", "wg show cdnf0 peers | wc -l").strip() != "0"
    transfer.join(timeout=120)
    assert outcome == [400 << 20], f"the running transfer did not complete: {outcome}"
    assert fetch("control-1", address(store.load(), "late"), 22) == -1

    step("a change that fails returns to what was there")
    sh("near", "ip link set eth1 down")  # the private path is lost: the next apply must give this pair a tunnel
    sh("near", f"iptables -t raw -I PREROUTING -p udp -s {WAN4}.10 -j DROP; ip6tables -t raw -I PREROUTING -p udp -s {WAN6}a -j DROP")
    held = store.load()["features"]["network"]["links"]
    peers = sh("control-1", "wg show cdnf0 peers")
    try:
        ops.apply()
        raise AssertionError("a tunnel that carries nothing was accepted")
    except ValidationError as exc:
        assert "does not carry traffic" in str(exc)
    assert store.load()["features"]["network"]["links"] == held
    assert sorted(sh("control-1", "wg show cdnf0 peers").split()) == sorted(peers.split())
    assert "cdnf0" not in sh("near", "ip link show"), "the interface the failed change made is left behind"
    assert fetch("control-1", far, 8083) == 16 << 20
    sh("near", f"iptables -t raw -D PREROUTING -p udp -s {WAN4}.10 -j DROP; ip6tables -t raw -D PREROUTING -p udp -s {WAN6}a -j DROP")
    ops.apply()
    assert store.load()["features"]["network"]["links"]["control-1|near"]["path"] == "tunnel"

    step("status and rollback")
    assert [link for link in ops.status()["links"] if link["problem"]] == []
    sh("sixonly", "ip link del cdnf0")
    broken = [link for link in ops.status()["links"] if link["problem"]]
    assert [link["nodes"] for link in broken] == [["control-1", "sixonly"]], broken
    sh("sixonly", "python3 /etc/cdnfoundry/network/host.py up")
    sh("near", "ip link set eth1 up")
    ops.rollback()
    assert store.load()["features"]["network"]["links"]["control-1|near"]["path"] == "private"
    assert "cdnf0" not in sh("near", "ip link show")

    step("the private keys stay on their hosts")
    keys = [sh(host, "cat /etc/cdnfoundry/network/private.key") for host in ("control-1", "far", "sixonly", "edge6")]
    modes = {sh(host, "stat -c %a /etc/cdnfoundry/network/private.key") for host in ("control-1", "far")}
    assert modes == {"600"}
    files = [path.read_bytes() for path in store.state_dir.rglob("*") if path.is_file()]
    for key in keys:
        assert key and not any(key.encode() in blob for blob in (*files, *SEEN))

    step("turning it off")
    state = store.load()
    for host in ("db1", "db2", "app1"):
        with store.locked():
            store.remove_node(store.load(), host)
    assert ops.disable() == {"status": "disabled"}
    for host in ("control-1", "far", "hub6"):
        assert "cdnf0" not in sh(host, "ip link show")
        assert "CDNF-NET" not in sh(host, "iptables -S")
    assert not network.enabled(store.load())
    print("PASS")


def cleanup() -> None:
    for item in reversed(CREATED):
        kind, _, value = item.partition(":")
        if kind == "container":
            docker("rm", "-f", "-v", value, check=False)
        elif kind == "network":
            docker("network", "rm", value, check=False)
        else:
            docker("rmi", value, check=False)


if __name__ == "__main__":
    try:
        main()
    finally:
        cleanup()
