#!/usr/bin/env python3
"""Wildcard records through the real API, hidden primary, signed zone transfer, PowerDNS node, and DNSdist.

It builds its own disposable network, databases, and control plane, so it changes nothing in a running stack. It needs
the core image, its dependency volume, and a GeoIP database volume (make dev-up creates all three).
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
RUN = secrets.token_hex(3)
PREFIX = os.environ.get("CDNF_PREFIX", "cdnf-wildcard") + "-" + RUN
CORE_IMAGE = os.environ.get("CDNF_CORE_IMAGE", "cdnfoundry-dev-core:latest")
VENDOR = os.environ.get("CDNF_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
MMDB = os.environ.get("CDNF_MMDB_VOLUME", "cdnfoundry-dev_mmdb")
PDNS_IMAGE = "powerdns/pdns-auth-51:5.1.8@sha256:4818a2084b014ac8c2e137a2c16a05ee7e42dc7af062f833ee9d253009bea758"
DNSDIST_IMAGE = "powerdns/dnsdist-21:2.1.4@sha256:ec1347acec79e331b70516ca34a97f19f9f7e193fdd0010431278a9c21817d23"
POSTGRES_IMAGE = "postgres:18.6-alpine3.24"
ZONE = f"wild-{RUN}.test"
CHILD = f"shop.{ZONE}"
EMAIL = f"e2e-{RUN}@example.test"
PASSWORD = f"e2e-{secrets.token_urlsafe(20)}"
KEY = "cdnf-nodes"
CATALOG = "catalog.cdnfoundry.invalid."

containers: list[str] = []
addresses: dict[str, str] = {}
dns_port = 0


def docker(*arguments: str, stdin: str | None = None, timeout: int = 300) -> str:
    result = subprocess.run(["docker", *arguments], input=stdin, text=True, capture_output=True, timeout=timeout)
    if result.returncode != 0:
        raise AssertionError(f"docker {' '.join(arguments[:3])} failed: {(result.stderr + result.stdout).strip()[-2000:]}")
    return result.stdout


def start(name: str, *arguments: str) -> None:
    full = f"{PREFIX}-{name}"
    containers.append(full)
    docker("run", "-d", "--name", full, "--network", PREFIX, "--network-alias", name, "--cpus", "2", *arguments)
    addresses[name] = docker("inspect", "-f", "{{(index .NetworkSettings.Networks \"" + PREFIX + "\").IPAddress}}", full).strip()


def wait(description: str, check, timeout: int = 90):
    deadline = time.monotonic() + timeout
    last: object = None
    while time.monotonic() < deadline:
        try:
            value = check()
            if value:
                return value
            last = value
        except (AssertionError, OSError, subprocess.SubprocessError, urllib.error.URLError) as error:
            last = error
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {description}: {last}")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def http(method: str, url: str, payload: object | None = None, headers: dict[str, str] | None = None) -> tuple[int, object]:
    request = urllib.request.Request(url, method=method, data=None if payload is None else json.dumps(payload).encode(),
                                     headers={"Accept": "application/json", "Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return error.code, raw.decode(errors="replace")[:2000]


def api(method: str, path: str, payload: object | None = None, token: str | None = None, expect: int | None = None) -> object:
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, body = http(method, f"http://{addresses['core']}:8000{path}", payload, headers)
    if (expect is None and status >= 300) or (expect is not None and status != expect):
        raise AssertionError(f"{method} {path} returned HTTP {status}: {body}")
    return body


def pdns(node: str, method: str, path: str, payload: object | None = None) -> tuple[int, object]:
    return http(method, f"http://{addresses[node]}:8081/api/v1/servers/localhost{path}", payload, {"X-API-Key": "pdns-dev-api-key"})


def query(name: str, kind: str, *, server: str = "127.0.0.1", tcp: bool = False, subnet: str | None = None) -> tuple[str, list[str]]:
    """The response code and the answer values through DNSdist."""
    command = ["dig", f"@{server}", "-p", str(dns_port), name, kind, "+noall", "+comments", "+answer", "+tries=1", "+time=3"]
    command += ["+tcp"] if tcp else []
    command += [f"+subnet={subnet}"] if subnet else []
    output = subprocess.run(command, check=True, text=True, capture_output=True, timeout=10).stdout
    status = next((line.split("status: ")[1].split(",")[0] for line in output.splitlines() if "status: " in line), "")
    values = [line.split(None, 4)[4] for line in output.splitlines() if line and not line.startswith(";")]
    return status, values


def answers(name: str, kind: str, *expected: str, **options) -> None:
    status, values = query(name, kind, **options)
    assert status == "NOERROR" and sorted(values) == sorted(expected), (name, kind, status, values, expected)


def nothing(name: str, kind: str, status: str) -> None:
    actual, values = query(name, kind)
    assert actual == status and values == [], (name, kind, actual, values, status)


def serve(zone: str) -> None:
    """What a DNS node does: refresh the catalog, sign the pulls of a new zone, and wait for the primary's serial."""
    wanted = wait(f"{zone} on the primary", lambda: pdns("pdns-primary", "GET", f"/zones/{zone}.")[1].get("serial"))

    def pulled() -> bool:
        status, body = pdns("pdns-auth", "GET", f"/zones/{zone}.")
        if status != 200:
            pdns("pdns-auth", "PUT", f"/zones/{CATALOG}/axfr-retrieve")
            return False
        if KEY + "." not in body.get("slave_tsig_key_ids", []) and KEY not in body.get("slave_tsig_key_ids", []):
            pdns("pdns-auth", "PUT", f"/zones/{zone}.", {"slave_tsig_key_ids": [KEY]})
        if body.get("serial") != wanted:
            pdns("pdns-auth", "PUT", f"/zones/{zone}./axfr-retrieve")
            return False
        return True

    wait(f"{zone} on the node", pulled)


