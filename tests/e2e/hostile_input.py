#!/usr/bin/env python3
"""Hostile and malformed input against every API route of the development stack.

Every route is called as an administrator and as a domain user with broken path IDs, broken query strings, and broken
bodies: wrong types, huge values, deep nesting, control characters, injection strings, and bytes that are not JSON. A
route passes when it answers with a client error, never 5xx (503 analytics_unavailable excepted). After the sweep the
API must still be healthy, the queue must keep working, and no job may have crashed on what the routes accepted.

Path IDs that would name a real record are never sent to routes that delete or act on platform state; the only real
target is a throwaway domain owned by a throwaway user, both removed at the end.
"""

from __future__ import annotations

import json
import os
import random
import signal
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import uuid

BASE_URL = os.environ.get("CDNF_BASE_URL", "http://localhost:8080").rstrip("/")
COMPOSE_FILE = os.environ.get("CDNF_COMPOSE_FILE", "compose.dev.yml")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
RUN_ID = f"{int(time.time())}-{secrets.token_hex(3)}"
ADMIN_EMAIL = f"hostile-admin-{RUN_ID}@example.test"
USER_EMAIL = f"hostile-user-{RUN_ID}@example.test"
PASSWORD = f"Hostile-1-{secrets.token_urlsafe(18)}"
DOMAIN = f"hostile-{RUN_ID}.test"

# Routes that act on the whole platform with no input to validate, or end the session the sweep is using.
SKIPPED = {
    ("POST", "api/admin/backups"), ("POST", "api/admin/challenge-keys/rotate"), ("POST", "api/admin/dns/reconcile"),
    ("POST", "api/admin/edge-deployments/reconcile"), ("POST", "api/auth/logout"), ("PUT", "api/me/password"),
    ("POST", "api/admin/usage/rebuild"),
}

HOSTILE_IDS = [
    "0", "-1", "abc", "99999999999999999999999", "1.5", "1e9", "%00", "%27%20or%201%3D1--", "..%2F..%2Fetc%2Fpasswd",
    "00000000-0000-0000-0000-000000000000", "not-a-uuid-" + "x" * 300, "%E2%80%AE", "%F0%9F%92%A5", "null", "true",
    "9223372036854775808", "2147483648",
]

STRINGS = [
    "", " ", "a" * 70000, "\u0000", "‮ه", "😀" * 500, "'; DROP TABLE domains; --", "<script>alert(1)</script>",
    "${jndi:ldap://x}", "{{7*7}}", "../../../../etc/passwd", "\r\nX-Injected: 1", "-1", "NaN", "Infinity", "1e309",
    "xn--", "*.*.*", "..", "127.0.0.1", "::1", "169.254.169.254", "http://169.254.169.254/latest/meta-data", "ftp://x",
    "2026-02-30T25:61:61Z", "0000-00-00", "null", "true", "\\", "%", "\t",
]
NUMBERS = [-1, 0, 2**31, 2**63, -(2**63) - 1, 2**64, 1.5, 1e308, -1e308]
SHAPES = [None, True, False, [], {}, [[[]]], {"a": {"b": {"c": {}}}}, ["x"] * 5000]

FIELDS = [
    "name", "type", "content", "value", "ttl", "priority", "enabled", "action", "conditions", "origin", "origins",
    "hostname", "url", "urls", "records", "rules", "settings", "mode", "ips", "cidr", "country", "countries", "expires_at",
    "from", "to", "email", "password", "kind", "pool_id", "edge_id", "domain_id", "user_id", "path", "headers", "methods",
    "status", "tags", "items", "data", "actions", "zone", "proxied", "port", "weight", "address", "addresses", "format",
    "filters", "datasets", "destination", "token", "description", "note", "group", "key", "scope", "limit", "per_page",
]


def deep(levels: int) -> object:
    value: object = "x"
    for _ in range(levels):
        value = {"a": value}
    return value


def hostile_bodies() -> list[bytes | object]:
    bodies: list[bytes | object] = [
        b"", b"{", b"not json at all", b"\x00\xff\xfe", b'{"a":' * 5000, b"[" * 10000, b'"just a string"', b"12",
        b"null", b'{"name": "\xff\xfe"}', [], [{}] * 3, deep(600), {"__proto__": {"admin": True}},
    ]
    for field in FIELDS:
        bodies.append({field: secrets.choice(STRINGS)})
        bodies.append({field: secrets.choice(NUMBERS)})
        bodies.append({field: secrets.choice(SHAPES)})
    bodies.append({field: secrets.choice(STRINGS + NUMBERS + SHAPES) for field in FIELDS})
    bodies.append({"records": [{"type": t, "name": "@", "content": secrets.choice(STRINGS), "ttl": secrets.choice(NUMBERS)}
                               for t in ("A", "AAAA", "CNAME", "MX", "TXT", "CAA", "SRV", "NS", "SOA", "PTR", "X")]})
    bodies.append({"rules": [{"conditions": [{"field": secrets.choice(STRINGS), "operator": secrets.choice(STRINGS),
                                              "value": secrets.choice(STRINGS + SHAPES)}]} for _ in range(20)]})
    return bodies


