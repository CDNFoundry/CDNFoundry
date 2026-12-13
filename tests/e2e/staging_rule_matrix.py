#!/usr/bin/env python3
"""Exercise every firewall rule field, operator family, action, rate-limit key and request-rule type on one live staging
domain through every given edge, then remove what it created.

Each case is scoped to its own path (/qm/<run>/<case>/), so the domain's other traffic never matches a test rule. The
domain's origin must answer JSON naming the path it received, and echo the whole request (headers too) at /echo, as the
staging echo origin does.
The report records every probe; it names the client address only as a mask.
"""

import argparse
import datetime
import http.client
import json
from pathlib import Path
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

SQLI = "/?id=1%27%20UNION%20SELECT%20password%20FROM%20users--%20"


class EdgeHTTPS(http.client.HTTPSConnection):
    def __init__(self, hostname, address, context):
        super().__init__(hostname, timeout=20, context=context)
        self.address = address

    def connect(self):
        connection = socket.create_connection((self.address, self.port), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(connection, server_hostname=self.host)
        except Exception:
            connection.close()
            raise


class EdgeHTTP(http.client.HTTPConnection):
    def __init__(self, address):
        super().__init__(address, timeout=20)


class Matrix:
    def __init__(self, args):
        self.args = args
        self.token = args.token_file.read_text().strip()
        self.run = datetime.datetime.now(datetime.UTC).strftime("%H%M%S")
        self.created_rules = []
        self.created_request_rules = []
        self.created_lists = []
        self.results = []
        self.client_ip = None

    # Control API -----------------------------------------------------------------------------------------------------
    def api(self, method, path, payload=None, allow=(200, 201, 202, 204)):
        headers = {"Accept": "application/json", "Authorization": "Bearer " + self.token}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            headers["Idempotency-Key"] = str(uuid.uuid4())
        request = urllib.request.Request(self.args.control.rstrip("/") + "/api" + path, headers=headers, method=method,
                                         data=json.dumps(payload).encode() if payload is not None else None)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            body = error.read()
            status = error.code
        data = json.loads(body) if body else None
        if status not in allow:
            raise RuntimeError(f"{method} {path} answered {status}: {str(data)[:400]}")
        return status, data

    def domain_path(self, suffix=""):
        return f"/domains/{self.args.domain_id}{suffix}"

    def deployment(self):
        return self.api("GET", self.domain_path("/deployment"))[1]["data"]

    def await_deployed(self, after_revision, label):
        started = time.monotonic()
        deadline = started + self.args.deploy_timeout
        while time.monotonic() < deadline:
            state = self.deployment()
            if state["desired_revision"] > after_revision and state["active_revision"] == state["desired_revision"]:
                return {"label": label, "revision": state["active_revision"], "seconds": round(time.monotonic() - started, 1)}
            time.sleep(2)
        raise TimeoutError(f"{label}: deployment did not converge in {self.args.deploy_timeout}s: {self.deployment()}")

    # Edge probes -----------------------------------------------------------------------------------------------------
    def probe(self, edge, path, method="GET", headers=None, body=None, scheme="https", tls_max=None, connection=None):
        context = ssl.create_default_context()
        if tls_max is not None:
            context.maximum_version = tls_max
        own = connection is None
        if own:
            connection = EdgeHTTPS(self.args.hostname, edge, context) if scheme == "https" else EdgeHTTP(edge)
        sent = {"Host": self.args.hostname, "Accept": "application/json", "Accept-Encoding": "identity",
                "User-Agent": "cdnf-rule-matrix/1"}
        sent.update(headers or {})
        try:
            try:
                connection.request(method, path, body=body, headers=sent)
                response = connection.getresponse()
            except (OSError, http.client.HTTPException) as error:
                return {"status": 0, "headers": {}, "body": str(error).encode(), "json": None, "error": type(error).__name__}
            raw = response.read(256 * 1024)
            result = {"status": response.status, "headers": {k.lower(): v for k, v in response.getheaders()}, "body": raw}
            try:
                result["json"] = json.loads(raw)
            except ValueError:
                result["json"] = None
            return result
        finally:
            if own:
                connection.close()

    # Lifecycle -------------------------------------------------------------------------------------------------------
    def discover_client(self):
        echo = self.probe(self.args.edge[0], "/echo")
        forwarded = (echo["json"] or {}).get("headers", {}).get("x-forwarded-for", "")
        self.client_ip = forwarded.split(",")[0].strip()
        if not self.client_ip:
            raise RuntimeError("The origin did not echo X-Forwarded-For; this harness needs the staging echo origin")

    def scope(self, case):
        return f"/qm/{self.run}/{case}/"

    def add_rule(self, case, conditions, action, priority, **extra):
        payload = {"name": f"qm-{self.run}-{case}", "conditions": [{"field": "path", "operator": "starts_with", "value": self.scope(case)}, *conditions],
                   "action": action, "priority": priority, **extra}
        status, data = self.api("POST", self.domain_path("/security/rules"), payload)
        self.created_rules.append(data["data"]["id"])

    def add_request_rule(self, case, rule_type, action, priority, conditions=None, scoped=True):
        base = [{"field": "path", "operator": "starts_with", "value": self.scope(case)}] if scoped else []
        payload = {"type": rule_type, "name": f"qm-{self.run}-{case}", "conditions": base + (conditions or []), "action": action, "priority": priority}
        status, data = self.api("POST", self.domain_path("/request-rules"), payload)
        self.created_request_rules.append(data["data"]["id"])

    def record(self, group, case, edge_index, expectation, outcome, passed, detail=""):
        self.results.append({"group": group, "case": case, "edge": f"edge-{edge_index + 1}", "expected": expectation,
                             "observed": outcome, "passed": bool(passed), "detail": detail})
        mark = "PASS" if passed else "FAIL"
        print(f"{mark} {group:<14} {case:<34} edge-{edge_index + 1} expected {expectation:<28} observed {outcome} {detail}", flush=True)

    def cleanup(self):
        failures = []
        for rule_id in reversed(self.created_rules):
            try:
                self.api("DELETE", self.domain_path(f"/security/rules/{rule_id}"), allow=(200, 202, 204, 404))
            except Exception as error:  # noqa: BLE001 - cleanup reports every failure and goes on
                failures.append(f"security rule {rule_id}: {error}")
        for rule_id in reversed(self.created_request_rules):
            try:
                self.api("DELETE", self.domain_path(f"/request-rules/{rule_id}"), allow=(200, 202, 204, 404))
            except Exception as error:  # noqa: BLE001
                failures.append(f"request rule {rule_id}: {error}")
        for name in self.created_lists:
            try:
                self.api("DELETE", self.domain_path(f"/security/ip-lists/{name}"), allow=(200, 202, 204, 404))
            except Exception as error:  # noqa: BLE001
                failures.append(f"IP list {name}: {error}")
        return failures

    def event_counts(self, since):
        """Security event counts by reason for this domain since a moment, from the per-minute buckets."""
        rows = self.api("GET", self.domain_path("/security/events?range=1h"))[1]["data"]
        rows = rows["data"] if isinstance(rows, dict) else rows
        threshold = int(since.timestamp() // 60)
        counts = {}
        for row in rows:
            minutes = (row.get("details") or {}).get("minutes") or {}
            counts[row["reason_code"]] = counts.get(row["reason_code"], 0) + sum(v for k, v in minutes.items() if int(k) >= threshold)
        return counts

    def security_log(self, case, stream="requests"):
        query = urllib.parse.urlencode({"range": "1h", "filters[0][field]": "path", "filters[0][operator]": "starts_with",
                                        "filters[0][value]": self.scope(case)})
        try:
            return self.api("GET", self.domain_path(f"/logs/{stream}?{query}"))[1].get("data", [])
        except RuntimeError:
            return []


def status_case(matrix, group, case, edge_index, edge, expected, **probe):
    response = matrix.probe(edge, **probe)
    matrix.record(group, case, edge_index, f"status {expected}", f"status {response['status']}", response["status"] == expected)
    return response


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control", required=True, help="https URL of the control plane")
    parser.add_argument("--token-file", type=Path, required=True, help="file holding an administrator API token")
    parser.add_argument("--domain-id", type=int, required=True)
    parser.add_argument("--hostname", required=True, help="proxied hostname of that domain with the echo origin")
    parser.add_argument("--edge", action="append", required=True, help="edge address; give each PoP once")
    parser.add_argument("--client-country", required=True, help="country the edges see for this client, such as DE")
    parser.add_argument("--client-continent", required=True, help="continent the edges see for this client, such as EU")
    parser.add_argument("--deploy-timeout", type=int, default=240)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if not args.control.startswith("https://"):
        parser.error("Use an HTTPS control endpoint")

    m = Matrix(args)
    m.discover_client()
    country, continent = args.client_country.upper(), args.client_continent.upper()
    other_country = "US" if country != "US" else "DE"
    other_continent = "EU" if continent != "EU" else "NA"
    deployments = []
    cleanup_failures = []
    s = m.scope
    started = datetime.datetime.now(datetime.UTC)
    try:
        baseline = m.deployment()["desired_revision"]
        m.api("PUT", m.domain_path(f"/security/ip-lists/qm-{m.run}"), {"description": "rule matrix", "entries": [m.client_ip + "/32"]})
        m.created_lists.append(f"qm-{m.run}")

        # Firewall rules: one positive and one negative probe per case. ------------------------------------------------
        field_cases = [
            # case, conditions, positive probe, negative probe
            ("host-equals", [{"field": "hostname", "operator": "equals", "value": args.hostname}], {}, None),
            ("host-not-in-list", [{"field": "hostname", "operator": "in_list", "value": ["other.example.com"]}], None, {}),
            ("path-equals", [{"field": "path", "operator": "equals", "value": s("path-equals") + "exact"}], {"path_tail": "exact"}, {"path_tail": "exact2"}),
            ("path-not-equals", [{"field": "path", "operator": "not_equals", "value": s("path-not-equals") + "keep"}], {"path_tail": "other"}, {"path_tail": "keep"}),
            ("path-contains", [{"field": "path", "operator": "contains", "value": "needle"}], {"path_tail": "a-needle-b"}, {"path_tail": "hay"}),
            ("path-ends-with", [{"field": "path", "operator": "ends_with", "value": ".qme"}], {"path_tail": "x.qme"}, {"path_tail": "x.qmf"}),
            ("path-in-list", [{"field": "path", "operator": "in_list", "value": [s("path-in-list") + "a", s("path-in-list") + "b"]}], {"path_tail": "b"}, {"path_tail": "c"}),
            ("path-not-in-list", [{"field": "path", "operator": "not_in_list", "value": [s("path-not-in-list") + "ok"]}], {"path_tail": "bad"}, {"path_tail": "ok"}),
            ("query-present", [{"field": "query_present", "operator": "equals", "value": True}], {"query": "a=1"}, {}),
            ("method-equals", [{"field": "method", "operator": "equals", "value": "POST"}], {"method": "POST", "body": b"{}", "headers": {"Content-Type": "application/json"}}, {}),
            ("method-in-list", [{"field": "method", "operator": "in_list", "value": ["PUT", "DELETE"]}], {"method": "DELETE"}, {"method": "GET"}),
            ("method-not-equals", [{"field": "method", "operator": "not_equals", "value": "GET"}], {"method": "HEAD"}, {}),
            ("country-equals", [{"field": "country", "operator": "equals", "value": country}], {}, None),
            ("country-other", [{"field": "country", "operator": "equals", "value": other_country}], None, {}),
            ("country-not-in-list", [{"field": "country", "operator": "not_in_list", "value": [country]}], None, {}),
            ("continent-equals", [{"field": "continent", "operator": "equals", "value": continent}], {}, None),
            ("continent-other", [{"field": "continent", "operator": "equals", "value": other_continent}], None, {}),
            ("asn-known", [{"field": "asn", "operator": "greater_than", "value": 0}], {}, None),
            ("asn-other", [{"field": "asn", "operator": "equals", "value": 64496}], None, {}),
            ("client-ip-equals", [{"field": "client_ip", "operator": "equals", "value": m.client_ip}], {}, None),
            ("client-ip-other", [{"field": "client_ip", "operator": "equals", "value": "192.0.2.10"}], None, {}),
            ("client-ip-list", [{"field": "client_ip_list", "operator": "equals", "value": f"qm-{m.run}"}], {}, None),
            ("client-ip-list-not", [{"field": "client_ip_list", "operator": "not_equals", "value": f"qm-{m.run}"}], None, {}),
            ("user-agent-contains", [{"field": "user_agent", "operator": "contains", "value": "QmAgent"}], {"headers": {"User-Agent": "x QmAgent/2"}}, {}),
            ("user-agent-starts", [{"field": "user_agent", "operator": "starts_with", "value": "QmStart"}], {"headers": {"User-Agent": "QmStart/1"}}, {}),
            ("referer-contains", [{"field": "referer", "operator": "contains", "value": "qmref"}], {"headers": {"Referer": "https://a.example/qmref"}}, {"headers": {"Referer": "https://a.example/x"}}),
            ("referer-host", [{"field": "referer_host", "operator": "equals", "value": "ref.example.com"}], {"headers": {"Referer": "https://ref.example.com/p"}}, {"headers": {"Referer": "https://other.example.com/p"}}),
            ("referer-present", [{"field": "referer_present", "operator": "equals", "value": True}], {"headers": {"Referer": "https://a.example/"}}, {}),
            ("referer-absent", [{"field": "referer_present", "operator": "equals", "value": False}], {}, {"headers": {"Referer": "https://a.example/"}}),
            ("file-extension", [{"field": "file_extension", "operator": "equals", "value": "bin"}], {"path_tail": "f.bin"}, {"path_tail": "f.txt"}),
            ("file-extension-list", [{"field": "file_extension", "operator": "in_list", "value": ["exe", "dll"]}], {"path_tail": "f.dll"}, {"path_tail": "f.png"}),
            ("header-equals", [{"field": "header", "name": "X-Qm", "operator": "equals", "value": "yes"}], {"headers": {"X-Qm": "yes"}}, {"headers": {"X-Qm": "no"}}),
            ("header-ends-with", [{"field": "header", "name": "X-Qm-Tail", "operator": "ends_with", "value": "-z"}], {"headers": {"X-Qm-Tail": "a-z"}}, {}),
            ("cookie-present", [{"field": "cookie_present", "name": "qmc", "operator": "equals", "value": True}], {"headers": {"Cookie": "a=1; qmc=2"}}, {"headers": {"Cookie": "a=1"}}),
            ("content-type", [{"field": "content_type", "operator": "contains", "value": "xml"}], {"method": "POST", "body": b"<a/>", "headers": {"Content-Type": "application/xml"}}, {"method": "POST", "body": b"{}", "headers": {"Content-Type": "application/json"}}),
            ("body-size-greater", [{"field": "body_size", "operator": "greater_than", "value": 1000}], {"method": "POST", "body": b'{"a":"' + b"a" * 2000 + b'"}', "headers": {"Content-Type": "application/json"}}, {"method": "POST", "body": b'{"a":1}', "headers": {"Content-Type": "application/json"}}),
            ("body-size-less", [{"field": "body_size", "operator": "less_than", "value": 5}, {"field": "method", "operator": "equals", "value": "POST"}], {"method": "POST", "body": b"{}", "headers": {"Content-Type": "application/json"}}, {"method": "POST", "body": b'{"a":"' + b"a" * 50 + b'"}', "headers": {"Content-Type": "application/json"}}),
            ("tls-version", [{"field": "tls_version", "operator": "equals", "value": "TLSv1.3"}], {}, {"tls_max": ssl.TLSVersion.TLSv1_2}),
            ("tls-none", [{"field": "tls_version", "operator": "equals", "value": "none"}], {"scheme": "http"}, {}),
            ("attack-score", [{"field": "attack_score", "operator": "less_than", "value": 50}], {"path_tail": "", "query": SQLI.split("?", 1)[1]}, {}),
            ("attack-score-sqli", [{"field": "attack_score_sqli", "operator": "less_than", "value": 50}], {"path_tail": "", "query": SQLI.split("?", 1)[1]}, {}),
            ("attack-score-xss", [{"field": "attack_score_xss", "operator": "less_than", "value": 50}], {"query": "q=%3Cscript%3Ealert(1)%3C%2Fscript%3E"}, {}),
            ("two-conditions-and", [{"field": "method", "operator": "equals", "value": "POST"}, {"field": "header", "name": "X-Qm-And", "operator": "equals", "value": "1"}],
             {"method": "POST", "body": b"{}", "headers": {"X-Qm-And": "1", "Content-Type": "application/json"}}, {"method": "POST", "body": b"{}", "headers": {"Content-Type": "application/json"}}),
        ]
        priority = 1000
        for case, conditions, _, _ in field_cases:
            priority += 1
            m.add_rule(case, conditions, "block", priority)

        # Actions. allow placed before a block on the same scope; skip_managed lets a WAF-blocked payload through.
        m.add_rule("action-allow", [], "allow", 1)
        m.add_rule("action-allow", [], "block", 2)
        m.add_rule("action-skip-managed", [], "skip_managed", 3)
        m.add_rule("action-log", [], "log", 4)
        m.add_rule("action-challenge", [], "challenge", 5)
        m.add_rule("action-shadow", [], "block", 6, mode="shadow")
        m.add_rule("action-disabled", [], "block", 7, enabled=False)
        expires = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=150)).strftime("%Y-%m-%dT%H:%M:%SZ")
        m.add_rule("action-expires", [], "block", 8, expires_at=expires)
        m.add_rule("waf-control", [], "log", 9)

        # Rate limits: thresholds are small; every case has its own scope.
        def rate(case, action, threshold=3, **limit):
            m.add_rule(case, [], action, 2000 + len(m.created_rules),
                       rate_limit={"threshold": threshold, "period_seconds": 60, "duration_seconds": 60, **limit})
        rate("rl-client-ip", "block", key="client_ip")
        rate("rl-client-ip-path", "block", key="client_ip_path")
        rate("rl-header", "block", key="header", key_name="X-Qm-Key")
        rate("rl-cookie", "block", key="cookie", key_name="qmk")
        rate("rl-query-arg", "block", key="query_arg", key_name="k")
        rate("rl-country", "block", key="country")
        rate("rl-asn", "block", key="asn")
        rate("rl-second-key", "block", key="client_ip", second_key="header", second_name="X-Qm-Key")
        rate("rl-shared", "block", key="client_ip", scope="shared")
        rate("rl-sliding", "block", key="client_ip", window="sliding")
        rate("rl-log", "log", key="client_ip")
        rate("rl-challenge", "challenge", key="client_ip")

        # Request rules.
        m.add_request_rule("rr-redirect-url", "redirect", {"target": "url", "status_code": 301, "preserve_query": False, "url": f"https://{args.hostname}/qm-landed"}, 10)
        m.add_request_rule("rr-redirect-host", "redirect", {"target": "host", "status_code": 302, "preserve_query": True, "host": "www.example.com", "scheme": "https"}, 11)
        m.add_request_rule("rr-redirect-prefix", "redirect", {"target": "prefix", "status_code": 308, "preserve_query": True,
                                                              "from_prefix": s("rr-redirect-prefix") + "old/", "to_prefix": s("rr-redirect-prefix") + "new/"}, 12, scoped=False)
        m.add_request_rule("rr-redirect-https", "redirect", {"target": "https", "status_code": 307, "preserve_query": True}, 13,
                           conditions=[{"field": "tls_version", "operator": "equals", "value": "none"}])
        m.add_request_rule("rr-rewrite-set", "rewrite", {"path": "set", "path_value": "/echo", "query": "keep"}, 20)
        m.add_request_rule("rr-rewrite-prefix", "rewrite", {"path": "prefix", "from_prefix": s("rr-rewrite-prefix") + "from/", "to_prefix": "/qm-to/", "query": "drop"}, 21, scoped=False)
        # The header rule's scope is rewritten to /echo, so the origin shows the headers it received.
        m.add_request_rule("rr-header", "rewrite", {"path": "set", "path_value": "/echo", "query": "keep"}, 23)
        m.add_request_rule("rr-rewrite-query", "rewrite", {"path": "keep", "query": "set", "query_value": "fixed=1"}, 22)
        m.add_request_rule("rr-header", "header", {"request": [{"op": "set", "name": "X-Qm-Added", "value": "added"}, {"op": "remove", "name": "X-Qm-Drop"}],
                                                   "response": [{"op": "set", "name": "X-Qm-Resp", "value": "resp"}]}, 30)
        m.add_request_rule("rr-cache-bypass", "cache", {"mode": "bypass"}, 40)
        m.add_request_rule("rr-cache-override", "cache", {"mode": "override", "edge_ttl_seconds": 120, "respect_origin": False}, 41)

        deployments.append(m.await_deployed(baseline, f"{len(m.created_rules)} firewall rules, {len(m.created_request_rules)} request rules, 1 IP list"))
        print("deployed", deployments[-1], flush=True)

        for index, edge in enumerate(args.edge):
            def go(case, spec):
                spec = dict(spec)
                tail = spec.pop("path_tail", "p")
                query = spec.pop("query", None)
                path = s(case) + tail + (("?" + query) if query else "")
                return m.probe(edge, path=path, **spec)

            for case, _, positive, negative in field_cases:
                if positive is not None:
                    r = go(case, positive)
                    m.record("field", case, index, "status 403 (rule)", f"status {r['status']}", r["status"] == 403)
                if negative is not None:
                    r = go(case, negative)
                    m.record("field", case + " (no match)", index, "status 200", f"status {r['status']}", r["status"] == 200)

            r = go("action-allow", {})
            m.record("action", "allow before block", index, "status 200", f"status {r['status']}", r["status"] == 200)
            r = go("waf-control", {"path_tail": "", "query": SQLI.split("?", 1)[1]})
            m.record("action", "WAF blocks without skip", index, "status 403", f"status {r['status']}", r["status"] == 403)
            r = go("action-skip-managed", {"path_tail": "", "query": SQLI.split("?", 1)[1]})
            m.record("action", "skip_managed passes WAF", index, "status 200", f"status {r['status']}", r["status"] == 200)
            r = go("action-log", {})
            m.record("action", "log", index, "status 200", f"status {r['status']}", r["status"] == 200)
            r = go("action-challenge", {"headers": {"Accept": "text/html"}})
            page = r["body"].decode(errors="replace")
            m.record("action", "challenge (browser)", index, "403 challenge page", f"status {r['status']} {r['headers'].get('content-type', '')}",
                     r["status"] == 403 and "text/html" in r["headers"].get("content-type", "") and "script" in page)
            r = go("action-challenge", {})
            m.record("action", "challenge (API client)", index, "status 403", f"status {r['status']}", r["status"] == 403)
            r = go("action-shadow", {})
            m.record("action", "shadow block", index, "status 200", f"status {r['status']}", r["status"] == 200)
            r = go("action-disabled", {})
            m.record("action", "disabled rule", index, "status 200", f"status {r['status']}", r["status"] == 200)
            r = go("action-expires", {})
            m.record("action", "expiring rule before expiry", index, "status 403", f"status {r['status']}", r["status"] == 403)

            # Rate limits: threshold 3 in 60 s, so requests 1-3 pass and the 4th is limited. Each edge counts on its own
            # unless the scope is shared, and an edge's cells may count apart; one kept-alive connection stays on one cell.
            def burst(case, count, extra=None, query=None):
                context = ssl.create_default_context()
                connection = EdgeHTTPS(args.hostname, edge, context)
                statuses = []
                try:
                    for _ in range(count):
                        path = s(case) + "p" + (("?" + query) if query else "")
                        statuses.append(m.probe(edge, path=path, connection=connection, **(extra or {}))["status"])
                finally:
                    connection.close()
                return statuses

            for case, extra, query in [("rl-client-ip", None, None), ("rl-client-ip-path", None, None),
                                       ("rl-header", {"headers": {"X-Qm-Key": f"a{index}"}}, None),
                                       ("rl-cookie", {"headers": {"Cookie": f"qmk=a{index}"}}, None),
                                       ("rl-query-arg", None, f"k=a{index}"), ("rl-country", None, None), ("rl-asn", None, None),
                                       ("rl-second-key", {"headers": {"X-Qm-Key": f"a{index}"}}, None), ("rl-sliding", None, None)]:
                statuses = burst(case, 5, extra, query)
                m.record("rate-limit", case, index, "3 pass, then 429", ",".join(map(str, statuses)), statuses[:3] == [200] * 3 and statuses[3:] == [429, 429])
            shared = [m.probe(edge, path=s("rl-shared") + "p")["status"] for _ in range(5)]
            passes = shared.index(429) if 429 in shared else len(shared)
            # In shared scope each cell holds ceil(threshold / cells serving the domain), so 1 to 3 requests pass.
            m.record("rate-limit", "rl-shared (new connection each)", index, "1-3 pass, then 429", ",".join(map(str, shared)),
                     1 <= passes <= 3 and shared[passes:] == [429] * (len(shared) - passes))
            other = burst("rl-header", 1, {"headers": {"X-Qm-Key": f"other{index}"}})
            m.record("rate-limit", "rl-header other key", index, "status 200", ",".join(map(str, other)), other == [200])
            other = burst("rl-query-arg", 1, None, f"k=other{index}")
            m.record("rate-limit", "rl-query-arg other key", index, "status 200", ",".join(map(str, other)), other == [200])
            statuses = burst("rl-log", 5)
            m.record("rate-limit", "rl-log", index, "all 200", ",".join(map(str, statuses)), statuses == [200] * 5)
            statuses = burst("rl-challenge", 5, {"headers": {"Accept": "text/html"}})
            m.record("rate-limit", "rl-challenge", index, "3 pass, then 403", ",".join(map(str, statuses)), statuses[:3] == [200] * 3 and set(statuses[3:]) == {403})

            # Request rules.
            r = go("rr-redirect-url", {"query": "x=1"})
            m.record("request-rule", "redirect url 301", index, f"301 to /qm-landed", f"{r['status']} {r['headers'].get('location')}",
                     r["status"] == 301 and r["headers"].get("location") == f"https://{args.hostname}/qm-landed")
            r = go("rr-redirect-host", {"query": "x=1"})
            m.record("request-rule", "redirect host 302", index, "302 to www.example.com same path+query", f"{r['status']} {r['headers'].get('location')}",
                     r["status"] == 302 and r["headers"].get("location") == f"https://www.example.com{s('rr-redirect-host')}p?x=1")
            r = go("rr-redirect-prefix", {"path_tail": "old/page", "query": "y=2"})
            m.record("request-rule", "redirect prefix 308", index, "308 to new/page?y=2", f"{r['status']} {r['headers'].get('location')}",
                     r["status"] == 308 and (r["headers"].get("location") or "").endswith(f"{s('rr-redirect-prefix')}new/page?y=2"))
            r = go("rr-redirect-https", {"scheme": "http", "query": "z=3"})
            m.record("request-rule", "redirect to https 307", index, "307 https", f"{r['status']} {r['headers'].get('location')}",
                     r["status"] == 307 and r["headers"].get("location") == f"https://{args.hostname}{s('rr-redirect-https')}p?z=3")
            r = go("rr-rewrite-set", {"query": "keep=1"})
            echoed = (r["json"] or {}).get("path")
            m.record("request-rule", "rewrite path set", index, "origin sees /echo?keep=1", f"{r['status']} {echoed}", r["status"] == 200 and echoed == "/echo?keep=1")
            r = go("rr-rewrite-prefix", {"path_tail": "from/a/b", "query": "drop=1"})
            echoed = (r["json"] or {}).get("path")
            m.record("request-rule", "rewrite prefix, drop query", index, "origin sees /qm-to/a/b", f"{r['status']} {echoed}", r["status"] == 200 and echoed == "/qm-to/a/b")
            r = go("rr-rewrite-query", {"query": "orig=1"})
            echoed = (r["json"] or {}).get("path")
            m.record("request-rule", "rewrite query set", index, "origin sees ?fixed=1", f"{r['status']} {echoed}", r["status"] == 200 and echoed == s("rr-rewrite-query") + "p?fixed=1")
            r = go("rr-header", {"headers": {"X-Qm-Drop": "gone"}})
            seen = (r["json"] or {}).get("headers", {})
            ok = r["status"] == 200 and seen.get("x-qm-added") == "added" and "x-qm-drop" not in seen and r["headers"].get("x-qm-resp") == "resp"
            m.record("request-rule", "headers set/remove/response", index, "added, dropped, response set",
                     f"{r['status']} added={seen.get('x-qm-added')} dropped={'x-qm-drop' not in seen} resp={r['headers'].get('x-qm-resp')}", ok)
            first, second = go("rr-cache-bypass", {}), go("rr-cache-bypass", {})
            m.record("request-rule", "cache bypass", index, "BYPASS twice",
                     f"{first['headers'].get('cdnf-cache-status')},{second['headers'].get('cdnf-cache-status')}",
                     first["headers"].get("cdnf-cache-status") == second["headers"].get("cdnf-cache-status") == "BYPASS")
            tail = f"edge{index}-{uuid.uuid4().hex[:6]}"
            # The domain admits an object to the cache on its second request (admission_requests 2), so the third is a hit.
            statuses = [go("rr-cache-override", {"path_tail": tail})["headers"].get("cdnf-cache-status") for _ in range(3)]
            m.record("request-rule", "cache override edge TTL", index, "HIT on the third request", ",".join(map(str, statuses)), statuses[2] == "HIT")

        # The expiring rule lapses on the edge without a new deployment.
        remaining = (datetime.datetime.strptime(expires, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC) - datetime.datetime.now(datetime.UTC)).total_seconds()
        if remaining > 0:
            time.sleep(remaining + 5)
        for index, edge in enumerate(args.edge):
            r = m.probe(edge, path=s("action-expires") + "p")
            m.record("action", "expiring rule after expiry", index, "status 200", f"status {r['status']}", r["status"] == 200)

        # Blocks and challenges reach the security log with the reason each action names; a rule that only logs, and a
        # rate limit that only logs, are counted in the domain's security events.
        time.sleep(20)
        expectations = {"host-equals": "custom_rule_block", "action-challenge": "challenge_required", "rl-client-ip": "custom_rule_rate_limited",
                        "waf-control": "waf_block", "attack-score-sqli": "custom_rule_block", "client-ip-list": "custom_rule_block"}
        for case, reason in expectations.items():
            rows = m.security_log(case, "security")
            reasons = sorted({row.get("security_reason") or "" for row in rows})
            m.record("telemetry", f"security log {case}", 0, reason, ",".join(reasons) or "no rows", reason in reasons, f"rows={len(rows)}")
        rows = m.security_log("action-skip-managed")
        m.record("telemetry", "request log skip_managed", 0, "no security reason", ",".join(sorted({r.get("security_reason") or "-" for r in rows})) or "no rows",
                 rows != [] and all((r.get("security_reason") or "") == "" for r in rows), f"rows={len(rows)}")
        counted = m.event_counts(started)
        for reason, minimum in (("custom_rule_log", 2), ("custom_rule_rate_limited", 4)):
            m.record("telemetry", f"security events {reason}", 0, f"at least {minimum}", str(counted.get(reason, 0)), counted.get(reason, 0) >= minimum)
        shadow_rows = m.security_log("action-shadow")
        m.record("telemetry", "shadow match in request log", 0, "rows with status 200", f"rows={len(shadow_rows)} statuses={sorted({r.get('status') for r in shadow_rows})}",
                 shadow_rows != [] and all(r.get("status") == 200 for r in shadow_rows))
    finally:
        before = m.deployment()["desired_revision"]
        cleanup_failures = m.cleanup()
        try:
            deployments.append(m.await_deployed(before, "cleanup"))
        except Exception as error:  # noqa: BLE001
            cleanup_failures.append(f"cleanup deployment: {error}")
        for index, edge in enumerate(args.edge):
            r = m.probe(edge, path=s("host-equals") + "p")
            m.record("cleanup", "rule gone after cleanup", index, "status 200", f"status {r['status']}", r["status"] == 200)

    passed = sum(1 for result in m.results if result["passed"])
    report = {"run": m.run, "generated_at": datetime.datetime.now(datetime.UTC).isoformat(), "domain_id": args.domain_id,
              "edges": len(args.edge), "client": "masked", "deployments": deployments, "cleanup_failures": cleanup_failures,
              "passed": passed, "failed": len(m.results) - passed, "results": m.results}
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    print(f"{passed}/{len(m.results)} checks passed; cleanup failures: {len(cleanup_failures)}")
    return 0 if passed == len(m.results) and not cleanup_failures else 1


if __name__ == "__main__":
    sys.exit(main())