def record(token: str, domain: int, kind: str, name: str, content: str | None = None, expect: int | None = None, **extra) -> object:
    payload = {"type": kind, "name": name, "ttl": 30, **({} if content is None else {"content": content}), **extra}
    return api("POST", f"/api/domains/{domain}/dns/records", payload, token, expect)


def stack() -> None:
    # No IPv6 on the network itself: dnsdist listens on IPv4 and Docker forwards the published IPv6 port to it, as in the
    # development stack.
    docker("network", "create", PREFIX)
    start("control-db", "--memory", "512m", "--network-alias", "pdns-db", "-e", "POSTGRES_USER=cdnf",
          "-e", "POSTGRES_PASSWORD=cdnf-dev-only", "-e", "POSTGRES_DB=cdnf", "--tmpfs", "/var/lib/postgresql", POSTGRES_IMAGE)
    database = f"{PREFIX}-control-db"
    wait("PostgreSQL", lambda: "1" in docker("exec", database, "psql", "-h", "127.0.0.1", "-U", "cdnf", "-tAc", "select 1"))
    for statement in ("create role pdns login password 'pdns-dev-only'", "create database pdns owner pdns"):
        docker("exec", database, "psql", "-U", "cdnf", "-c", statement)
    schema = docker("run", "--rm", "--entrypoint", "cat", PDNS_IMAGE, "/usr/local/share/doc/pdns/schema.pgsql.sql")
    docker("exec", "-i", "-e", "PGPASSWORD=pdns-dev-only", database, "psql", "-h", "127.0.0.1", "-U", "pdns", "-d", "pdns",
           "-v", "ON_ERROR_STOP=1", stdin=schema)

    start("pdns-primary", "--memory", "256m", "-v", f"{ROOT}/docker/pdns/primary.conf:/etc/powerdns/pdns.conf:ro", PDNS_IMAGE)
    start("pdns-auth", "--memory", "256m", "-v", f"{ROOT}/docker/pdns/pdns.conf:/etc/powerdns/pdns.conf:ro",
          "-v", f"{ROOT}/docker/pdns/geoip-zones.yml:/etc/powerdns/geoip-zones.yml:ro", "-v", f"{MMDB}:/mmdb:ro",
          "--tmpfs", "/var/lib/powerdns:mode=1777", "--entrypoint", "sh", PDNS_IMAGE, "-c",
          "sqlite3 /var/lib/powerdns/pdns.sqlite3 < /usr/local/share/doc/pdns/schema.sqlite3.sql; "
          "exec pdns_server --daemon=no --guardian=no --disable-syslog")
    global dns_port
    dns_port = free_port()
    start("dnsdist", "--memory", "256m", "-p", f"127.0.0.1:{dns_port}:53/udp", "-p", f"127.0.0.1:{dns_port}:53/tcp",
          "-p", f"[::1]:{dns_port}:53/udp", "-p", f"[::1]:{dns_port}:53/tcp",
          "-v", f"{ROOT}/docker/dnsdist/dnsdist.conf:/etc/dnsdist/dnsdist.conf:ro", DNSDIST_IMAGE)

    environment = {
        "APP_ENV": "local", "APP_KEY": "base64:" + base64.b64encode(secrets.token_bytes(32)).decode(),
        "APP_CONFIG_CACHE": "/tmp/config.php", "DB_CONNECTION": "pgsql", "DB_HOST": "control-db", "DB_DATABASE": "cdnf",
        "DB_USERNAME": "cdnf", "DB_PASSWORD": "cdnf-dev-only", "CACHE_STORE": "file", "SESSION_DRIVER": "array",
        "QUEUE_CONNECTION": "sync", "OBJECT_STORE_ENABLED": "false", "ACME_ENABLED": "false",
        "GEOIP_DATABASE": "/mmdb/GeoLite2-City.mmdb", "LOG_CHANNEL": "stderr",
    }
    arguments = [value for key, content in environment.items() for value in ("-e", f"{key}={content}")]
    start("core", "--memory", "768m", *arguments, "-v", f"{ROOT}/core:/app:ro", "-v", f"{VENDOR}:/app/vendor:ro",
          "-v", f"{ROOT}/VERSION:/VERSION:ro", "-v", f"{MMDB}:/mmdb:ro", "--tmpfs", "/app/storage:mode=1777",
          "--tmpfs", "/app/bootstrap/cache:mode=1777", "--entrypoint", "sh", CORE_IMAGE, "-c",
          "cd /app && mkdir -p storage/framework/cache/data storage/framework/sessions storage/framework/views storage/logs "
          "&& php artisan migrate --force && exec php artisan serve --host=0.0.0.0 --port=8000 --no-reload")
    wait("the control plane", lambda: http("GET", f"http://{addresses['core']}:8000/api/health")[0] == 200, 180)


