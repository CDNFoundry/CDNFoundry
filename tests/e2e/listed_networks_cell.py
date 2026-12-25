#!/usr/bin/env python3
"""Real edge cell and visitors from a network on a public list, over IPv4 and IPv6.

The list holds documentation ranges on a private Docker network made for this test, beside as many other networks as the real
list has. It checks each action, that an allow rule and a verified crawler come first, that nobody else is touched, that an
expired list stops matching, and that the platform switch ends every action.

CDNF_COMPARE=1 also measures the processor time per request with the choice off and on. That is a short local comparison, not
the performance gate, which needs the benchmark host.
"""

import ipaddress
import json
import os
import pathlib
import tempfile
import time

import verified_crawlers_cell as base
from ip_lists_cell import compile_list, write_runtime
from managed_waf import IMAGE, host, run

LISTED, BROWSER, SEARCH = base.LISTED, base.BROWSER, base.SEARCH
CELL, ORIGIN, CLIENT = base.CELL, base.ORIGIN, base.CLIENT
SOURCE = "spamhaus_drop"
# A real version had 1,769 IPv4 and 91 IPv6 networks. These lie in ranges no visitor of the test uses.
OTHERS = [ipaddress.ip_network((0x2D000000 + index * 512, 24)) for index in range(1769)]
OTHERS += [ipaddress.ip_network((0x2A00 << 112 | index << 96, 48)) for index in range(91)]

DOMAINS = {
    "log.listed.test": (811, "log"),
    "block.listed.test": (812, "block"),
    "challenge.listed.test": (813, "challenge"),
    "off.listed.test": (814, None),
}


def configuration(origin: str) -> dict:
    hosts = {}
    for name, (identifier, action) in DOMAINS.items():
        config = host("off", False, 0, origin)
        config["domain"], config["domain_id"] = name, identifier
        config["security"]["limits"].update({"requests_per_second": 100000, "request_burst": 100000})
        config["origin"]["private_allowlist"] = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
        if action is not None:
            config["security"]["listed_networks"] = {"action": action}
        if action == "block":
            config["security"]["rules"] = [base.rule(4, "/allowed", "allow")]
            config["security"]["crawlers"] = {"search": True, "ai": False, "false_action": "log"}
        hosts[name] = config
    return hosts


def data_sets(expires_in: int = 3600) -> dict:
    compiled = compile_list([LISTED[4], LISTED[6], *OTHERS])
    return {**base.data_set(), "listed_networks": {"lists": [
        {"name": SOURCE, "expires_at": int(time.time()) + expires_in, "v4": compiled["v4"], "v6": compiled["v6"]}]}}


def check_family(visitors: base.Visitors, family: int) -> None:
    before = {identifier: visitors.events(identifier) for identifier, _ in DOMAINS.values()}

    def get(name: str, listed: bool, agent: str = BROWSER, path: str = "/", source: str | None = None) -> dict:
        return visitors.request(family, source or visitors.source(listed, family), name, agent, path)

    def gained(identifier: int, reason: str) -> int:
        return visitors.events(identifier).get(reason, 0) - before[identifier].get(reason, 0)

    for name in DOMAINS:
        assert get(name, False)["status"] == 200, (name, "a visitor from any other network is not touched")
    assert get("off.listed.test", True)["status"] == 200, "a domain that did not choose"
    assert get("log.listed.test", True)["status"] == 200
    assert gained(811, "listed_network_log") == 1

    refused = get("block.listed.test", True)
    assert refused["status"] == 403 and "Checking your browser" not in refused["body"], refused
    assert gained(812, "listed_network_block") == 1
    assert get("block.listed.test", True, path="/allowed")["status"] == 404, "the domain's own allow rule comes first"
    assert get("block.listed.test", True, SEARCH)["status"] == 200, "a verified crawler is never acted on"
    assert gained(812, "listed_network_block") == 1

    source = visitors.source(True, family)
    proof = get("challenge.listed.test", True, source=source)
    assert base.challenged(proof), proof
    assert gained(813, "listed_network_challenge") == 1
    base.solve(visitors, family, source, "challenge.listed.test", BROWSER, proof["body"])
    assert visitors.events(814).keys().isdisjoint({"listed_network_log", "listed_network_block", "listed_network_challenge"})
    print(f"IPv{family}: log, challenge and block acted on listed visitors only")