QUERIES = [
    "?cursor=garbage", "?cursor=" + "A" * 4000, "?per_page=-1", "?per_page=10000000", "?per_page[]=1", "?page=-5",
    "?from=notadate&to=yesterday", "?from=2026-12-13T00:00:00Z&to=1999-01-01T00:00:00Z", "?filter[x][y][z]=1",
    "?sort=;drop", "?search=%00%27", "?limit=1e9", "?window=-1", "?domain_ids[]=abc&domain_ids[]=-1", "?q=" + "%F0%9F" * 300,
]


def request(method: str, path: str, token: str | None, body: bytes | object | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, str]:
    sent = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        sent.setdefault("Content-Type", "application/json")
    if token:
        sent["Authorization"] = f"Bearer {token}"
    if method != "GET":
        sent.setdefault("Idempotency-Key", str(uuid.uuid4()))
    call = urllib.request.Request(BASE_URL + path, data=data, headers=sent, method=method)
    try:
        with urllib.request.urlopen(call, timeout=30) as response:
            return response.status, response.read(200000).decode(errors="replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read(200000).decode(errors="replace")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        return 599, f"{type(error).__name__}: {error}"


def compose(*args: str, timeout: int = 60) -> str:
    return subprocess.run(["docker", "compose", "-f", COMPOSE_FILE, *args], cwd=ROOT, check=True, capture_output=True,
                          text=True, timeout=timeout).stdout


def tinker(code: str) -> str:
    return compose("exec", "-T", "core", "php", "artisan", "tinker", f"--execute={code}").strip()


def php(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def login(email: str) -> str:
    status, body = request("POST", "/api/auth/login", None, {"email": email, "password": PASSWORD, "device_name": "hostile"})
    assert status == 200, (status, body)
    return json.loads(body)["data"]["token"]


def log_errors() -> int:
    out = compose("exec", "-T", "core", "sh", "-c", "cat storage/logs/*.log 2>/dev/null | grep -c '\\.ERROR:' || true")
    return int(out.strip() or 0)


def failed_jobs() -> int:
    # The throwaway domain's nameserver allocation cannot resolve a .test name on a development stack; that failure is
    # the environment, not the input, so it is not counted.
    return int(tinker("echo Illuminate\\Support\\Facades\\DB::table('failed_jobs')->where('exception', 'not like', "
                      "'RuntimeException: DNSSEC validation or DNS resolution failed%')->count();").splitlines()[-1])


LIFTED = {"rate_limits": {"account_reads_per_minute": 10000, "account_mutations_per_minute": 5000, "bulk_per_minute": 1000,
                          "origin_tests_per_minute": 1000},
          "account_limits": {"domain_changes_per_minute": 5000}}


def settings(group: str) -> dict:
    return json.loads(tinker(f"echo json_encode(App\\Models\\SystemSetting::query()->find({php(group)})->values);").splitlines()[-1])


def put_settings(group: str, values: dict) -> None:
    tinker(f"app(App\\Support\\PlatformSettings::class)->update({php(group)}, json_decode({php(json.dumps(values))}, true));")


SAVED: dict[str, dict] = {}


def main() -> int:
    # Rate limits answer 429 before validation runs, so the sweep lifts them for its own run and restores them after.
    for group, values in LIFTED.items():
        SAVED[group] = {key: settings(group).get(key) for key in values}
        put_settings(group, values)
    routes = json.loads(compose("exec", "-T", "core", "php", "artisan", "route:list", "--path=api", "--json"))
    routes = [r for r in routes if r["uri"].startswith("api/")]
    tinker(f"App\\Models\\User::query()->create(['name'=>'Hostile Admin','email'=>{php(ADMIN_EMAIL)},"
           f"'password'=>Illuminate\\Support\\Facades\\Hash::make({php(PASSWORD)}),'type'=>'admin']);"
           f"App\\Models\\User::query()->create(['name'=>'Hostile User','email'=>{php(USER_EMAIL)},"
           f"'password'=>Illuminate\\Support\\Facades\\Hash::make({php(PASSWORD)}),'type'=>'user']);")
    admin, user = login(ADMIN_EMAIL), login(USER_EMAIL)
    status, body = request("POST", "/api/domains", user, {"name": DOMAIN})
    assert status in (200, 201, 202), (status, body)
    domain_id = str(json.loads(body)["data"]["id"])
    errors_before, failed_before = log_errors(), failed_jobs()
    started = time.monotonic()

    failures: list[str] = []
    jobs: list[tuple] = []
    bodies = hostile_bodies()

    def check(method: str, path: str, token: str, body: bytes | object | None = None, headers: dict | None = None) -> None:
        status, text = request(method, path, token, body, headers)
        if status >= 500 and not (status == 503 and "analytics_unavailable" in text):
            shown = body if isinstance(body, bytes) else json.dumps(body)[:160] if body is not None else ""
            failures.append(f"{status} {method} {path[:160]} body={str(shown)[:160]!r} -> {text[:200]!r}")

    for route in routes:
        method = route["method"].split("|")[0]
        uri = route["uri"]
        if (method, uri) in SKIPPED or uri.startswith("api/auth/login"):
            continue
        rng = random.Random(f"{method} {uri}")
        params = re.findall(r"\{(\w+)\??\}", uri)
        tokens = [admin] if uri.startswith("api/admin") else [user, admin]
        # Broken IDs in every position, one at a time; the other positions get the throwaway domain or a broken ID.
        for position, _ in enumerate(params):
            for hostile in rng.sample(HOSTILE_IDS, 8):
                path = uri
                for index, name in enumerate(params):
                    value = hostile if index == position else (domain_id if name == "domain" else "1")
                    if name != "domain" and index != position and method != "GET":
                        value = hostile  # never act on a real record other than the throwaway domain
                    path = re.sub(r"\{" + name + r"\??\}", value, path, count=1)
                for token in tokens:
                    jobs.append((method, "/" + path, token, {} if method != "GET" else None, None))
        # Real throwaway domain with broken bodies and queries; other IDs stay broken.
        if params and set(params) - {"domain"} and method != "GET":
            continue
        if method == "DELETE" and params == ["domain"]:
            continue
        target = "/" + re.sub(r"\{domain\??\}", domain_id, re.sub(r"\{(?!domain)(\w+)\??\}", "1", uri))
        for token in tokens:
            if method == "GET":
                for query in QUERIES:
                    jobs.append((method, target + query, token, None, None))
            else:
                for body in rng.sample(bodies, 30):
                    jobs.append((method, target, token, body, None))
                jobs.append((method, target, token, b"name=x&type=y", {"Content-Type": "application/x-www-form-urlencoded"}))
                jobs.append((method, target, token, {"name": "x"}, {"Idempotency-Key": "\u00e9" * 300}))

    print(f"sweep: {len(jobs)} calls over {len(routes)} routes", flush=True)
    with ThreadPoolExecutor(max_workers=16) as pool:
        for done, _ in enumerate(pool.map(lambda job: check(*job), jobs), start=1):
            if done % 2000 == 0:
                print(f"progress: {done}/{len(jobs)} calls, {len(failures)} server errors, {round(time.monotonic() - started)}s", flush=True)
    calls = len(jobs)

    # The platform must still answer and work through its queue after the sweep.
    health_status, health = request("GET", "/api/health", None)
    time.sleep(20)
    errors_after, failed_after = log_errors(), failed_jobs()
    print(json.dumps({"calls": calls, "server_errors": len(failures), "health": health_status,
                      "new_log_errors": errors_after - errors_before, "new_failed_jobs": failed_after - failed_before,
                      "seconds": round(time.monotonic() - started)}))
    for line in failures[:400]:
        print("FAIL", line)
    if health_status != 200:
        print("FAIL the API is not healthy after the sweep:", health[:300])
    passed = not failures and health_status == 200 and failed_after == failed_before and errors_after == errors_before
    print("hostile_input=" + ("passed" if passed else "failed"))
    return 0 if passed else 1


if __name__ == "__main__":
    # A stopped sweep still restores the settings it lifted and removes its fixtures.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        sys.exit(main())
    finally:
        for group, values in SAVED.items():
            try:
                put_settings(group, {key: value for key, value in values.items() if value is not None})
            except Exception as restore_error:  # noqa: BLE001
                print(f"warning: could not restore {group}: {restore_error}", file=sys.stderr)
        try:
            tinker("foreach (App\\Models\\Domain::withTrashed()->where('name'," + php(DOMAIN) + ")->get() as $d) { $d->forceDelete(); }"
                   "App\\Models\\User::query()->whereIn('email',[" + php(ADMIN_EMAIL) + "," + php(USER_EMAIL) + "])->delete();")
        except Exception as cleanup_error:  # noqa: BLE001 - the report must still print
            print(f"warning: cleanup failed: {cleanup_error}", file=sys.stderr)