def sign_in() -> str:
    code = ("App\\Models\\User::query()->create(['name'=>'E2E','email'=>'" + EMAIL + "','password'=>Illuminate\\Support\\Facades\\Hash::make('"
            + PASSWORD + "'),'type'=>'admin']);")
    docker("exec", f"{PREFIX}-core", "php", "artisan", "tinker", f"--execute={code}")
    return api("POST", "/api/auth/login", {"email": EMAIL, "password": PASSWORD, "device_name": "e2e"})["data"]["token"]


def platform(token: str) -> None:
    cluster = api("POST", "/api/admin/dns/clusters", {
        "name": "e2e", "location": "e2e", "api_url": "http://pdns-primary:8081", "transfer_endpoint": f"{addresses['pdns-primary']}:5300",
        "api_key": "pdns-dev-api-key", "server_id": "localhost", "nameservers": [{"hostname": "ns1.cdnf.test"}, {"hostname": "ns2.cdnf.test"}],
    }, token)["data"]
    api("POST", f"/api/admin/dns/clusters/{cluster['id']}/enable", {}, token)
    settings = {
        "platform_domain": "cdnf.test", "proxy_hostname": "proxy.cdnf.test",
        "nameservers": [{"hostname": "ns1.cdnf.test", "ipv4": "8.8.8.8"}, {"hostname": "ns2.cdnf.test", "ipv4": "1.1.1.1"}],
        "soa_primary": "ns1.cdnf.test", "soa_mailbox": "hostmaster.cdnf.test", "soa_refresh": 3600, "soa_retry": 600,
        "soa_expire": 1209600, "soa_minimum_ttl": 30, "default_ttl": 30,
    }
    confirmation = api("POST", "/api/admin/system/settings/dns/validate", settings, token)["data"]["confirmation_token"]
    api("PATCH", "/api/admin/system/settings/dns", settings | {"confirmation_token": confirmation}, token)

    key = wait("the transfer key", lambda: pdns("pdns-primary", "GET", f"/tsigkeys/{KEY}")[1].get("key"))
    status, body = pdns("pdns-auth", "POST", "/tsigkeys", {"name": KEY, "algorithm": "hmac-sha256", "key": key})
    assert status == 201, (status, body)
    status, body = pdns("pdns-auth", "POST", "/zones", {"name": CATALOG, "kind": "Consumer",
                                                         "masters": [f"{addresses['pdns-primary']}:5300"], "slave_tsig_key_ids": [KEY]})
    assert status == 201, (status, body)