def compare(visitors: base.Visitors) -> None:
    """Alternating rounds, so a change of the host's load reaches every variant. Each address stays under the cell's own limit."""
    per_address, rounds = 150, 6
    variants = {"off": ("off.listed.test", False), "on, other visitor": ("log.listed.test", False), "on, listed visitor": ("log.listed.test", True)}
    samples: dict[str, list[float]] = {label: [] for label in variants}
    for number in range(rounds + 1):
        for label, (name, listed) in variants.items():
            time.sleep(2)
            started = base.cpu_microseconds()
            for index in range(base.SOURCES):
                answer = visitors.send({"to": base.CELL_ADDRESS[4], "port": 8080, "from": visitors.source(listed, 4, index), "method": "GET",
                                        "path": "/", "headers": {"Host": name, "User-Agent": BROWSER}, "repeat": per_address})
                assert answer["statuses"] == {"200": per_address}, (label, answer)
            if number:
                samples[label].append((base.cpu_microseconds() - started) / (per_address * base.SOURCES))
    for label, values in samples.items():
        print(f"local comparison, {label}: median {base.statistics.median(values):.1f} us of cell CPU per request "
              f"(range {min(values):.1f} to {max(values):.1f})")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-listed-") as directory:
        temporary = pathlib.Path(directory)
        temporary.chmod(0o755)
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=listed.test",
            "-keyout", str(temporary / "tls.key"), "-out", str(temporary / "tls.crt"))
        for item in (temporary / "tls.key", temporary / "tls.crt"):
            item.chmod(0o644)
        visitors = None
        try:
            run("docker", "network", "create", "--internal", "--ipv6", "--subnet", "198.51.100.0/25",
                "--subnet", "2001:db8:c0de::/64", base.CLIENTS_NETWORK)
            run("docker", "network", "create", "--internal", base.ORIGIN_NETWORK)
            run("docker", "run", "-d", "--name", ORIGIN, "--network", base.ORIGIN_NETWORK, "--memory", "128m", "--cpus", "0.5", base.NGINX)
            origin = json.loads(run("docker", "inspect", ORIGIN).stdout)[0]["NetworkSettings"]["Networks"][base.ORIGIN_NETWORK]["IPAddress"]
            active = temporary / "active.json"
            write_runtime(active, configuration(origin), data_sets(), "e2e-listed-1", 1)
            run("docker", "create", "--name", CELL, "--network", base.CLIENTS_NETWORK, "--ip", base.CELL_ADDRESS[4], "--ip6", base.CELL_ADDRESS[6],
                "--memory", "1g", "--cpus", "2",
                "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", "EDGE_STATUS_TOKEN=e2e",
                "-e", "EDGE_CHALLENGE_BITS=12", "-e", "EDGE_ACCESS_LOG_STDOUT=true",
                "-v", f"{temporary}:/var/lib/cdnfoundry/runtime:ro",
                "-v", f"{temporary / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{temporary / 'tls.key'}:/run/edge/tls.key:ro",
                "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", IMAGE)
            run("docker", "network", "connect", base.ORIGIN_NETWORK, CELL)
            run("docker", "start", CELL)
            run("docker", "run", "-d", "--name", CLIENT, "--network", base.CLIENTS_NETWORK, "--ip", "198.51.100.3", "--memory", "256m",
                "--cpus", "1", "--cap-add", "NET_ADMIN", base.PYTHON, "sleep", "600")
            for family, width in ((4, 25), (6, 64)):
                for block in (LISTED[family], base.UNLISTED[family]):
                    for index in range(1, base.SOURCES + 1):
                        run("docker", "exec", CLIENT, "ip", "addr", "add", f"{block[index]}/{width}", "dev", "eth0")
            time.sleep(3)  # an added IPv6 address is usable only after duplicate detection
            visitors = base.Visitors()
            deadline = time.monotonic() + 90
            while True:
                try:
                    if visitors.request(4, visitors.source(False, 4), "off.listed.test", BROWSER)["status"] == 200:
                        break
                except AssertionError:
                    pass
                assert time.monotonic() < deadline, "the cell did not start\n" + run("docker", "logs", CELL, check=False).stderr[-4000:]
                time.sleep(1)

            for family in (4, 6):
                check_family(visitors, family)

            expected = {("listed_network_log", "allow", SOURCE, 200), ("listed_network_block", "block", SOURCE, 403),
                        ("challenge_required", "block", SOURCE, 403)}
            limit, noted = time.monotonic() + 15, set()
            while noted != expected and time.monotonic() < limit:  # the access log is written in batches
                time.sleep(1)
                rows = [json.loads(line) for line in run("docker", "logs", CELL).stdout.splitlines() if line.startswith("{")]
                noted = {(row["security_reason"], row["security_action"], row["security_rule"], row["status"]) for row in rows
                         if row.get("security_rule") == SOURCE}
            assert noted == expected, noted

            if os.environ.get("CDNF_COMPARE") == "1":
                compare(visitors)

            def eventually_open(message: str) -> None:
                limit = time.monotonic() + 30
                while visitors.request(4, visitors.source(True, 4), "block.listed.test", BROWSER)["status"] != 200:
                    assert time.monotonic() < limit, message
                    time.sleep(1)

            write_runtime(active, configuration(origin), data_sets(-60), "e2e-listed-2", 2)
            eventually_open("an expired list still matched")
            write_runtime(active, configuration(origin), data_sets(), "e2e-listed-3", 3)
            limit = time.monotonic() + 30
            while visitors.request(4, visitors.source(True, 4), "block.listed.test", BROWSER)["status"] != 403:
                assert time.monotonic() < limit, "a current list did not match again"
                time.sleep(1)
            write_runtime(active, configuration(origin), base.data_set(), "e2e-listed-4", 4)
            eventually_open("the platform switch did not end the action")

            output = run("docker", "logs", CELL).stderr
            assert "attempt to" not in output and "stack traceback" not in output, output[-4000:]
            print("e2e listed networks runtime qualification passed")
        finally:
            if visitors is not None:
                visitors.close()
            run("docker", "rm", "-f", CELL, ORIGIN, CLIENT, check=False)
            run("docker", "network", "rm", base.CLIENTS_NETWORK, base.ORIGIN_NETWORK, check=False)


if __name__ == "__main__":
    main()
