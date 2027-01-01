#!/usr/bin/env python3
"""Real edge cell and the shipped virtual patches, over IPv4 and IPv6.

It is the accuracy check of the set. For every shipped patch the published test sample of the rule project (or a minimal inert
request that matches the rule's own pattern) is refused when the domain blocks and recorded when it logs, and ordinary requests
to the same paths are left alone. The clean corpus of the WAF baseline, 10,000 synthetic requests, must match nothing. It also
checks default off, a patch turned off, an allow rule, a skip_managed rule, the managed WAF beside the patches, the body limit
and an image whose set is invalid. Everything goes to disposable local containers.

A cell holds one client address to 100 requests a second with a burst of 200, whatever the domain allows. The load therefore
arrives on the PROXY protocol listeners, as from the gateway, with a new client address for at most 100 requests. An answer of
429 or 503 fails the run, because a request refused by a limit was never compared with a patch.

CDNF_COMPARE=1 also measures processor time and memory with the patches off and on. That is a short local comparison, not the
performance gate, which needs the benchmark host.
"""

import base64
import itertools
import json
import os
import pathlib
import re
import statistics
import subprocess
import tempfile
import time

import waf_corpus
from ip_lists_cell import write_runtime
from managed_waf import IMAGE, host, run

ROOT = pathlib.Path(__file__).resolve().parents[2]
NGINX = os.environ.get("CDNF_ORIGIN_IMAGE", "nginx:1.31.11-alpine")
PYTHON = os.environ.get("CDNF_CLIENT_IMAGE", "python:3.13-alpine3.22")
SAMPLES = json.loads((ROOT / "tests/e2e/fixtures/virtual-patch-samples.json").read_text())
PATCHES = json.loads((ROOT / "core/resources/contracts/virtual-patches.json").read_text())["patches"]
RUN_ID = f"cdnf-e2e-patches-{os.getpid()}"
CELL, ORIGIN, CLIENT = f"{RUN_ID}-cell", f"{RUN_ID}-origin", f"{RUN_ID}-client"
CLIENTS_NETWORK, ORIGIN_NETWORK = f"{RUN_ID}-clients", f"{RUN_ID}-origins"
CLIENT_NETWORKS = ("198.51.100.128/25", "2001:db8:cafe::/64")
CELL_ADDRESS = {4: "198.51.100.130", 6: "2001:db8:cafe::2"}
FIRST = "CVE-2017-9841"

# The client container answers one JSON line per job.
DRIVER = r"""
import base64, http.client, json, socket, sys
def connect(job, client):
    stream = socket.create_connection((job["to"], 8081), timeout=10)
    family = "TCP6" if ":" in client else "TCP4"
    stream.sendall(f"PROXY {family} {client} {job['to']} 40000 8081\r\n".encode())
    return stream
def open_http(job, client):
    connection = http.client.HTTPConnection(job["to"], 8081, timeout=10)
    connection.sock = connect(job, client)
    return connection
def one(job, connection):
    connection.request(job["method"], job["target"], body=job["body"].encode() if job.get("body") else None, headers=job["headers"])
    response = connection.getresponse()
    response.read()
    return {"status": response.status, "reason": response.getheader("X-CDNF-Security-Reason")}
for line in sys.stdin:
    job = json.loads(line)
    try:
        if "raw" in job:
            statuses = {}
            for number, raw in enumerate(job["raw"]):
                with connect(job, job["clients"][number // 100]) as stream:
                    stream.sendall(base64.b64decode(raw))
                    status = stream.recv(64).split()[1].decode()
                    while stream.recv(65536):
                        pass
                statuses[status] = statuses.get(status, 0) + 1
            answer = {"statuses": statuses}
        elif "repeat" in job:
            statuses = {}
            for start in range(0, job["repeat"], 100):
                connection = open_http(job, job["clients"][start // 100])
                for _ in range(min(100, job["repeat"] - start)):
                    status = one(job, connection)["status"]
                    statuses[str(status)] = statuses.get(str(status), 0) + 1
                connection.close()
            answer = {"statuses": statuses}
        else:
            connection = open_http(job, job["clients"][0])
            answer = one(job, connection)
            connection.close()
    except Exception as error:
        answer = {"error": repr(error)}
    print(json.dumps(answer), flush=True)
"""


