#!/usr/bin/env python3
"""Purges delivered on the signed purge log to a real agent, hub and OpenResty cell.

Brings up PostgreSQL, the real control plane (the control image behind the real edge-control nginx with mutual TLS), a
regional hub, a forging hub, an origin that numbers every response, the edge agent with the runtime store and purge
markers, and one edge-runtime cell whose cache survives a restart, on one disposable internal network with generated
keys. The checks, over IPv4 and IPv6:

1. the edge follows the log: a URL purge creates no task for it, makes exactly that URL stale, and succeeds by sequence;
2. a whole-domain purge makes every URL of that domain stale and leaves another domain cached;
3. purged objects stay purged after the cell restarts with its cache intact, and cached objects stay cached;
4. a batch forged by the first hub is refused and the purges arrive through the next source;
5. purges made while the agent is stopped are applied when it starts again;
6. with the agent's switch off the host is handed back to tasks, and what was purged stays purged;
7. a burst of purges, reporting accepted-to-stale times measured on this host.

Needs the control image (CDNF_CORE_IMAGE) with its vendor volume (CDNF_CORE_VENDOR_VOLUME), and the agent and cell images
built from this checkout (CDNF_AGENT_IMAGE, CDNF_RUNTIME_IMAGE). CDNF_PURGE_BURST sets the number of burst purges
(default 1800). Nothing is persisted.
"""

import json
import os
import pathlib
import re
import secrets
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
import change_log_apply as base  # noqa: E402

sh, wait, pinned = base.sh, base.wait, base.pinned
AGENT_IMAGE = os.environ.get("CDNF_AGENT_IMAGE", "cdnfoundry/edge-agent:purge-log")
RUNTIME_IMAGE = os.environ.get("CDNF_RUNTIME_IMAGE", "cdnfoundry/edge-runtime:purge-log")
BURST = int(os.environ.get("CDNF_PURGE_BURST", "1800"))
NGINX_IMAGE = "nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8"
RUN = secrets.token_hex(4)
NETWORK = f"cdnf-e2e-purge-{RUN}"
DATABASE, FPM, NGINX, ORIGIN, CELL, AGENT, HUB, FORGER = (f"cdnf-e2e-purge-{n}-{RUN}" for n in ("db", "fpm", "nginx", "origin", "cell", "agent", "hub", "forger"))
FIRST, SECOND = "www.first.e2e.test", "www.second.e2e.test"

ORIGIN_SERVER = r'''
import http.server, itertools, socket, socketserver
serial = itertools.count(1)
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = ("%d %s\n" % (next(serial), self.path)).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args): pass
class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True
    request_queue_size = 256
Server(("::", 80), Handler).serve_forever()
'''

# A hub with a valid hub identity that answers every purge log request with a batch nobody signed.
FORGER_SERVER = r'''
import hashlib, http.server, json, ssl, urllib.parse
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path != "/edge/v1/purge-log":
            self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
        after = int(urllib.parse.parse_qs(url.query).get("after", ["0"])[0])
        entries = json.dumps([{"sequence": after + 1000, "domain": "second.e2e.test", "type": "all", "cache_epoch": 99, "cache_keys": [], "at": 1}])
        body = json.dumps({"data": {"entries_json": entries, "after": after, "first": after + 1000, "last": after + 1000, "count": 1, "floor": 0,
                                    "digest": hashlib.sha256(entries.encode()).hexdigest(), "signature": "00" * 64, "head": after + 1000}, "key_rotation": None}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *args): pass
server = http.server.ThreadingHTTPServer(("0.0.0.0", 8443), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/work/forger.crt", "/work/forger.key")
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
'''

FETCH = r'''
import http.client, json, sys
def get(address, host, path):
    connection = http.client.HTTPConnection(address, 8080, timeout=10)
    try:
        connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        return [response.status, response.read().decode("utf-8", "replace").split(" ")[0]]
    finally:
        connection.close()
print(json.dumps([get(*item) for item in json.loads(sys.argv[1])]))
'''

