#!/usr/bin/env python3
"""The XDP packet filter against a real kernel with real packets, over IPv4 and IPv6.

A disposable privileged container with no network holds a veth pair between its own namespace (the protected host) and a
client namespace. The loader joins that namespace with only the capabilities the production service has. No interface or
bridge of this machine is touched. Needs Docker and a kernel with XDP links (5.9 or later).

Not covered, because it needs hardware: native driver mode on a NIC, 5 million packets a second, 50,000 queries a second.

Set PACKET_FILTER_IMAGE to test an image that is already built; otherwise it is built from edge-gateway/.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUN = f"cdnf-packet-filter-{uuid.uuid4().hex[:8]}"
IMAGE = os.environ.get("PACKET_FILTER_IMAGE", "cdnfoundry/edge-gateway:packet-filter-e2e")
LAB_IMAGE = "cdnfoundry/packet-filter-lab:e2e"
LAB, FILTER = f"{RUN}-lab", f"{RUN}-filter"
VOLUMES = (f"{RUN}-state", f"{RUN}-metrics")
STATE, METRICS = "/var/lib/cdnfoundry/packet-filter", "/var/lib/cdnfoundry/packet-filter-metrics"
ALLOW = "192.0.2.99,2001:db8:c::/64"


def docker(*args: str, check: bool = True, timeout: int = 900, stdin: str | None = None) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, input=stdin)
    if check and done.returncode:
        raise AssertionError(f"docker {' '.join(args[:4])} failed: {done.stderr.strip()[-600:]}")
    return done.stdout


def lab(command: str, check: bool = True) -> str:
    return docker("exec", LAB, "sh", "-ec", command, check=check, timeout=120)


def client(*args: object):
    return json.loads(lab("ip netns exec client python3 /lab/packet_filter_lab.py " + " ".join(map(str, args))))


def build() -> None:
    if "PACKET_FILTER_IMAGE" not in os.environ:
        docker("build", "-q", "-t", IMAGE, str(ROOT / "edge-gateway"))
    docker("build", "-q", "-t", LAB_IMAGE, "-", stdin=f"FROM {IMAGE}\nUSER root\nRUN apk add --no-cache python3 iproute2\n")


def start_lab() -> str:
    for volume in VOLUMES:
        docker("volume", "create", volume)
    docker("run", "-d", "--name", LAB, "--network", "none", "--privileged", "--sysctl", "net.ipv6.conf.all.disable_ipv6=0",
           "-v", f"{ROOT / 'tests/e2e/fixtures'}:/lab:ro", "--entrypoint", "sleep", LAB_IMAGE, "900")
    lab("""
    ip netns add client
    ip link add pub0 type veth peer name cli0
    ip link set cli0 netns client
    ip addr add 192.0.2.1/24 dev pub0
    for net in a b c; do ip addr add 2001:db8:$net::ffff/64 dev pub0 nodad; done
    ip link set pub0 up
    ip -n client link set lo up
    ip -n client link set cli0 up
    for address in 192.0.2.10 192.0.2.20 192.0.2.99; do ip -n client addr add $address/24 dev cli0; done
    for address in a::10 a::11 b::20 c::99; do ip -n client addr add 2001:db8:$address/64 dev cli0 nodad; done
    ip route add default via 192.0.2.254 dev pub0
    ip -6 route add default via 2001:db8:a::fffe dev pub0
    """)
    docker("exec", "-d", LAB, "python3", "/lab/packet_filter_lab.py", "serve")
    time.sleep(1)
    return lab("cat /sys/class/net/pub0/address").strip()


def start_filter(*, capabilities: tuple[str, ...] = ("NET_ADMIN", "BPF", "PERFMON"), **environment: str) -> None:
    docker("rm", "-f", FILTER, check=False)
    values = {"PACKET_FILTER_ALLOW": ALLOW, "PACKET_FILTER_SYN_PER_SECOND": "50", "PACKET_FILTER_UDP_PER_SECOND": "100", **environment}
    docker("run", "-d", "--name", FILTER, "--network", f"container:{LAB}", "--user", "0", "--cap-drop", "ALL",
           *[arg for cap in capabilities for arg in ("--cap-add", cap)], "--security-opt", "no-new-privileges:true", "--read-only",
           *[arg for key, value in values.items() for arg in ("-e", f"{key}={value}")],
           "-v", f"{VOLUMES[0]}:{STATE}", "-v", f"{VOLUMES[1]}:{METRICS}", "--entrypoint", "packet-filter", IMAGE, "run")


def status(until=lambda s: s["attached"] or s.get("reason")) -> dict:
    last = {}
    for _ in range(60):
        raw = docker("exec", FILTER, "packet-filter", "status", check=False)
        if raw:
            last = json.loads(raw)
            if until(last):
                return last
        time.sleep(0.5)
    raise AssertionError(f"the filter did not reach the expected state: {last}\n{docker('logs', FILTER, check=False)}")


def program_attached() -> bool:
    return "prog/xdp" in lab("ip -d link show dev pub0")


def counted() -> dict[str, int]:
    time.sleep(6)  # the loader publishes every five seconds
    return status()["packets"]


def traffic_works(label: str) -> None:
    for family in (4, 6):
        assert client("http", "other", family), f"{label}: HTTP over IPv{family} failed"
        assert client("dns", "other", family, 5) == 5, f"{label}: DNS over IPv{family} failed"


def check_filtering(mac: str) -> None:
    start_filter(PACKET_FILTER_INTERFACES="")  # empty: the interface of the default routes
    state = status()
    assert state["attached"] and program_attached(), state
    assert [i["name"] for i in state["interfaces"]] == ["pub0"], state
    assert state["interfaces"][0]["mode"] == "driver", state
    traffic_works("attached")
    print("PASS attached in driver mode to the default route interface; HTTP and DNS pass over IPv4 and IPv6")

    before = counted()
    sent = client("malformed", mac)
    after = counted()
    for family in ("4", "6"):
        key = f"ipv{family}/dropped/malformed"
        dropped = after.get(key, 0) - before.get(key, 0)
        assert dropped == sent[family], f"IPv{family}: sent {sent[family]} malformed packets, dropped {dropped}"
    traffic_works("after malformed packets")
    print(f"PASS all malformed packets dropped: {sent['4']} over IPv4, {sent['6']} over IPv6")

    for family in (4, 6):
        flooded = client("dns", "flooder", family, 1500)
        assert flooded < 700, f"IPv{family}: the flooding source had {flooded} of 1500 queries answered"
        assert client("dns", "other", family, 50) == 50, f"IPv{family}: another source was limited"
        assert client("dns", "management", family, 500) == 500, f"IPv{family}: management traffic was limited"
        print(f"PASS UDP IPv{family}: flooding source answered {flooded}/1500, other 50/50, management 500/500")

    result = client("established", mac)
    for family, row in result.items():
        assert row["before"] and row["after"], f"IPv{family}: an established connection was disturbed: {row}"
        # A source at its limit still gets its 50 a second, and about one attempt in twenty is one of them.
        assert row["opened_by_flooder"] <= 10, f"IPv{family}: the flooding source was not limited: {row}"
        assert row["new_from_other"] and row["new_from_management"], f"IPv{family}: another source was affected: {row}"
    assert result["6"]["opened_by_neighbour"] <= 10, f"an IPv6 /64 neighbour of the flooder must share its limit: {result['6']}"
    print("connections opened of 20 during the flood: " + ", ".join(f"IPv{family} flooder {row['opened_by_flooder']}" for family, row in result.items()) + f", IPv6 neighbour {result['6']['opened_by_neighbour']}")
    for family in (4, 6):
        before = counted()
        client("flood", mac, "management", family, 1000)
        assert counted().get(f"ipv{family}/dropped/syn_rate", 0) == before.get(f"ipv{family}/dropped/syn_rate", 0), "management SYNs were dropped"
    packets = counted()
    for family in ("ipv4", "ipv6"):
        assert packets[f"{family}/dropped/syn_rate"] > 1000 and packets[f"{family}/dropped/udp_rate"] > 500, packets
    metrics = docker("exec", FILTER, "cat", f"{METRICS}/cdnfoundry_packet_filter.prom")
    assert "cdnf_packet_filter_attached 1" in metrics and 'reason="syn_rate"' in metrics, metrics
    print("PASS SYN flood limited per source (IPv6 by /64); established TCP, other sources and management unaffected; counters exported")

    docker("kill", FILTER)
    for _ in range(20):
        if not program_attached():
            break
        time.sleep(0.5)
    assert not program_attached(), "a killed loader left its program attached"
    assert client("dns", "flooder", 4, 300) == 300
    print("PASS killing the loader removes the program")


def check_refusals(mac: str) -> None:
    for label, options, reason in (
        ("the kernel refuses the program (no BPF capability)", {"capabilities": ("NET_ADMIN",)}, "refused"),
        ("the object is not a program", {"PACKET_FILTER_OBJECT": "/etc/hostname"}, "read the program"),
        ("an interface does not exist", {"PACKET_FILTER_INTERFACES": "pub0,missing0"}, "missing0"),
    ):
        start_filter(**{"PACKET_FILTER_INTERFACES": "pub0", **options})
        state = status()
        assert not state["attached"] and reason in state["reason"], f"{label}: {state}"
        assert not program_attached(), f"{label}: a program stayed attached"
        docker("exec", FILTER, "packet-filter", "health")
        traffic_works(label)
        print(f"PASS {label}: reported, nothing attached, traffic works ({state['reason'][:90]})")

    start_filter(PACKET_FILTER_INTERFACES="pub0")
    assert status()["attached"]
    other = f"{RUN}-second"
    docker("run", "-d", "--name", other, "--network", f"container:{LAB}", "--user", "0", "--cap-add", "BPF", "--cap-add", "PERFMON",
           "--cap-add", "NET_ADMIN", "--tmpfs", STATE, "--tmpfs", METRICS, "-e", "PACKET_FILTER_INTERFACES=pub0", "--entrypoint", "packet-filter", IMAGE, "run")
    try:
        for _ in range(30):
            raw = docker("exec", other, "packet-filter", "status", check=False)
            if raw and json.loads(raw).get("reason"):
                break
            time.sleep(0.5)
        state = json.loads(raw)
        assert not state["attached"] and "refused the program" in state["reason"], state
        assert program_attached()
        traffic_works("occupied interface")
        print("PASS an interface that already carries a program is refused and keeps the first one")
    finally:
        docker("rm", "-f", other, check=False)


def check_generic_mode_and_confirmation() -> None:
    docker("rm", "-f", FILTER, check=False)
    lab("ip link set pub0 mtu 9000; ip -n client link set cli0 mtu 9000")  # veth has no driver mode at this size
    start_filter(PACKET_FILTER_INTERFACES="pub0", PACKET_FILTER_CONFIRM_SECONDS="10")
    state = status()
    assert state["attached"] and state["interfaces"][0]["mode"] == "generic" and not state["confirmed"], state
    traffic_works("generic mode")
    assert "cdnf_packet_filter_generic_mode 1" in docker("exec", FILTER, "cat", f"{METRICS}/cdnfoundry_packet_filter.prom")
    print("PASS generic mode is used when driver mode is refused, and reported")
    state = status(lambda s: not s["attached"])
    assert "not confirmed" in state["reason"] and not program_attached(), state
    traffic_works("after the confirmation deadline")
    print("PASS an unconfirmed filter detaches by itself")

    start_filter(PACKET_FILTER_INTERFACES="pub0", PACKET_FILTER_CONFIRM_SECONDS="10")
    assert status()["attached"]
    docker("exec", FILTER, "packet-filter", "confirm")
    time.sleep(16)
    assert status()["attached"] and program_attached()
    # A restart, as after a reboot, keeps a confirmed filter.
    docker("restart", "-t", "5", FILTER)
    time.sleep(16)
    state = status()
    assert state["attached"] and state["confirmed"] and program_attached(), state
    # What Fleet does before it changes a running filter: the loader has run far longer than its window, and still gets a new one.
    docker("run", "--rm", "--network", "none", "--user", "0", "-v", f"{VOLUMES[0]}:{STATE}", "--entrypoint", "packet-filter", IMAGE, "unconfirm")
    time.sleep(6)
    state = status()
    assert state["attached"] and not state["confirmed"] and program_attached(), state
    state = status(lambda s: not s["attached"])
    assert "not confirmed" in state["reason"] and not program_attached(), state
    print("PASS a withdrawn confirmation opens a new window, after which the filter detaches by itself")
    # A restart attaches it again, unconfirmed, as Fleet does after every change.
    docker("restart", "-t", "5", FILTER)
    assert status(lambda s: s["attached"])["confirmed"] is False
    docker("exec", FILTER, "packet-filter", "confirm")
    docker("stop", "-t", "10", FILTER)
    assert not program_attached(), "a stopped filter stayed attached"
    traffic_works("after stop")
    print("PASS a confirmed filter survives a restart; stopping it detaches and traffic works")


def main() -> None:
    build()
    try:
        mac = start_lab()
        traffic_works("without a filter")
        check_filtering(mac)
        check_refusals(mac)
        check_generic_mode_and_confirmation()
        print("PASS packet filter")
    finally:
        docker("rm", "-f", FILTER, LAB, check=False)
        docker("volume", "rm", "-f", *VOLUMES, check=False)


if __name__ == "__main__":
    main()