class Client:
    def __init__(self) -> None:
        self.process = subprocess.Popen(["docker", "exec", "-i", CLIENT, "python3", "-u", "-c", DRIVER],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.visitors = itertools.count(1)

    def visitor(self, family: int) -> str:
        """An address no earlier request used. An IPv6 visitor is limited by its /64, so each one gets its own."""
        number = next(self.visitors)
        return f"2001:db8:{number:x}::1" if family == 6 else f"10.{number >> 16 & 255}.{number >> 8 & 255}.{number & 255}"

    def send(self, job: dict) -> dict:
        assert self.process.stdin and self.process.stdout
        family = 6 if ":" in job["to"] else 4
        count = len(job["raw"]) if "raw" in job else job.get("repeat", 1)
        job = {**job, "clients": [self.visitor(family) for _ in range(0, count, 100)]}
        self.process.stdin.write(json.dumps(job) + "\n")
        self.process.stdin.flush()
        answer = json.loads(self.process.stdout.readline())
        assert "error" not in answer, (str(job)[:300], answer)
        limited = {"429", "503"} & {str(status) for status in answer.get("statuses", {answer.get("status"): 1})}
        assert not limited, ("a limit refused the load before the patches saw it", str(job)[:300], answer)
        return answer

    def request(self, family: int, name: str, sample: dict, agent: str = "Browser/1") -> dict:
        headers = {"Host": name, "User-Agent": agent} | sample["headers"]
        return self.send({"to": CELL_ADDRESS[family], "method": sample["method"], "target": sample["target"], "headers": headers,
                          "body": sample.get("body")})

    def get(self, family: int, name: str, target: str, agent: str = "Browser/1", **extra: object) -> dict:
        return self.request(family, name, {"method": "GET", "target": target, "headers": {}, **extra}, agent)


DOMAINS = {
    "unchosen.patch.test": (901, None),
    "log.patch.test": (902, {"action": "log", "off": []}),
    "block.patch.test": (903, {"action": "block", "off": []}),
    "off-one.patch.test": (904, {"action": "block", "off": [FIRST]}),
    "allow.patch.test": (905, {"action": "block", "off": []}),
    "waf.patch.test": (906, {"action": "log", "off": []}),
    "clean.patch.test": (907, {"action": "log", "off": []}),
}


def configuration(origin: str) -> dict:
    hosts = {}
    for name, (identifier, choice) in DOMAINS.items():
        config = host("balanced" if identifier == 906 else "off", identifier == 906, 1048576 if identifier == 906 else 0, origin)
        config["domain"], config["domain_id"] = name, identifier
        security = config["security"]
        security["limits"].update({"requests_per_second": 100000, "request_burst": 100000, "connections_per_client": 4096,
                                   "connections_per_domain": 100000})
        security["allowed_methods"] = ["GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"]
        config["origin"]["private_allowlist"] = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
        if choice is not None:
            security["virtual_patches"] = choice
        if identifier == 905:
            security["rules"] = [
                {"id": number, "name": None, "priority": number, "action": action, "mode": "enforce", "expires_at": None, "rate_limit": None,
                 "conditions": [{"field": "header", "operator": "equals", "value": "yes", "name": header}]}
                for number, action, header in ((1, "allow", "X-Allow"), (2, "skip_managed", "X-Skip"))]
        hosts[name] = config
    return hosts


def access_rows() -> list[dict]:
    logs = run("docker", "logs", CELL)
    return [json.loads(line) for line in logs.stdout.splitlines() if line.startswith("{")]


def rows_by_agent() -> dict[str, dict]:
    time.sleep(1)  # the last access lines reach Docker after their responses
    return {row["user_agent"]: row for row in access_rows() if row.get("user_agent", "").startswith("check/")}


def check_patches(client: Client, family: int) -> None:
    expected: dict[str, tuple[str, str]] = {}
    normal: list[str] = []
    for cve, sample in SAMPLES.items():
        for index, attack in enumerate(sample["attack"]):
            for mode in ("block", "log"):
                agent = f"check/{family}/{mode}/{cve}/{index}"
                answer = client.request(family, f"{mode}.patch.test", attack, agent)
                expected[agent] = (cve, mode)
                if mode == "block":
                    assert answer["status"] == 403, (cve, index, answer)
                else:
                    assert answer["status"] != 403, (cve, index, answer)
            off = client.request(family, "unchosen.patch.test", attack, f"check/{family}/unchosen/{cve}/{index}")
            assert off["status"] != 403, (cve, index, off)
        for index, ordinary in enumerate(sample["normal"]):
            agent = f"check/{family}/normal/{cve}/{index}"
            answer = client.request(family, "block.patch.test", ordinary, agent)
            assert answer["status"] != 403, ("a normal request was refused", cve, index, answer)
            normal.append(agent)
    rows = rows_by_agent()
    for agent, (cve, mode) in expected.items():
        row = rows[agent]
        assert (row.get("security_rule"), row.get("security_reason")) == (cve, f"virtual_patch_{mode}"), (agent, row)
        assert row["security_action"] == ("block" if mode == "block" else "allow"), (agent, row)
    for agent in normal + [agent.replace(f"/{family}/block/", f"/{family}/unchosen/") for agent in expected if "/block/" in agent]:
        assert not rows[agent].get("security_rule"), (agent, rows[agent])
    print(f"IPv{family}: {len(SAMPLES)} patches stopped their samples and left {len(normal)} normal requests alone")


def check_choices(client: Client, family: int) -> None:
    attack = SAMPLES[FIRST]["attack"][0]
    target = attack["target"]
    assert client.request(family, "off-one.patch.test", attack)["status"] != 403, "a patch the domain turned off"
    assert client.request(family, "off-one.patch.test", SAMPLES["CVE-2024-57727"]["attack"][0])["status"] == 403, "the others stay"
    assert client.get(family, "allow.patch.test", target)["status"] == 403
    for header in ("X-Allow", "X-Skip"):
        assert client.get(family, "allow.patch.test", target, headers={header: "yes"})["status"] != 403, header
    # Encoded forms of the same path are the same path to the source rules.
    assert client.get(family, "block.patch.test", target.replace("eval-stdin", "%65val-stdin").upper().replace("%65VAL", "%65val"))["status"] == 403
    # Beside the managed WAF: the patch logs and the WAF still decides on its own.
    assert client.get(family, "waf.patch.test", "/?q=%3Cscript%3Ealert(1)%3C/script%3E")["status"] == 403
    client.get(family, "waf.patch.test", target, f"check/{family}/waf")
    # A request that both match: the managed WAF decides first, and the refusal is recorded as the WAF's.
    assert client.get(family, "waf.patch.test", target + "?q=%3Cscript%3Ealert(1)%3C/script%3E", f"check/{family}/both")["status"] == 403
    rows = rows_by_agent()
    assert rows[f"check/{family}/waf"].get("security_rule") == FIRST
    both = rows[f"check/{family}/both"]
    assert (both["security_action"], both["security_reason"], both["waf_action"], both["security_rule"]) == ("block", "waf_block", "block", "waf"), both
    # A body over the limit is not inspected and is not refused because of the patches.
    big = {"method": "POST", "target": "/api/v1/validate/code", "headers": {"Content-Type": "application/json"},
           "body": json.dumps({"code": "@exec(1)", "pad": "a" * 1100000})}
    assert client.request(family, "block.patch.test", big)["status"] != 403
    chunked = SAMPLES["CVE-2025-3248"]["attack"][0]
    assert client.request(family, "block.patch.test", chunked)["status"] == 403
    # The same field in a form upload is read too.
    boundary = "cdnf-boundary"
    form = {"method": "POST", "target": "/loginok.html", "headers": {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            "body": f'--{boundary}\r\nContent-Disposition: form-data; name="username"\r\n\r\nx]] io.popen(1)\r\n--{boundary}--\r\n'}
    assert client.request(family, "block.patch.test", form)["status"] == 403


def check_clean_corpus(client: Client) -> None:
    requests = waf_corpus.clean_corpus()
    assert len(requests) >= waf_corpus.MINIMUM_CLEAN_REQUESTS
    statuses: dict[str, int] = {}
    for start in range(0, len(requests), 500):
        batch = [base64.b64encode(waf_corpus.with_host_and_client(request, "clean.patch.test", "198.51.100.200")).decode()
                 for request in requests[start:start + 500]]
        for status, count in client.send({"to": CELL_ADDRESS[4], "raw": batch})["statuses"].items():
            statuses[status] = statuses.get(status, 0) + count
    time.sleep(2)
    rows = [row for row in access_rows() if row.get("hostname") == "clean.patch.test"]
    matched = [row for row in rows if row.get("security_rule")]
    assert len(rows) == len(requests), (len(rows), len(requests), statuses)
    assert not matched, matched[:5]
    print(f"clean corpus {waf_corpus.CLEAN_CORPUS_VERSION}: {len(requests)} requests, 0 matched a patch, answers {statuses}")


def cell_cpu() -> int:
    stat = run("docker", "exec", CELL, "cat", "/sys/fs/cgroup/cpu.stat").stdout
    return int(re.search(r"^usage_usec (\d+)", stat, re.M).group(1))


def worker_memory_kb() -> int:
    output = run("docker", "exec", CELL, "sh", "-c", "for p in $(pgrep -f 'nginx: worker'); do awk '/VmRSS/ {print $2}' /proc/$p/status; done").stdout
    return sum(int(line) for line in output.split())


def compare(client: Client) -> None:
    requests, rounds = 2000, 7
    near = SAMPLES["CVE-2020-11738"]["normal"][0]  # passes the combined path pattern and is then compared with the rules
    body = {"method": "POST", "target": "/wp-admin/admin-ajax.php", "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            "body": "action=save&" + "field=value&" * 340}
    plain = {"method": "GET", "target": "/assets/site.css?v=3", "headers": {}, "body": None}
    variants = {
        "off, other path": ("unchosen.patch.test", plain), "on, other path": ("block.patch.test", plain),
        "off, patched path": ("unchosen.patch.test", near), "on, patched path": ("block.patch.test", near),
        "off, patched path with 4 KB body": ("unchosen.patch.test", body), "on, patched path with 4 KB body": ("block.patch.test", body),
    }
    samples: dict[str, list[float]] = {name: [] for name in variants}
    for round_number in range(rounds + 1):
        for label, (name, sample) in variants.items():
            before = cell_cpu()
            answer = client.send({"to": CELL_ADDRESS[4], "method": sample["method"], "target": sample["target"], "body": sample.get("body"),
                                  "headers": {"Host": name, "User-Agent": "Browser/1"} | sample["headers"], "repeat": requests})
            assert "403" not in answer["statuses"], (label, answer)
            used = (cell_cpu() - before) / requests
            if round_number:  # the first round warms the cell
                samples[label].append(used)
    for label, values in samples.items():
        print(f"local comparison, {label}: median {statistics.median(values):.1f} us of cell CPU per request "
              f"(range {min(values):.1f} to {max(values):.1f}, {rounds} rounds of {requests})")


def start_cell(temporary: pathlib.Path, extra: list[str]) -> None:
    run("docker", "create", "--name", CELL, "--network", CLIENTS_NETWORK, "--ip", CELL_ADDRESS[4], "--ip6", CELL_ADDRESS[6],
        "--memory", "1g", "--cpus", "2",
        "-e", f"EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS={','.join(CLIENT_NETWORKS)}",
        "-e", "EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/active.json", "-e", "EDGE_STATUS_TOKEN=e2e", "-e", "EDGE_ACCESS_LOG_STDOUT=true",
        "-v", f"{temporary}:/var/lib/cdnfoundry/runtime:ro", *extra,
        "-v", f"{temporary / 'tls.crt'}:/run/edge/tls.crt:ro", "-v", f"{temporary / 'tls.key'}:/run/edge/tls.key:ro",
        "--tmpfs", "/var/cache/nginx:rw,noexec,nosuid,size=64m,mode=0777", IMAGE)
    run("docker", "network", "connect", ORIGIN_NETWORK, CELL)
    run("docker", "start", CELL)


def wait_ready(client: Client) -> None:
    deadline = time.monotonic() + 90
    while True:
        try:
            if client.get(4, "unchosen.patch.test", "/")["status"] == 200:
                return
        except AssertionError:
            pass
        assert time.monotonic() < deadline, "the cell did not start\n" + run("docker", "logs", CELL, check=False).stderr[-4000:]
        time.sleep(1)


def main() -> None:
    assert set(SAMPLES) == {patch["id"] for patch in PATCHES}, "every shipped patch needs an attack sample and a normal sample"
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-patches-") as directory:
        temporary = pathlib.Path(directory)
        temporary.chmod(0o755)
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=patch.test",
            "-keyout", str(temporary / "tls.key"), "-out", str(temporary / "tls.crt"))
        for item in (temporary / "tls.key", temporary / "tls.crt"):
            item.chmod(0o644)
        client = None
        try:
            run("docker", "network", "create", "--internal", "--ipv6", "--subnet", CLIENT_NETWORKS[0],
                "--subnet", CLIENT_NETWORKS[1], CLIENTS_NETWORK)
            run("docker", "network", "create", "--internal", ORIGIN_NETWORK)
            run("docker", "run", "-d", "--name", ORIGIN, "--network", ORIGIN_NETWORK, "--memory", "128m", "--cpus", "0.5", NGINX)
            origin = json.loads(run("docker", "inspect", ORIGIN).stdout)[0]["NetworkSettings"]["Networks"][ORIGIN_NETWORK]["IPAddress"]
            write_runtime(temporary / "active.json", configuration(origin), {}, "e2e-patches-1", 1)
            start_cell(temporary, [])
            run("docker", "run", "-d", "--name", CLIENT, "--network", CLIENTS_NETWORK, "--memory", "256m", "--cpus", "1", PYTHON, "sleep", "900")
            time.sleep(3)
            client = Client()
            wait_ready(client)

            for family in (4, 6):
                check_patches(client, family)
                check_choices(client, family)
            check_clean_corpus(client)

            if os.environ.get("CDNF_COMPARE") == "1":
                compare(client)
                memory_with = worker_memory_kb()

            # The platform switch: the edge receives no choice any more and every patch stops.
            stopped = configuration(origin)
            for config in stopped.values():
                config["security"].pop("virtual_patches", None)
            write_runtime(temporary / "active.json", stopped, {}, "e2e-patches-2", 2)
            deadline = time.monotonic() + 30
            while client.request(4, "block.patch.test", SAMPLES[FIRST]["attack"][0])["status"] == 403:
                assert time.monotonic() < deadline, "the cell kept patching"
                time.sleep(1)

            output = run("docker", "logs", CELL).stderr
            assert "attempt to" not in output and "stack traceback" not in output, output[-4000:]

            # The scoring listener is down: the patch logs, and the inline engine then refuses the same request. The refusal is the WAF's.
            run("docker", "rm", "-f", CELL)
            write_runtime(temporary / "active.json", configuration(origin), {}, "e2e-patches-inline", 3)
            start_cell(temporary, ["-e", "EDGE_SCORE_SOCKET=unix:/tmp/no-such-listener.sock"])
            wait_ready(client)
            for family in (4, 6):
                target = SAMPLES[FIRST]["attack"][0]["target"]
                assert client.get(family, "waf.patch.test", target, f"check/{family}/inline-patch")["status"] != 403
                assert client.get(family, "waf.patch.test", target + "?q=%3Cscript%3Ealert(1)%3C/script%3E", f"check/{family}/inline-both")["status"] == 403
            rows = rows_by_agent()
            for family in (4, 6):
                patched, both = rows[f"check/{family}/inline-patch"], rows[f"check/{family}/inline-both"]
                assert (patched["security_reason"], patched["waf_action"], patched["waf_body_limit"]) == ("virtual_patch_log", "pass", "scoring_failed"), patched
                assert (both["security_action"], both["security_reason"], both["waf_action"], both["waf_rule_id"], both["security_rule"]) == ("block", "waf_block", "block", 949110, "waf"), both
            print("with the scoring listener down, a refusal of the inline engine after a logged patch is recorded as the WAF's")

            # A set the cell cannot use is never half used: it serves without patches.
            run("docker", "rm", "-f", CELL)
            broken = temporary / "virtual-patches.json"
            broken.write_text('{"schema_version":1,"patches":[{"id":"CVE-2099-0001","groups":[[{"z":["URI"],"t":[],"m":"regex","p":"("}]]}]}')
            broken.chmod(0o644)
            write_runtime(temporary / "active.json", configuration(origin), {}, "e2e-patches-4", 4)
            start_cell(temporary, ["-v", f"{broken}:/etc/cdnfoundry/virtual-patches.json:ro"])
            wait_ready(client)
            assert client.request(4, "block.patch.test", SAMPLES[FIRST]["attack"][0])["status"] != 403
            if os.environ.get("CDNF_COMPARE") == "1":
                for _ in range(3):
                    for name in DOMAINS:
                        client.send({"to": CELL_ADDRESS[4], "method": "GET", "target": "/", "headers": {"Host": name}, "repeat": 500})
                print(f"local comparison, workers' resident memory: {memory_with} kB with the set after the runs, "
                      f"{worker_memory_kb()} kB for a fresh cell without one")
        finally:
            if client and client.process.stdin:
                client.process.stdin.close()
                client.process.wait(timeout=10)
            run("docker", "rm", "-f", "-v", CELL, ORIGIN, CLIENT, check=False)
            run("docker", "network", "rm", CLIENTS_NETWORK, ORIGIN_NETWORK, check=False)
    print("e2e virtual patches runtime qualification passed")


if __name__ == "__main__":
    main()