# The cell allows each client address 100 requests a second, so the burst scripts spread their requests over many
# loopback addresses, and send one in fifty over IPv6.
CLIENT = r'''
import http.client, json, pathlib, sys, time
host = sys.argv[1]
pool = [http.client.HTTPConnection("127.0.0.1", 8080, timeout=10, source_address=("127.1.%d.1" % n, 0)) for n in range(200)]
six = http.client.HTTPConnection("::1", 8080, timeout=10)
def get(index):
    connection = six if index % 50 == 0 else pool[index % 200]
    connection.request("GET", "/burst/%d" % index, headers={"Host": host})
    response = connection.getresponse()
    body = response.read().decode()
    assert response.status == 200, (index, response.status, body[:200])
    return body.split(" ")[0]
def stored(index):
    # Two equal answers in a row come from the cache; a domain admits only so many new objects a second.
    previous = get(index)
    for attempt in range(1000):
        current = get(index)
        if current == previous:
            return current
        previous = current
        time.sleep(0.02)
    raise AssertionError("never cached %d" % index)
'''

WARM = CLIENT + r'''
print(json.dumps([stored(index) for index in range(int(sys.argv[2]))]))
'''

# Watches sampled URLs from inside the cell and records when each first answers with a newer object.
WATCH = CLIENT + r'''
pending = {index: stored(index) for index in json.loads(sys.argv[2])}
pathlib.Path("/tmp/warm").write_text("ok")
seen, deadline = {}, time.time() + 180
while pending and time.time() < deadline:
    for index, serial in list(pending.items()):
        if get(index) != serial:
            seen[index] = time.time()
            del pending[index]
    time.sleep(0.02)
print(json.dumps(seen))
'''

# After the burst, every purged URL must answer with an object fetched after its purge.
SURVIVORS = CLIENT + r'''
print(sum(get(index) == serial for index, serial in enumerate(json.loads(sys.argv[2]))))
'''

