#!/usr/bin/env python3
"""Real edge cell and verified crawlers, over IPv4 and IPv6.

Three kinds of visitor are sent to one cell: a true crawler (an address on the published list), a false one (the name from
another address) and an unknown client. Addresses are documentation ranges on a private Docker network made for this test,
never an operator's real networks. It checks that a verified crawler skips the challenge and nothing else, that the two
groups are separate, what each false-crawler action does, and that an incomplete or stale list never acts against anyone.

CDNF_COMPARE=1 also measures the processor time per request with the feature off and on. That is a short local comparison,
not the performance gate, which needs the benchmark host.
"""

import hashlib
import ipaddress
import json
import os
import pathlib
import re
import statistics
import subprocess
import tempfile
import time

from ip_lists_cell import compile_list, write_runtime
from managed_waf import IMAGE, host, run

NGINX = os.environ.get("CDNF_ORIGIN_IMAGE", "nginx:1.31.9-alpine")
PYTHON = os.environ.get("CDNF_CLIENT_IMAGE", "python:3.13-alpine3.22")
RUN_ID = f"cdnf-e2e-crawlers-{os.getpid()}"
CELL, ORIGIN, CLIENT = f"{RUN_ID}-cell", f"{RUN_ID}-origin", f"{RUN_ID}-client"
CLIENTS_NETWORK, ORIGIN_NETWORK = f"{RUN_ID}-clients", f"{RUN_ID}-origins"
CELL_ADDRESS = {4: "198.51.100.2", 6: "2001:db8:c0de::2"}
# The published list: one block in each family. Visitors outside it are anyone else.
LISTED = {4: ipaddress.ip_network("198.51.100.64/27"), 6: ipaddress.ip_network("2001:db8:c0de::100/120")}
UNLISTED = {4: ipaddress.ip_network("198.51.100.32/27"), 6: ipaddress.ip_network("2001:db8:c0de::200/120")}
SOURCES = 12

SEARCH = "Mozilla/5.0 (compatible; ExampleBot/2.1; +https://example.com/bot)"
AI = "Mozilla/5.0 (compatible; ExampleAI/1.0)"
STALE = "StaleBot/1.0"
IPV4_ONLY = "FourBot/1.0"
BROWSER = "Browser/1"

# The client container answers one JSON line per request, so a test chooses the source address of every request.
DRIVER = r"""
import http.client, json, sys, time
keep = {}
def send(job, connection=None):
    own = connection or http.client.HTTPConnection(job["to"], job["port"], timeout=10, source_address=(job["from"], 0) if job.get("from") else None)
    own.request(job["method"], job["path"], body=job.get("body"), headers=job["headers"])
    response = own.getresponse()
    body = response.read().decode("utf-8", "replace")
    result = {"status": response.status, "headers": {k.lower(): v for k, v in response.getheaders()}, "body": body}
    if connection is None:
        own.close()
    return result
for line in sys.stdin:
    job = json.loads(line)
    try:
        if "repeat" in job:
            connection = http.client.HTTPConnection(job["to"], job["port"], timeout=10, source_address=(job["from"], 0))
            started, statuses = time.monotonic(), {}
            for _ in range(job["repeat"]):
                status = send(job, connection)["status"]
                statuses[status] = statuses.get(status, 0) + 1
            connection.close()
            answer = {"statuses": statuses, "seconds": time.monotonic() - started}
        else:
            answer = send(job)
    except Exception as error:
        answer = {"error": repr(error)}
    print(json.dumps(answer), flush=True)
"""