def add_domain(token: str, name: str) -> int:
    # Adding a domain asks the real parent zone for its delegation, which a .test name has none of, and the synchronous
    # queue would run that lookup at once. The claim is written directly instead, with the pair such a name gets.
    code = ("$domain = Illuminate\\Support\\Facades\\DB::transaction(function () { $domain = App\\Models\\Domain::query()->create(['name'=>'" + name + "','display_name'=>'" + name + "',"
            "'lifecycle_state'=>App\\Enums\\DomainLifecycleState::PendingVerification,'revision'=>1,"
            "'delegation_token'=>bin2hex(random_bytes(16)),'claim_expires_at'=>now()->addDays(7)]);"
            " $domain->reserveNameserverPair([]); return $domain; }); echo 'id='.$domain->id;")
    domain = int(docker("exec", f"{PREFIX}-core", "php", "artisan", "tinker", f"--execute={code}").split("id=")[1].split()[0])
    api("POST", f"/api/admin/domains/{domain}/force-verify", {}, token)
    api("POST", f"/api/domains/{domain}/activate", {}, token)
    return domain


def wildcards(token: str, enabled: bool) -> None:
    api("PATCH", "/api/admin/system/settings/dns_records", {"values": {"wildcard_records": enabled}}, token)


def dns_only(token: str, domain: int, child: int) -> None:
    refused = record(token, domain, "A", "*", "192.0.2.10", expect=422)
    assert "turned off" in refused["errors"]["name"][0], refused
    wildcards(token, True)
    wildcard = record(token, domain, "A", "*", "192.0.2.10")["data"]["id"]
    record(token, domain, "AAAA", "*", "2001:db8::10")
    record(token, domain, "MX", "*", "mail.example.net.", priority=10)
    record(token, domain, "TXT", "*", "from-the-wildcard")
    record(token, domain, "CNAME", "*.alias", "target.example.net.")
    record(token, domain, "A", "www", "192.0.2.20")
    record(token, domain, "TXT", "text-only", "own-record")
    record(token, domain, "A", "deep.branch", "192.0.2.30")
    record(token, child, "A", "@", "192.0.2.40")
    record(token, child, "A", "known", "192.0.2.41")
    serve(ZONE)
    serve(CHILD)

    wait("the wildcard", lambda: query(f"anna.{ZONE}", "A")[1] == ["192.0.2.10"])
    for tcp in (False, True):
        for server in ("127.0.0.1", "::1"):
            answers(f"ben.{ZONE}", "A", "192.0.2.10", server=server, tcp=tcp)
            answers(f"ben.{ZONE}", "AAAA", "2001:db8::10", server=server, tcp=tcp)
    answers(f"a.b.{ZONE}", "A", "192.0.2.10")
    answers(f"anna.{ZONE}", "MX", "10 mail.example.net.")
    answers(f"anna.{ZONE}", "TXT", '"from-the-wildcard"')
    answers(f"x.alias.{ZONE}", "CNAME", "target.example.net.")
    nothing(f"anna.{ZONE}", "CAA", "NOERROR")
    # A name with any record of its own, or with names below it, is never answered by the wildcard.
    answers(f"www.{ZONE}", "A", "192.0.2.20")
    nothing(f"www.{ZONE}", "AAAA", "NOERROR")
    nothing(f"text-only.{ZONE}", "A", "NOERROR")
    nothing(f"branch.{ZONE}", "A", "NOERROR")
    nothing(f"other.branch.{ZONE}", "A", "NXDOMAIN")
    # The separately added subdomain answers for itself and never uses the parent's wildcard.
    answers(f"known.{CHILD}", "A", "192.0.2.41")
    answers(CHILD, "A", "192.0.2.40")
    nothing(f"unknown.{CHILD}", "A", "NXDOMAIN")
    # The name certificate checks are published at is answered only by what the platform publishes there.
    record(token, domain, "TXT", "_acme-challenge", "published-check")
    serve(ZONE)
    wait("the check record", lambda: query(f"_acme-challenge.{ZONE}", "TXT")[1] == ['"published-check"'])
    nothing(f"_acme-challenge.{ZONE}", "A", "NOERROR")

    wildcards(token, False)
    record(token, domain, "A", "*.new", "192.0.2.11", expect=422)
    api("PATCH", f"/api/domains/{domain}/dns/records/{wildcard}", {"content": "192.0.2.12"}, token, expect=422)
    record(token, domain, "A", "later", "192.0.2.50")
    serve(ZONE)
    wait("the new record", lambda: query(f"later.{ZONE}", "A")[1] == ["192.0.2.50"])
    answers(f"carla.{ZONE}", "A", "192.0.2.10")
    api("DELETE", f"/api/domains/{domain}/dns/records/{wildcard}", token=token)
    serve(ZONE)
    wait("the removal", lambda: query(f"carla.{ZONE}", "A") == ("NOERROR", []))
    wildcards(token, True)