PURGE = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Actions\DispatchCachePurge;
use App\Models\Domain;
use App\Models\User;
$spec = json_decode(file_get_contents($argv[1]), true, flags: JSON_THROW_ON_ERROR);
$actor = User::query()->first() ?? User::factory()->create();
$domain = Domain::query()->where('name', $spec['domain'])->firstOrFail();
$out = [];
foreach ($spec['purges'] as $urls) {
    $purge = DispatchCachePurge::execute($domain, $urls === null ? 'all' : 'urls', $urls ?? [], $actor, null);
    $out[] = ['sequence' => (int) $purge->sequence, 'accepted' => microtime(true), 'logged' => (bool) $purge->delivered_by_log];
}
echo json_encode($out);
"""


def main() -> None:
    environment = {
        "APP_ENV": "local", "APP_DEBUG": "false", "APP_KEY": base.APP_KEY, "APP_URL": "https://edge-control:8443", "DB_CONNECTION": "pgsql", "DB_HOST": DATABASE,
        "DB_PORT": "5432", "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": base.DB_PASSWORD, "CACHE_STORE": "database", "SESSION_DRIVER": "array",
        "QUEUE_CONNECTION": "sync", "LOG_CHANNEL": "stderr", "EDGE_ARTIFACT_SIGNING_KEY": base.SIGNING_KEY,
        "EDGE_IDENTITY_CA_CERTIFICATE": "/work/ca.crt", "EDGE_IDENTITY_CA_PRIVATE_KEY": "/work/ca.key", "EDGE_PROXY_SECRET_FILE": "/work/edge-proxy-secret.conf",
        "OBJECT_STORE_ENABLED": "false",
    }
    flags = [item for key, value in environment.items() for item in ("-e", f"{key}={value}")]
    vendor = base.VENDOR_VOLUME

    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-purge-") as name:
        work = pathlib.Path(name)
        work.chmod(0o755)
        for directory in ("state", "runtime", "store", "hub-cache", "hub-state", "cache", "nginx-tmp"):
            (work / directory).mkdir()
            (work / directory).chmod(0o777)

        def core(*arguments: str, entrypoint: str = "php", detach: bool = False, extra: tuple[str, ...] = ()):
            return sh("docker", "run", "--rm" if not detach else "-d", "--network", NETWORK, *flags, "-v", f"{ROOT / 'core'}:/app",
                      "-v", f"{work / 'security.php'}:/app/config/security.php:ro",
                      "--mount", f"type=volume,src={vendor},dst=/app/vendor,readonly", "-v", f"{work}:/work:ro", "--tmpfs", "/app/storage:mode=1777",
                      "--tmpfs", "/app/bootstrap/cache:mode=1777", "--tmpfs", "/tmp:mode=1777", *extra, "--entrypoint", entrypoint, base.CORE_IMAGE, *arguments)

        def scalar(query: str) -> str:
            return sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", query).stdout.strip()

        def logs(container: str) -> str:
            result = sh("docker", "logs", container, check=False)
            return result.stdout + result.stderr

        def fetch(items: list[tuple[str, str, str]]) -> list[list]:
            return json.loads(sh("docker", "run", "--rm", "--network", f"container:{CELL}", base.PYTHON, "python", "-c", FETCH, json.dumps(items)).stdout)

        def both(host: str, path: str) -> list[str]:
            answers = fetch([("127.0.0.1", host, path), ("::1", host, path)])
            assert all(status == 200 for status, _ in answers), (host, path, answers)
            return [serial for _, serial in answers]

        def cached(host: str, path: str) -> str:
            """Warms one URL until both address families answer with one stored object."""
            for _ in range(20):
                serials = both(host, path)
                if serials[0] == serials[1]:
                    return serials[0]
                time.sleep(0.2)
            raise AssertionError(f"{host}{path} never came from the cache")

        def purge(domain: str, purges: list) -> list[dict]:
            (work / "purge.json").write_text(json.dumps({"domain": domain, "purges": purges}))
            return json.loads(core("/work/purge.php", "/work/purge.json").stdout.strip().splitlines()[-1])

        def url(host: str, path: str) -> str:
            return f"http://{host}{path}"

        def status(sequence: int) -> str:
            return scalar(f"SELECT status FROM cache_purges WHERE sequence = {sequence}")

        def tasks() -> int:
            return int(scalar(f"SELECT count(*) FROM edge_tasks WHERE type = 'cache_purge' AND edge_id = '{pop_id}'"))

        for command in (
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=E2E Edge Identity CA", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(work / "ca.key"), "-out", str(work / "ca.crt")],
            ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=edge-control", "-addext", "subjectAltName=DNS:edge-control", "-keyout", str(work / "server.key"), "-out", str(work / "server.csr")],
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", "/CN=bootstrap", "-keyout", str(work / "bootstrap.key"), "-out", str(work / "bootstrap.crt")],
        ):
            sh(*command)

        def issue(label: str, csr: str, serial: str, extensions: list[str]) -> None:
            sh("openssl", "x509", "-req", "-in", str(work / csr), "-CA", str(work / "ca.crt"), "-CAkey", str(work / "ca.key"), "-set_serial", serial, "-days", "1",
               *extensions, "-out", str(work / f"{label}.crt"))

        issue("server", "server.csr", "100", ["-copy_extensions", "copy"])
        forger_id = "00000000-0000-4000-8000-0000000000ff"
        sh("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={forger_id}", "-keyout", str(work / "forger.key"), "-out", str(work / "forger.csr"))
        (work / "forger.ext").write_text("extendedKeyUsage=clientAuth\n")
        issue("forger", "forger.csr", "101", ["-extfile", str(work / "forger.ext")])
        (work / "edge-proxy-secret.conf").write_text(f'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "{base.PROXY_SECRET}";\n')
        for path in work.glob("*.key"):
            path.chmod(0o644)
        # One loopback client sends every request, so the per-client limits of the test's domains are raised out of the way.
        security = (ROOT / "core/config/security.php").read_text()
        for limit in ("requests_per_second", "request_burst"):
            security = re.sub(rf"'{limit}' => \d+", f"'{limit}' => 100000", security)
        (work / "security.php").write_text(security)
        for file, body in (("domains.php", base.DOMAINS), ("settings.php", base.SETTINGS), ("purge.php", PURGE)):
            (work / file).write_text(body)

        for _ in range(30):
            shade = secrets.randbelow(150) + 100
            subnet4, subnet6 = f"10.214.{shade}.0/24", f"fd00:cd0f:e2e1:{shade:x}::/64"
            if sh("docker", "network", "create", "--internal", "--ipv6", "--subnet", subnet4, "--subnet", subnet6, NETWORK, check=False).returncode == 0:
                break
        else:
            raise AssertionError("no free subnet for the disposable network")
        containers: list[str] = []
        try:
            containers.append(DATABASE)
            sh("docker", "run", "-d", "--name", DATABASE, "--network", NETWORK, "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf", "-e", f"POSTGRES_PASSWORD={base.DB_PASSWORD}", pinned("control-db"))
            wait(lambda: sh("docker", "exec", DATABASE, "pg_isready", "-U", "cdnf", "-d", "cdnf", check=False).returncode == 0, "PostgreSQL")
            time.sleep(3)
            core("/app/artisan", "migrate", "--force")
            containers.append(FPM)
            core("-F", "-d", "memory_limit=256M", entrypoint="php-fpm", detach=True, extra=("--name", FPM, "--network-alias", "core-fpm", "--user", "root"))
            containers.append(NGINX)
            sh("docker", "run", "-d", "--name", NGINX, "--network", NETWORK, "--network-alias", "edge-control", "-v", f"{ROOT / 'core'}:/app:ro",
               "-v", f"{ROOT / 'docker/nginx/edge-control.conf'}:/etc/nginx/conf.d/edge-control.conf:ro", "-v", f"{work / 'server.crt'}:/run/secrets/edge-control-server.crt:ro",
               "-v", f"{work / 'server.key'}:/run/secrets/edge-control-server.key:ro", "-v", f"{work / 'ca.crt'}:/run/secrets/edge-identity-ca.crt:ro",
               "-v", f"{work / 'edge-proxy-secret.conf'}:/run/secrets/edge-proxy-secret.conf:ro", NGINX_IMAGE)
            wait(lambda: sh("docker", "exec", NGINX, "wget", "-q", "-O", "/dev/null", "--no-check-certificate", "https://127.0.0.1:8443/healthz", check=False).returncode == 0, "the control plane TLS listener")
            containers.append(ORIGIN)
            sh("docker", "run", "-d", "--name", ORIGIN, "--network", NETWORK, base.PYTHON, "python", "-c", ORIGIN_SERVER)
            origin = json.loads(sh("docker", "inspect", ORIGIN).stdout)[0]["NetworkSettings"]["Networks"][NETWORK]["IPAddress"]
            core("/work/settings.php", "origin_safety", json.dumps({"private_origin_allowlist": [subnet4, subnet6]}))
            core("/work/settings.php", "purge_log", json.dumps({"enabled": True}))

            def enrol(label: str, hub: bool) -> tuple[str, str]:
                data = json.loads(core("/app/artisan", "cdnf:edges:enroll", label, "--country=DE", "--continent=EU", *(["--hub"] if hub else ["--ipv4=1.1.1.1", "--ipv6=2606:4700:4700::1111"])).stdout.strip().splitlines()[-1])
                return data["edge_id"], data["bootstrap_token"]

            shared = {"EDGE_CONTROL_URL": "https://edge-control:8443", "EDGE_CONTROL_CA_CERTIFICATE": "/work/ca.crt", "EDGE_IDENTITY_CA_CERTIFICATE": "/work/ca.crt"}
            hub_id, hub_token = enrol("hub-a", True)
            env = {**shared, "EDGE_ID": hub_id, "EDGE_BOOTSTRAP_TOKEN": hub_token, "EDGE_STATE_DIR": "/state", "EDGE_RUNTIME_DIR": "/runtime", "EDGE_HUB_CACHE_DIR": "/hubcache"}
            containers.append(HUB)
            sh("docker", "run", "-d", "--name", HUB, "--network", NETWORK, "--network-alias", "hub-a", "--user", "10101:10101", *[i for k, v in env.items() for i in ("-e", f"{k}={v}")],
               "-v", f"{work}:/work:ro", "-v", f"{work / 'hub-state'}:/state", "-v", f"{work / 'hub-cache'}:/hubcache", "--tmpfs", "/runtime:uid=10101", AGENT_IMAGE, "--hub")
            containers.append(FORGER)
            sh("docker", "run", "-d", "--name", FORGER, "--network", NETWORK, "--network-alias", "forger", "-v", f"{work}:/work:ro", base.PYTHON, "python", "-c", FORGER_SERVER)

            pop_id, pop_token = enrol("pop-1", False)
            serving = "cell-01"
            scalar(f"UPDATE edge_cells SET edge_pool_id = NULL WHERE edge_id = '{pop_id}' AND name <> '{serving}' RETURNING 1")
            settings = {"edge_ttl_seconds": 3600, "admission_requests": 1}
            spec = [{"name": f"{label}.e2e.test", "origin": origin, "records": [f"www.{label}.e2e.test"], "cache_settings": settings} for label in ("first", "second")]
            (work / "spec.json").write_text(json.dumps(spec))
            core("/work/domains.php", "/work/spec.json")

            def start_agent(markers: bool) -> None:
                sh("docker", "rm", "-f", AGENT, check=False)
                env = {**shared, "EDGE_ID": pop_id, "EDGE_BOOTSTRAP_TOKEN": pop_token, "EDGE_STATE_DIR": "/state", "EDGE_RUNTIME_DIR": "/runtime", "EDGE_STORE_DIR": "/store",
                       "EDGE_RUNTIME_STORE": "true", "EDGE_PURGE_MARKERS": "true" if markers else "false",
                       "EDGE_HUBS": f"{forger_id}=https://forger:8443,{hub_id}=https://hub-a:8443", "EDGE_STATUS_TOKEN": base.STATUS_TOKEN,
                       "EDGE_CELL_ASSIGNMENTS": json.dumps({serving: "shared-default"}), "EDGE_CELL_STATUS_URLS": f"http://{CELL}:9080/passive-failures"}
                sh("docker", "run", "-d", "--name", AGENT, "--network", NETWORK, "--user", "10101:10101", *[i for k, v in env.items() for i in ("-e", f"{k}={v}")],
                   "-v", f"{work}:/work:ro", "-v", f"{work / 'state'}:/state", "-v", f"{work / 'runtime'}:/runtime", "-v", f"{work / 'store'}:/store", AGENT_IMAGE)

            containers.append(AGENT)
            start_agent(True)
            containers.append(CELL)
            # The cache is a directory of this host, so it survives a restart of the cell as a production volume does.
            sh("docker", "run", "-d", "--name", CELL, "--network", NETWORK, "--network-alias", CELL, "-v", f"{work / 'cache'}:/var/cache/nginx", "--tmpfs", "/var/lib/nginx/tmp:rw,size=32m",
               "-e", f"EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/current/{serving}.json", "-e", f"EDGE_CELL_NAME={serving}", "-e", f"EDGE_STATUS_TOKEN={base.STATUS_TOKEN}",
               "-v", f"{work / 'runtime'}:/var/lib/cdnfoundry/runtime:ro", "-v", f"{work / 'store'}:/var/lib/cdnfoundry/store",
               "-v", f"{work / 'bootstrap.crt'}:/run/edge/tls.crt:ro", "-v", f"{work / 'bootstrap.key'}:/run/edge/tls.key:ro", RUNTIME_IMAGE)

            def serves(host: str) -> bool:
                try:
                    return fetch([("127.0.0.1", host, "/ready")])[0][0] == 200
                except Exception:
                    return False

            for host in (FIRST, SECOND):
                wait(lambda host=host: serves(host), f"the cell to serve {host}", 120)
            wait(lambda: scalar(f"SELECT purge_log_applied_sequence IS NOT NULL FROM edges WHERE id = '{pop_id}'") == "t", "the edge to follow the log", 60)

            # 1. A URL purge reaches the follower by the log and makes exactly that URL stale.
            before = {key: cached(*key) for key in ((FIRST, "/a"), (FIRST, "/b"), (SECOND, "/a"))}
            result = purge("first.e2e.test", [[url(FIRST, "/a")]])[0]
            assert result["logged"] and tasks() == 0, (result, tasks())
            started = time.time()
            wait(lambda: status(result["sequence"]) == "succeeded", "the purge to succeed by sequence", 30)
            settled = time.time() - started
            assert cached(FIRST, "/a") != before[(FIRST, "/a")]
            assert cached(FIRST, "/b") == before[(FIRST, "/b")] and cached(SECOND, "/a") == before[(SECOND, "/a")]
            print(f"1. URL purge: no task, stale over IPv4 and IPv6, other URLs cached, succeeded {settled:.1f} s after it was accepted")

            # 2. A whole-domain purge.
            before = {key: cached(*key) for key in ((FIRST, "/a"), (FIRST, "/b"), (SECOND, "/a"))}
            result = purge("first.e2e.test", [None])[0]
            wait(lambda: status(result["sequence"]) == "succeeded", "the full purge to succeed", 30)
            assert cached(FIRST, "/a") != before[(FIRST, "/a")] and cached(FIRST, "/b") != before[(FIRST, "/b")]
            assert cached(SECOND, "/a") == before[(SECOND, "/a")]
            print("2. domain purge: every URL of the domain stale, the other domain still cached")

            # 3. A cell restart keeps what was purged purged.
            old, kept = cached(FIRST, "/restart"), cached(FIRST, "/kept")
            result = purge("first.e2e.test", [[url(FIRST, "/restart")]])[0]
            wait(lambda: status(result["sequence"]) == "succeeded", "the purge before the restart", 30)
            sh("docker", "restart", CELL)
            wait(lambda: serves(FIRST), "the restarted cell", 60)
            assert cached(FIRST, "/kept") == kept, "the cache did not survive the restart, so this check would prove nothing"
            assert cached(FIRST, "/restart") != old
            print("3. after a cell restart the purged URL stayed purged and the cached URL stayed cached")

            # 4. The forging hub is first in the list; nothing it sent was applied.
            log = logs(AGENT)
            assert "purge batch signature mismatch" in log, log[-2000:]
            position = int(scalar(f"SELECT purge_log_applied_sequence FROM edges WHERE id = '{pop_id}'"))
            assert position == int(scalar("SELECT max(sequence) FROM cache_purges")), position
            print("4. the forged batch was refused and the purges arrived through the next source")

            # 5. Purges made while the agent is down are applied when it returns.
            old = cached(SECOND, "/down")
            sh("docker", "stop", AGENT)
            result = purge("second.e2e.test", [[url(SECOND, "/down")]])[0]
            assert cached(SECOND, "/down") == old and status(result["sequence"]) == "running"
            sh("docker", "start", AGENT)
            wait(lambda: status(result["sequence"]) == "succeeded", "the restarted agent to apply the purge", 60)
            assert cached(SECOND, "/down") != old
            print("5. a purge made while the agent was stopped was applied after it started")

            # 7. A burst. Runs before the switch is turned off.
            count = min(BURST // 2, 900)
            warm, first_warm = (json.loads(sh("docker", "run", "--rm", "--network", f"container:{CELL}", base.PYTHON, "python", "-c", WARM, host, str(count), timeout=600).stdout)
                                for host in (SECOND, FIRST))
            sample = list(range(0, count, max(1, count // 100)))
            watcher = f"cdnf-e2e-purge-watch-{RUN}"
            containers.append(watcher)
            sh("docker", "run", "-d", "--name", watcher, "--network", f"container:{CELL}", base.PYTHON, "python", "-c", WATCH, SECOND, json.dumps(sample))
            wait(lambda: sh("docker", "exec", watcher, "test", "-f", "/tmp/warm", check=False).returncode == 0, "the watcher to be ready", 120)
            warm = json.loads(sh("docker", "run", "--rm", "--network", f"container:{CELL}", base.PYTHON, "python", "-c", WARM, SECOND, str(count), timeout=600).stdout)
            started = time.time()
            accepted = purge("second.e2e.test", [[url(SECOND, f"/burst/{i}")] for i in range(count)])
            rest = purge("first.e2e.test", [[url(FIRST, f"/burst/{i}")] for i in range(count)])
            sh("docker", "wait", watcher, timeout=300)
            seen = json.loads(sh("docker", "logs", watcher).stdout.strip().splitlines()[-1])
            assert len(seen) == len(sample), f"{len(sample) - len(seen)} of {len(sample)} watched URLs were never seen stale"
            delays = sorted(max(0.0, seen[str(i)] - accepted[i]["accepted"]) for i in sample)
            rate = (len(accepted) - 1) / max(0.001, accepted[-1]["accepted"] - accepted[0]["accepted"])
            wait(lambda: status(rest[-1]["sequence"]) == "succeeded", "the burst to settle", 120)
            survivors = sum(int(sh("docker", "run", "--rm", "--network", f"container:{CELL}", base.PYTHON, "python", "-c", SURVIVORS, host, json.dumps(serials), timeout=600).stdout)
                            for host, serials in ((SECOND, warm), (FIRST, first_warm)))
            assert survivors == 0, f"{survivors} purged objects were served again"
            p95 = delays[int(len(delays) * 0.95) - 1]
            print(f"7. measured on this host: {len(accepted) + len(rest)} URL purges in {time.time() - started:.0f} s, accepted at {rate:.0f}/s; "
                  f"accepted-to-stale over {len(sample)} watched URLs p50 {delays[len(delays) // 2]:.2f} s, p95 {p95:.2f} s, max {delays[-1]:.2f} s; 0 purged objects served afterwards")

            # 6. With the switch off the host goes back to tasks and nothing returns.
            old = cached(FIRST, "/task")
            gone = cached(FIRST, "/logged")
            result = purge("first.e2e.test", [[url(FIRST, "/logged")]])[0]
            wait(lambda: status(result["sequence"]) == "succeeded", "the last logged purge", 30)
            start_agent(False)
            wait(lambda: scalar(f"SELECT purge_log_applied_sequence IS NULL FROM edges WHERE id = '{pop_id}'") == "t", "the host to leave the log", 60)
            result = purge("first.e2e.test", [[url(FIRST, "/task")]])[0]
            assert not result["logged"] and tasks() == 1, (result, tasks())
            wait(lambda: status(result["sequence"]) == "succeeded", "the task purge", 60)
            assert cached(FIRST, "/task") != old and cached(FIRST, "/logged") != gone
            print("6. with the switch off the host got a task, and the purges made on the log stayed in force")
            print("edge_purge_log=passed")
        except Exception:
            print("\n".join(line[:400] for line in logs(CELL).splitlines() if "[error]" in line or " 503 " in line or "[warn]" in line)[-3000:], flush=True)
            for container in (AGENT, HUB, CELL, NGINX):
                print(f"--- {container}\n{logs(container)[-3000:]}", flush=True)
            raise
        finally:
            for container in reversed(containers):
                sh("docker", "rm", "-f", container, check=False)
            sh("docker", "network", "rm", NETWORK, check=False)
            # Files the containers wrote belong to their users.
            sh("docker", "run", "--rm", "-v", f"{work}:/work", base.ALPINE, "sh", "-c", "rm -rf /work/* /work/.[!.]*", check=False)


if __name__ == "__main__":
    main()