class Visitors:
    def __init__(self) -> None:
        self.process = subprocess.Popen(["docker", "exec", "-i", CLIENT, "python3", "-u", "-c", DRIVER],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.used = {(listed, family): 0 for listed in (True, False) for family in (4, 6)}

    def source(self, listed: bool, family: int, index: int | None = None) -> str:
        """A fresh address each time, so one case's refusals never count against the next."""
        if index is None:
            index = self.used[(listed, family)] % SOURCES
            self.used[(listed, family)] += 1
        return str((LISTED if listed else UNLISTED)[family][index + 1])

    def send(self, job: dict) -> dict:
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(json.dumps(job) + "\n")
        self.process.stdin.flush()
        answer = json.loads(self.process.stdout.readline())
        assert "error" not in answer, (job, answer)
        return answer

    def request(self, family: int, source: str, name: str, agent: str, path: str = "/", method: str = "GET",
                headers: dict | None = None, body: str | None = None, port: int = 8080) -> dict:
        return self.send({"to": CELL_ADDRESS[family], "port": port, "from": source, "method": method, "path": path, "body": body,
                          "headers": {"Host": name, "User-Agent": agent, "Accept": "text/html"} | (headers or {})})

    def status_port(self, path: str, body: dict | None = None) -> dict:
        return self.send({"to": CELL_ADDRESS[4], "port": 9080, "method": "POST" if body else "GET", "path": path,
                          "body": json.dumps(body) if body else None,
                          "headers": {"X-Edge-Status-Token": "e2e", "Content-Type": "application/json"}})

    def events(self, domain_id: int) -> dict[str, int]:
        report = json.loads(self.status_port("/passive-failures")["body"])
        return {row["reason_code"]: row["count"] for row in report.get("security") or [] if row["domain_id"] == domain_id}

    def close(self) -> None:
        assert self.process.stdin
        self.process.stdin.close()
        self.process.wait(timeout=10)


def rule(identifier: int, path: str, action: str, rate: int | None = None) -> dict:
    limit = None if rate is None else {"key": "client_ip", "threshold": rate, "period_seconds": 600, "duration_seconds": 60}
    return {"id": identifier, "name": None, "priority": identifier, "action": action, "mode": "enforce", "expires_at": None,
            "rate_limit": limit, "conditions": [{"field": "path", "operator": "equals", "value": path}]}


DOMAINS = {
    "log.crawler.test": (801, {"search": True, "ai": True, "false_action": "log"}),
    "block.crawler.test": (802, {"search": True, "ai": True, "false_action": "block"}),
    "challenge.crawler.test": (803, {"search": True, "ai": True, "false_action": "challenge"}),
    "searchonly.crawler.test": (804, {"search": True, "ai": False, "false_action": "log"}),
    "nochoice.crawler.test": (805, None),
    "rules.crawler.test": (806, {"search": True, "ai": True, "false_action": "log"}),
    # No incident: the two sides of the processor comparison.
    "off.crawler.test": (807, None),
    "on.crawler.test": (808, {"search": True, "ai": True, "false_action": "log"}),
    # No crawlers and no incident: what a challenge rule records. A domain's heartbeat keeps five reasons, so it has its own.
    "events.crawler.test": (809, None),
}
INCIDENT = [801, 802, 803, 804, 805, 806]


def configuration(origin: str) -> dict:
    hosts = {}
    for name, (identifier, choice) in DOMAINS.items():
        config = host("balanced" if identifier == 806 else "off", identifier == 806, 1048576 if identifier == 806 else 0, origin)
        config["domain"], config["domain_id"] = name, identifier
        config["security"]["limits"].update({"requests_per_second": 100000, "request_burst": 100000})
        config["origin"]["private_allowlist"] = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
        if choice is not None:
            config["security"]["crawlers"] = choice
        if identifier == 806:
            config["security"]["rules"] = [rule(1, "/blocked", "block"), rule(2, "/proof", "challenge"), rule(3, "/limited", "block", 3)]
        if identifier == 809:
            config["security"]["rules"] = [rule(2, "/proof", "challenge")]
            config["security"]["platform_rules"] = [rule(9, "/platform-proof", "challenge") | {"id": "p9"}]
        if identifier == 802:
            config["security"]["rules"] = [rule(4, "/allowed", "allow")]
        hosts[name] = config
    return hosts


def data_set() -> dict:
    listed = compile_list([LISTED[4], LISTED[6]])
    now = int(time.time())

    def crawler(name: str, group: str, complete: bool, current_until: int) -> dict:
        return {"name": name, "group": group, "agent": name, "complete": complete, "current_until": current_until,
                "v4": listed["v4"], "v6": listed["v6"]}

    return {"crawlers": {"crawlers": [crawler("examplebot", "search", True, now + 3600),
                                      crawler("exampleai", "ai", False, now + 3600),
                                      crawler("stalebot", "search", True, now - 60),
                                      {**crawler("fourbot", "search", True, now + 3600), "v6": []}]}}


def challenged(answer: dict) -> bool:
    return answer["status"] == 403 and "Checking your browser" in answer["body"]


def leading_zero_bits(digest: bytes) -> int:
    value = int.from_bytes(digest, "big")
    return len(digest) * 8 - value.bit_length()


def solve(visitors: Visitors, family: int, source: str, name: str, agent: str, page: str) -> None:
    """A false crawler that is challenged can still prove itself a browser, like anyone else."""
    seed = re.search(r'var seed="([^"]+)"', page).group(1)
    bits = int(re.search(r",bits=(\d+),", page).group(1))
    counter = 0
    while leading_zero_bits(hashlib.sha256(f"{seed}:{counter}".encode()).digest()) < bits:
        counter += 1
    answer = visitors.request(family, source, name, agent, "/.cdnf/challenge", "POST",
                              {"Content-Type": "application/x-www-form-urlencoded"}, f"seed={seed}&counter={counter}")
    assert answer["status"] == 204, answer
    cookie = answer["headers"]["set-cookie"].split(";", 1)[0]
    assert visitors.request(family, source, name, agent, headers={"Cookie": cookie})["status"] == 200


def check_family(visitors: Visitors, family: int) -> None:
    def get(name: str, listed: bool, agent: str, path: str = "/", source: str | None = None) -> dict:
        return visitors.request(family, source or visitors.source(listed, family), name, agent, path)

    before = {identifier: visitors.events(identifier) for identifier, _ in DOMAINS.values()}

    def gained(identifier: int, reason: str) -> int:
        return visitors.events(identifier).get(reason, 0) - before[identifier].get(reason, 0)

    # A true crawler skips the challenge. Everyone else still gets it, whatever they call themselves.
    assert get("log.crawler.test", True, SEARCH)["status"] == 200
    assert get("log.crawler.test", True, AI)["status"] == 200
    assert challenged(get("log.crawler.test", True, BROWSER)), "a listed address alone is not a crawler"
    assert challenged(get("log.crawler.test", False, BROWSER)), "an unknown client"
    assert challenged(get("nochoice.crawler.test", True, SEARCH)), "a domain that did not choose"
    assert gained(801, "crawler_challenge_skipped") == 2
    assert visitors.events(805).keys().isdisjoint({"crawler_challenge_skipped", "crawler_false"})

    # The two groups are separate.
    assert get("searchonly.crawler.test", True, SEARCH)["status"] == 200
    assert challenged(get("searchonly.crawler.test", True, AI))

    # A false crawler: logged by default and then treated like anyone, refused, or challenged.
    assert challenged(get("log.crawler.test", False, SEARCH))
    assert gained(801, "crawler_false") == 1
    refused = get("block.crawler.test", False, SEARCH)
    assert refused["status"] == 403 and "Checking your browser" not in refused["body"], refused
    assert gained(802, "crawler_false_block") == 1
    # 404 is the origin's answer for a path it does not have: the request reached it.
    assert get("block.crawler.test", False, SEARCH, "/allowed")["status"] == 404, "the domain's own allow rule comes first"
    assert gained(802, "crawler_false_block") == 1
    source = visitors.source(False, family)
    proof = get("challenge.crawler.test", False, SEARCH, source=source)
    assert challenged(proof)
    assert gained(803, "crawler_false_challenge") == 1
    solve(visitors, family, source, "challenge.crawler.test", SEARCH, proof["body"])

    # A list that is not known to be complete, and a stale one, never act against anyone. Both still verify.
    for agent in (AI, STALE):
        answer = get("block.crawler.test", False, agent)
        assert challenged(answer), (agent, answer["status"], answer["body"][:200])
        assert get("block.crawler.test", True, agent)["status"] == 200
    assert gained(802, "crawler_false_block") == 1

    # A complete list with IPv4 networks only names a false crawler over IPv4 and says nothing about an IPv6 visitor.
    answer = get("block.crawler.test", False, IPV4_ONLY)
    assert answer["status"] == 403 and challenged(answer) == (family == 6), (family, answer["status"], answer["body"][:200])
    assert gained(802, "crawler_false_block") == (2 if family == 4 else 1)

    # Only the challenge is skipped: firewall blocks, custom challenges, rate limits and the WAF still apply.
    assert get("rules.crawler.test", True, SEARCH)["status"] == 200
    assert get("rules.crawler.test", True, SEARCH, "/blocked")["status"] == 403
    assert challenged(get("rules.crawler.test", True, SEARCH, "/proof")), "the domain's own challenge rule applies to a crawler"
    # A challenge rule names itself in the events, though its refusal ends the request.
    assert challenged(get("events.crawler.test", False, BROWSER, "/proof"))
    assert challenged(get("events.crawler.test", False, BROWSER, "/platform-proof"))
    named_events = (gained(809, "custom_rule_challenge"), gained(809, "platform_rule_challenge"))
    assert named_events == (1, 1), (named_events, visitors.events(809))
    source = visitors.source(True, family)
    limited = [get("rules.crawler.test", True, SEARCH, "/limited", source)["status"] for _ in range(5)]
    assert limited[:3] == [404, 404, 404] and set(limited[3:]) == {429}, limited
    attack = get("rules.crawler.test", True, SEARCH, "/?q=%3Cscript%3Ealert(1)%3C/script%3E")
    assert attack["status"] == 403 and "Checking your browser" not in attack["body"], attack
    print(f"IPv{family}: true, false and unknown visitors behaved as documented")


def cpu_microseconds() -> int:
    stat = run("docker", "exec", CELL, "cat", "/sys/fs/cgroup/cpu.stat").stdout
    return int(re.search(r"^usage_usec (\d+)", stat, re.M).group(1))


def compare(visitors: Visitors) -> None:
    # The cell limits one address to 100 requests a second with a burst of 200, so a round is spread over the listed addresses
    # and followed by a pause that empties each address's bucket.
    per_address, rounds = 150, 7
    requests = per_address * SOURCES
    variants = {
        "off (domain did not choose)": ("off.crawler.test", SEARCH),
        "on, browser user agent": ("on.crawler.test", BROWSER),
        "on, verified crawler": ("on.crawler.test", SEARCH),
    }
    samples: dict[str, list[float]] = {name: [] for name in variants}
    for round_number in range(rounds + 1):
        for label, (name, agent) in variants.items():
            time.sleep(2)
            before = cpu_microseconds()
            for index in range(SOURCES):
                answer = visitors.send({"to": CELL_ADDRESS[4], "port": 8080, "from": visitors.source(True, 4, index), "method": "GET",
                                        "path": "/", "headers": {"Host": name, "User-Agent": agent}, "repeat": per_address})
                assert answer["statuses"] == {"200": per_address}, (label, answer)
            used = (cpu_microseconds() - before) / requests
            if round_number:  # the first round warms the cell
                samples[label].append(used)
    for label, values in samples.items():
        print(f"local comparison, {label}: median {statistics.median(values):.1f} us of cell CPU per request "
              f"(range {min(values):.1f} to {max(values):.1f}, {rounds} rounds of {requests})")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-crawlers-") as directory:
        temporary = pathlib.Path(directory)
        temporary.chmod(0o755)
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=crawler.test",
            "-keyout", str(temporary / "tls.key"), "-out", str(temporary / "tls.crt"))
        for item in (temporary / "tls.key", temporary / "tls.crt"):
            item.chmod(0o644)
        visitors = None
        try:
            run("docker", "network", "create", "--internal", "--ipv6", "--subnet", "198.51.100.0/25",
                "--subnet", "2001:db8:c0de::/64", CLIENTS_NETWORK)
            run("docker", "network", "create", "--internal", ORIGIN_NETWORK)
            run("docker", "run", "-d", "--name", ORIGIN, "--network", ORIGIN_NETWORK, "--memory", "128m", "--cpus", "0.5", NGINX)
            origin = json.loads(run("docker", "inspect", ORIGIN).stdout)[0]["NetworkSettings"]["Networks"][ORIGIN_NETWORK]["IPAddress"]
            write_runtime(temporary / "active.json", configuration(origin), data_set(), "e2e-crawlers-1", 1)
            run("docker", "create", "--name", CELL, "--network", CLIENTS_NETWORK, "--ip", CELL_ADDRESS[4], "--ip6", CELL_ADDRESS[6],
                "--memory", "1g", "--cpus", "2",
                "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", "EDGE_STATUS_TOKEN=e2e",
                "-e", "EDGE_CHALLENGE_BITS=12", "-e", "EDGE_ACCESS_LOG_STDOUT=true",
                "-v", f"{temporary}:/var/lib/cdnfoundry/runtime:ro",
                "-v", f"{temporary / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{temporary / 'tls.key'}:/run/edge/tls.key:ro",
                "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", IMAGE)
            run("docker", "network", "connect", ORIGIN_NETWORK, CELL)
            run("docker", "start", CELL)
            run("docker", "run", "-d", "--name", CLIENT, "--network", CLIENTS_NETWORK, "--ip", "198.51.100.3", "--memory", "256m",
                "--cpus", "1", "--cap-add", "NET_ADMIN", PYTHON, "sleep", "900")
            for family, width in ((4, 25), (6, 64)):
                for block in (LISTED[family], UNLISTED[family]):
                    for index in range(1, SOURCES + 1):
                        run("docker", "exec", CLIENT, "ip", "addr", "add", f"{block[index]}/{width}", "dev", "eth0")
            time.sleep(3)  # an added IPv6 address is usable only after duplicate detection
            visitors = Visitors()
            deadline = time.monotonic() + 90
            while True:
                try:
                    visitors.status_port("/health-state")
                    if visitors.request(4, visitors.source(True, 4), "off.crawler.test", BROWSER)["status"] == 200:
                        break
                except AssertionError:
                    pass
                assert time.monotonic() < deadline, "the cell did not start\n" + run("docker", "logs", CELL, check=False).stderr[-4000:]
                time.sleep(1)

            for identifier in INCIDENT:
                command = {"task_id": f"crawlers-{identifier}", "action": "security_overlay", "domain_id": identifier, "sequence": 1,
                           "state": "restricted", "incident": {"expires_at": int(time.time()) + 600, "methods": ["GET", "HEAD", "POST"],
                                                               "max_body_bytes": 1024, "challenge": True,
                                                               "waf": {"mode": "block"}}}
                answer = visitors.status_port("/control", command)
                assert answer["status"] == 200, (command, answer)

            for family in (4, 6):
                check_family(visitors, family)

            # A false crawler that is only logged is never counted against the client, however often it comes.
            source = visitors.source(False, 4)
            answers = [visitors.request(4, source, "on.crawler.test", SEARCH)["status"] for _ in range(60)]
            assert set(answers) == {200}, answers

            logs = run("docker", "logs", CELL)
            rows = [json.loads(line) for line in logs.stdout.splitlines() if line.startswith("{")]
            skipped = [row for row in rows if row.get("security_reason") == "crawler_challenge_skipped"]
            assert skipped and all(row["status"] in (200, 404) and row["security_action"] == "allow" for row in skipped), skipped[:3]
            refused = [row for row in rows if row.get("security_reason") == "crawler_false_block"]
            assert refused and all(row["status"] == 403 and row["security_action"] == "block" for row in refused), refused[:3]

            named = {(row["path"], row.get("security_rule")) for row in rows if row.get("security_reason") == "challenge_required"}
            assert {("/proof", "r2"), ("/platform-proof", "p9")} <= named, named

            if os.environ.get("CDNF_COMPARE") == "1":
                compare(visitors)

            # The platform switch off: the data set leaves the edge, so nothing is verified and nothing is marked false.
            write_runtime(temporary / "active.json", configuration(origin), {}, "e2e-crawlers-2", 2)
            deadline = time.monotonic() + 30
            while not challenged(visitors.request(4, visitors.source(True, 4), "log.crawler.test", SEARCH)):
                assert time.monotonic() < deadline, "the cell kept the removed data set"
                time.sleep(1)
            unmarked = visitors.events(802).get("crawler_false_block", 0)
            assert challenged(visitors.request(4, visitors.source(False, 4), "block.crawler.test", SEARCH))
            assert visitors.events(802).get("crawler_false_block", 0) == unmarked

            output = run("docker", "logs", CELL).stderr
            assert "attempt to" not in output and "stack traceback" not in output, output[-4000:]
        finally:
            if visitors:
                visitors.close()
            run("docker", "rm", "-f", "-v", CELL, ORIGIN, CLIENT, check=False)
            run("docker", "network", "rm", CLIENTS_NETWORK, ORIGIN_NETWORK, check=False)
    print("e2e verified crawlers runtime qualification passed")


if __name__ == "__main__":
    main()