def geo_dns(token: str, domain: int) -> None:
    geo = {"default": ["192.0.2.60"], "countries": {"US": ["192.0.2.61"]}}
    record(token, domain, "A", "*.geo", mode="geo_dns", geo=geo)
    record(token, domain, "AAAA", "*.geo", mode="geo_dns", geo={"default": ["2001:db8::60"], "countries": {"US": ["2001:db8::61"]}})
    record(token, domain, "A", "fixed.geo", "192.0.2.62")
    serve(ZONE)
    # A public network the GeoIP database places in the United States, and a documentation network it places nowhere.
    wait("the geo wildcard", lambda: query(f"anna.geo.{ZONE}", "A", subnet="8.8.8.0/24")[1] == ["192.0.2.61"])
    for server in ("127.0.0.1", "::1"):
        answers(f"ben.geo.{ZONE}", "A", "192.0.2.61", server=server, subnet="8.8.8.0/24")
        answers(f"ben.geo.{ZONE}", "A", "192.0.2.60", server=server, subnet="192.0.2.0/24")
        answers(f"ben.geo.{ZONE}", "AAAA", "2001:db8::61", server=server, subnet="8.8.8.0/24", tcp=True)
    answers(f"a.b.geo.{ZONE}", "A", "192.0.2.60", subnet="192.0.2.0/24")
    answers(f"fixed.geo.{ZONE}", "A", "192.0.2.62", subnet="8.8.8.0/24")
    nothing(f"fixed.geo.{ZONE}", "AAAA", "NOERROR")


def proxied(token: str, domain: int) -> None:
    """A proxied wildcard is published like any proxied subdomain: a CNAME to the pool's hostname."""
    origin = {"host": "8.8.8.8", "port": 443, "scheme": "https", "host_header": f"*.cdn.{ZONE}", "sni": f"*.cdn.{ZONE}",
              "verify_tls": True, "connect_timeout_ms": 1000, "response_timeout_ms": 5000, "retry_count": 0, "websocket": False}
    record(token, domain, "A", "*.cdn", mode="proxied", origin=origin)
    record(token, domain, "A", "exact.cdn", "192.0.2.70")
    serve(ZONE)
    target = wait("the proxied wildcard", lambda: query(f"anna.cdn.{ZONE}", "CNAME")[1])
    assert len(target) == 1 and target[0].endswith(".cdnf.test."), target
    for server in ("127.0.0.1", "::1"):
        for kind in ("A", "AAAA"):
            status, values = query(f"ben.cdn.{ZONE}", kind, server=server)
            assert status == "NOERROR" and target[0] in values, (kind, status, values, target)
    answers(f"exact.cdn.{ZONE}", "A", "192.0.2.70")


def main() -> None:
    try:
        stack()
        token = sign_in()
        platform(token)
        domain = add_domain(token, ZONE)
        child = add_domain(token, CHILD)
        dns_only(token, domain, child)
        geo_dns(token, domain)
        proxied(token, domain)
        print("dns_wildcard_e2e=passed dns_only=passed geo_dns=passed proxied_cname=passed rfc4592=passed subdomain_zone=passed ipv4=passed ipv6=passed switch_off=passed")
    except BaseException:
        for name in containers:
            log = subprocess.run(["docker", "logs", "--tail", "20", name], capture_output=True, text=True).stdout[-3000:]
            print(f"--- {name}\n{log}")
        raise
    finally:
        for name in containers:
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
        subprocess.run(["docker", "network", "rm", PREFIX], capture_output=True)


if __name__ == "__main__":
    main()
