#!/usr/bin/env python3
"""Large change and load storms against a staging fleet, through the public API and the real PoPs.

  dns     Bulk-create, bulk-update and bulk-delete thousands of records in one DNS-only zone, then a burst of single-record
          changes, and time until every record answers correctly on every PoP. SOA serials must never go backwards.
  config  Import hundreds of firewall rules, fire hundreds of single rule changes, and time until the domain's edges run
          the result, while a probe keeps requesting the domain through every PoP.
  dnsload Offer rising query rates to every PoP with dnsperf and record answered rate, loss and latency.

DNS answers are read from a vantage host over SSH (`--via`), because some networks rewrite DNS on the way. Everything
the run creates is removed at the end; the report names no addresses or hostnames beyond what the operator passed.
"""

import argparse
import datetime
import http.client
import json
from pathlib import Path
import re
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid


class Api:
    def __init__(self, control, token):
        self.control = control.rstrip("/")
        self.token = token

    def call(self, method, path, payload=None, allow=(200, 201, 202, 204), timeout=120):
        headers = {"Accept": "application/json", "Authorization": "Bearer " + self.token}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            headers["Idempotency-Key"] = str(uuid.uuid4())
        request = urllib.request.Request(self.control + "/api" + path, headers=headers, method=method,
                                         data=json.dumps(payload).encode() if payload is not None else None)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status, body = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read()
        data = json.loads(body) if body else None
        if status not in allow:
            raise RuntimeError(f"{method} {path} answered {status}: {str(data)[:500]}")
        return data


class Vantage:
    """Runs dig and dnsperf on a host that sees real DNS answers."""

    def __init__(self, target, known_hosts):
        self.base = ["ssh", "-o", "BatchMode=yes", "-o", f"UserKnownHostsFile={known_hosts}", target]

    def run(self, command, stdin=None, timeout=900):
        result = subprocess.run(self.base + [command], input=stdin, capture_output=True, text=True, timeout=timeout)
        return result.stdout

    def answers(self, server, queries):
        """One answer line per query: name, type, the sorted answer data (empty when none) and the rcode."""
        script = "\n".join(f"{name} {rtype}" for name, rtype in queries)
        output = self.run(f"while read n t; do r=$(dig +norec +time=2 +tries=2 @{shlex.quote(server)} \"$n\" \"$t\" +noall +comments +answer); "
                          "c=$(printf '%s' \"$r\" | sed -n 's/.*status: \\([A-Z]*\\).*/\\1/p'); "
                          "a=$(printf '%s\\n' \"$r\" | awk '!/^;/ && NF>=5 {$1=$2=$3=$4=\"\"; sub(/^ +/,\"\"); print}' | sort | tr '\\n' '|'); "
                          "echo \"$n $t ${c:-TIMEOUT} $a\"; done", stdin=script + "\n")
        found = {}
        for line in output.splitlines():
            parts = line.split(" ", 3)
            if len(parts) >= 3:
                found[(parts[0].rstrip(".").lower(), parts[1])] = (parts[2], parts[3] if len(parts) > 3 else "")
        return found

    def serial(self, server, zone):
        output = self.run(f"dig +norec +time=2 +tries=2 @{shlex.quote(server)} {shlex.quote(zone)} SOA +short")
        fields = output.split()
        return int(fields[2]) if len(fields) >= 3 and fields[2].isdigit() else None


def now():
    return datetime.datetime.now(datetime.UTC)


def converge(vantage, servers, expected, timeout, label, zone, serials):
    """Polls every server until every expected (name, type) has its expected answer; returns seconds per server."""
    started = time.monotonic()
    remaining = {server: dict(expected) for server in servers}
    finished = {}
    rounds = 0
    while remaining and time.monotonic() - started < timeout:
        rounds += 1
        for server in list(remaining):
            serial = vantage.serial(server, zone)
            if serial is not None:
                serials.setdefault(server, []).append(serial)
            seen = vantage.answers(server, list(remaining[server]))
            for key, want in list(remaining[server].items()):
                code, data = seen.get(key, ("MISSING", ""))
                if (want is None and code == "NXDOMAIN") or (want is not None and code == "NOERROR" and want in data):
                    del remaining[server][key]
            if not remaining[server]:
                finished[server] = round(time.monotonic() - started, 1)
                del remaining[server]
        if remaining:
            time.sleep(2)
    print(f"{label}: converged {finished}, still wrong {{{', '.join(f'{s}: {len(r)}' for s, r in remaining.items())}}} after {rounds} rounds", flush=True)
    return {"label": label, "records": len(expected), "seconds_per_server": finished,
            "wrong_per_server": {server: len(rest) for server, rest in remaining.items()},
            "wrong_sample": {server: sorted(f"{n} {t}" for n, t in rest)[:5] for server, rest in remaining.items()}}


def dns_storm(args, api, vantage, report):
    run = now().strftime("%H%M%S")
    zone = args.zone
    domain = f"/domains/{args.domain_id}"
    serials = {}
    created = []
    steps = report.setdefault("steps", [])

    def bulk(actions, label):
        started = time.monotonic()
        result = api.call("POST", f"{domain}/dns/records/bulk", {"actions": actions}, timeout=600)
        seconds = round(time.monotonic() - started, 1)
        print(f"{label}: API answered in {seconds}s", flush=True)
        return result, seconds

    def records():
        rows, cursor = [], None
        while True:
            page = api.call("GET", f"{domain}/dns/records" + (f"?cursor={cursor}" if cursor else ""))
            rows += page["data"]
            cursor = (page.get("meta") or {}).get("next_cursor")
            if not cursor:
                return rows

    try:
        names = [f"qs{run}-{index}" for index in range(args.records)]

        def a_value(index, block):
            return f"{block}.0.{index // 250 % 250}.{index % 250 + 1}"

        actions = []
        expected = {}
        for index, name in enumerate(names):
            if index % 10 == 9:
                actions.append({"action": "create", "record": {"type": "TXT", "name": name, "content": f"storm {run} {index}", "ttl": 60}})
                expected[(f"{name}.{zone}", "TXT")] = f'"storm {run} {index}"'
            else:
                actions.append({"action": "create", "record": {"type": "A", "name": name, "content": a_value(index, "100"), "ttl": 60}})
                expected[(f"{name}.{zone}", "A")] = a_value(index, "100")
        _, seconds = bulk(actions, f"bulk create {len(actions)}")
        rows = [row for row in records() if row["name"].startswith(f"qs{run}-") or row["name"].startswith(f"qs{run}-")]
        created = [row["id"] for row in rows if f"qs{run}-" in row["name"]]
        step = converge(vantage, args.server, expected, args.timeout, f"bulk create {len(actions)}", zone, serials)
        steps.append({**step, "api_seconds": seconds})

        by_name = {row["name"].split(".")[0]: row for row in rows if f"qs{run}-" in row["name"]}
        update = []
        expected = {}
        for index, name in enumerate(names):
            row = by_name.get(name)
            if row is None or row["type"] != "A":
                continue
            update.append({"action": "update", "id": row["id"], "record": {"type": "A", "name": name, "content": a_value(index, "101"), "ttl": 120}})
            expected[(f"{name}.{zone}", "A")] = a_value(index, "101")
        _, seconds = bulk(update, f"bulk update {len(update)}")
        steps.append({**converge(vantage, args.server, expected, args.timeout, f"bulk update {len(update)}", zone, serials), "api_seconds": seconds})

        started = time.monotonic()
        single = []
        expected = {}
        for index in range(args.single_changes):
            name = f"qs{run}-single-{index}"
            row = api.call("POST", f"{domain}/dns/records", {"type": "A", "name": name, "content": f"102.0.{index // 250}.{index % 250 + 1}", "ttl": 60})
            record = row.get("data", row)
            single.append(record["id"])
            expected[(f"{name}.{zone}", "A")] = f"102.0.{index // 250}.{index % 250 + 1}"
        seconds = round(time.monotonic() - started, 1)
        created += single
        print(f"{args.single_changes} single creates in {seconds}s", flush=True)
        steps.append({**converge(vantage, args.server, expected, args.timeout, f"{args.single_changes} single creates", zone, serials), "api_seconds": seconds})

        delete = [{"action": "delete", "id": record_id} for record_id in created]
        _, seconds = bulk(delete, f"bulk delete {len(delete)}")
        gone = {(f"{name}.{zone}", "A"): None for name in names[::max(1, len(names) // 500)]}
        gone.update({(f"qs{run}-single-{index}.{zone}", "A"): None for index in range(0, args.single_changes, 5)})
        steps.append({**converge(vantage, args.server, gone, args.timeout, f"bulk delete {len(delete)} (sampled)", zone, serials), "api_seconds": seconds})
        created = []
    finally:
        if created:
            for start in range(0, len(created), 5000):
                api.call("POST", f"{domain}/dns/records/bulk", {"actions": [{"action": "delete", "id": i} for i in created[start:start + 5000]]}, timeout=600)
            report["cleanup"] = f"deleted {len(created)} leftover records after a failure"
    report["serials"] = {server: {"first": values[0], "last": values[-1], "observations": len(values),
                                  "monotonic": all(b >= a for a, b in zip(values, values[1:]))} for server, values in serials.items() if values}
    report["passed"] = all(not step["wrong_per_server"] for step in steps) and all(s["monotonic"] for s in report["serials"].values())


class Prober(threading.Thread):
    """Requests one path through every edge once a second and counts the answers."""

    def __init__(self, hostname, edges, path):
        super().__init__(daemon=True)
        self.hostname, self.edges, self.path = hostname, edges, path
        self.stop = threading.Event()
        self.counts = {}

    def run(self):
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        while not self.stop.is_set():
            for edge in self.edges:
                try:
                    connection = http.client.HTTPSConnection(self.hostname, timeout=10, context=context)
                    connection.sock = context.wrap_socket(socket.create_connection((edge, 443), timeout=10), server_hostname=self.hostname)
                    connection.request("GET", self.path, headers={"Host": self.hostname, "Accept": "application/json", "User-Agent": "cdnf-storm-probe/1"})
                    status = str(connection.getresponse().status)
                    connection.close()
                except Exception as error:  # noqa: BLE001 - a failed probe is a result
                    status = type(error).__name__
                key = f"edge-{self.edges.index(edge) + 1} {status}"
                self.counts[key] = self.counts.get(key, 0) + 1
            self.stop.wait(1)


def config_storm(args, api, report):
    run = now().strftime("%H%M%S")
    domain = f"/domains/{args.domain_id}"
    steps = report.setdefault("steps", [])
    created = []
    prober = Prober(args.hostname, args.edge, args.probe_path)
    prober.start()

    def deployment():
        return api.call("GET", f"{domain}/deployment")["data"]

    def settle(label, before, started):
        while time.monotonic() - started < args.timeout:
            state = deployment()
            if state["desired_revision"] > before and state["active_revision"] == state["desired_revision"]:
                seconds = round(time.monotonic() - started, 1)
                print(f"{label}: edges active on revision {state['active_revision']} after {seconds}s", flush=True)
                return {"label": label, "seconds": seconds, "revision": state["active_revision"]}
            time.sleep(1)
        return {"label": label, "seconds": None, "state": deployment()}

    def rules():
        rows, cursor = [], None
        while True:
            page = api.call("GET", f"{domain}/security/rules" + (f"?cursor={cursor}" if cursor else ""))["data"]
            rows += page["data"]
            cursor = page.get("next_cursor")
            if not cursor:
                return rows

    try:
        before = deployment()["desired_revision"]
        started = time.monotonic()
        imported = [{"name": f"qs-{run}-import-{index}", "action": "block", "priority": 5000 + index,
                     "conditions": [{"field": "path", "operator": "starts_with", "value": f"/qs/{run}/import/{index}/"}]} for index in range(args.import_rules)]
        api.call("POST", f"{domain}/security/rules/import", {"rules": imported}, timeout=300)
        steps.append({**settle(f"import {args.import_rules} rules", before, started), "api_seconds": round(time.monotonic() - started, 1)})
        created = [row["id"] for row in rules() if (row.get("name") or "").startswith(f"qs-{run}-")]

        before = deployment()["desired_revision"]
        started = time.monotonic()
        for index in range(args.single_changes):
            row = api.call("POST", f"{domain}/security/rules", {"name": f"qs-{run}-single-{index}", "action": "log", "priority": 9000 + index,
                                                               "conditions": [{"field": "path", "operator": "starts_with", "value": f"/qs/{run}/single/{index}/"}]})
            created.append(row["data"]["id"])
        api_seconds = round(time.monotonic() - started, 1)
        steps.append({**settle(f"{args.single_changes} single creates", before, started), "api_seconds": api_seconds})

        before = deployment()["desired_revision"]
        started = time.monotonic()
        toggled = created[-1]
        # An update replaces the whole rule, so every toggle sends the rule as it was created.
        body = {"name": f"qs-{run}-single-{args.single_changes - 1}", "action": "log", "priority": 9000 + args.single_changes - 1,
                "conditions": [{"field": "path", "operator": "starts_with", "value": f"/qs/{run}/single/{args.single_changes - 1}/"}]}
        for index in range(args.single_changes):
            api.call("PATCH", f"{domain}/security/rules/{toggled}", {**body, "enabled": index % 2 == 1})
        steps.append({**settle(f"{args.single_changes} toggles of one rule", before, started), "api_seconds": round(time.monotonic() - started, 1)})

        # One imported rule must block on every edge, and its neighbour path must pass.
        sample = args.import_rules // 2
        for index, edge in enumerate(args.edge):
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            for path, want in ((f"/qs/{run}/import/{sample}/x", 403), (f"/qs/{run}/import-none/x", 200)):
                connection = http.client.HTTPSConnection(args.hostname, timeout=10, context=context)
                connection.sock = context.wrap_socket(socket.create_connection((edge, 443), timeout=10), server_hostname=args.hostname)
                connection.request("GET", path, headers={"Host": args.hostname, "Accept": "application/json"})
                status = connection.getresponse().status
                steps.append({"label": f"edge-{index + 1} {path.split('/')[-2]}", "expected": want, "observed": status, "passed": status == want})
    finally:
        before = deployment()["desired_revision"]
        started = time.monotonic()
        for rule_id in created:
            api.call("DELETE", f"{domain}/security/rules/{rule_id}", allow=(200, 202, 204, 404))
        api_seconds = round(time.monotonic() - started, 1)
        steps.append({**settle(f"delete {len(created)} rules", before, time.monotonic()), "api_seconds": api_seconds})
        prober.stop.set()
        prober.join(15)
    report["probe"] = prober.counts
    report["passed"] = all(step.get("passed", step.get("seconds") is not None) for step in steps) and \
        all(key.endswith(" 200") for key in prober.counts)


def dns_load(args, vantage, report):
    names = [f"{args.zone} SOA", f"{args.zone} NS", f"{args.zone} A", f"missing-{uuid.uuid4().hex[:6]}.{args.zone} A"]
    vantage.run("cat > /tmp/cdnf-dnsload.txt", stdin="\n".join(names * 50) + "\n")
    results = []
    for server in args.server:
        for rate in args.rates:
            output = vantage.run(f"dnsperf -s {shlex.quote(server)} -d /tmp/cdnf-dnsload.txt -l {args.duration} -Q {rate} -c 8 -t 2 2>&1", timeout=args.duration + 120)
            value = lambda pattern: float(m.group(1)) if (m := re.search(pattern, output)) else 0.0  # noqa: E731
            row = {"server": f"server-{args.server.index(server) + 1}", "offered_qps": rate, "answered_qps": round(value(r"Queries per second:\s+([0-9.]+)")),
                   "sent": int(value(r"Queries sent:\s+(\d+)")), "lost": int(value(r"Queries lost:\s+(\d+)")),
                   "avg_ms": round(value(r"Average Latency \(s\):\s+([0-9.]+)") * 1000, 2)}
            row["loss_percent"] = round(100 * row["lost"] / row["sent"], 2) if row["sent"] else None
            print(row, flush=True)
            results.append(row)
    report["load"] = results
    report["passed"] = True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["dns", "config", "dnsload"])
    parser.add_argument("--control", help="https URL of the control plane")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--domain-id", type=int)
    parser.add_argument("--zone", help="DNS-only zone the dns storm may fill")
    parser.add_argument("--hostname", help="proxied hostname for the config storm")
    parser.add_argument("--edge", action="append", default=[], help="edge address for HTTP probes")
    parser.add_argument("--server", action="append", default=[], help="authoritative DNS address of a PoP")
    parser.add_argument("--via", help="user@host that runs dig and dnsperf")
    parser.add_argument("--known-hosts", default="~/.ssh/known_hosts")
    parser.add_argument("--records", type=int, default=4000)
    parser.add_argument("--single-changes", type=int, default=200)
    parser.add_argument("--import-rules", type=int, default=500)
    parser.add_argument("--probe-path", default="/")
    parser.add_argument("--rates", type=int, nargs="+", default=[1000, 5000, 20000, 50000])
    parser.add_argument("--duration", type=int, default=30)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()

    report = {"mode": args.mode, "started_at": now().isoformat()}
    api = Api(args.control, args.token_file.read_text().strip()) if args.mode != "dnsload" else None
    vantage = Vantage(args.via, args.known_hosts) if args.via else None
    try:
        if args.mode == "dns":
            dns_storm(args, api, vantage, report)
        elif args.mode == "config":
            config_storm(args, api, report)
        else:
            dns_load(args, vantage, report)
    finally:
        report["finished_at"] = now().isoformat()
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    print("passed" if report.get("passed") else "FAILED", flush=True)
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
