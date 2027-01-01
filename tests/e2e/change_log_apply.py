#!/usr/bin/env python3
"""The edge agent applies the signed change log into the runtime store that a real OpenResty cell serves from.

Brings up PostgreSQL, the real control plane (the control image behind the real edge-control nginx with mutual TLS), one
regional hub, an origin that answers over IPv4 and IPv6, the real edge-agent image with the store filled from the log
(EDGE_STORE_FROM_CHANGE_LOG=true), and the real edge-runtime image as one cell, on one disposable internal network with
generated keys. The checks:

1. a set of varied domains (IPv4 and IPv6 origins, a block rule, redirect and cache rules, a custom certificate, several
   hostnames) is delivered, applied from the log, and served by the cell;
2. after the activations settle, the comparison of the log-built records with the artifact-built records reports no
   difference for any domain;
3. a domain change travels through the log and is served;
4. a platform defaults change, one log entry that no artifact carries, reaches every hosted domain, and the agent applied
   it in one segment;
5. a domain whose proxied records are removed is removed from the store by a tombstone;
6. a segment altered on the hub is refused by the agent, the agent falls back to the control region, and the cell keeps
   serving throughout;
7. with placement published, the host computes the cells the control plane planned; a changed domain and a new domain
   whose artifacts were deleted are served from the log alone and deployed by the sequence the host serves;
8. entries that fail validation keep their previous records, are reported, and do not stop the log;
9. with full snapshots and retention on, a hub and a host with empty stores start from the snapshot, because the
   first segments were removed, and serve every domain;
10. the applied sequence reaches the control plane.

Needs the control image (CDNF_CORE_IMAGE) with its vendor volume (CDNF_CORE_VENDOR_VOLUME), the pinned images of
compose.prod.yml, and the agent and cell images built from this checkout (CDNF_AGENT_IMAGE, CDNF_RUNTIME_IMAGE).
Nothing is persisted.
"""

import base64
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
CORE_IMAGE = os.environ.get("CDNF_CORE_IMAGE", "cdnfoundry-dev-core:latest")
VENDOR_VOLUME = os.environ.get("CDNF_CORE_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
AGENT_IMAGE = os.environ.get("CDNF_AGENT_IMAGE", "cdnfoundry/edge-agent:perf3")
RUNTIME_IMAGE = os.environ.get("CDNF_RUNTIME_IMAGE", "cdnfoundry/edge-runtime:perf3")
ALPINE = "alpine:latest"
PYTHON = "python:3.13-alpine"
RUN = secrets.token_hex(4)
NETWORK = f"cdnf-e2e-apply-{RUN}"
DATABASE, FPM, NGINX, ORIGIN, CELL = (f"cdnf-e2e-apply-{name}-{RUN}" for name in ("db", "fpm", "nginx", "origin", "cell"))
DB_PASSWORD = secrets.token_hex(12)
APP_KEY = "base64:" + base64.b64encode(os.urandom(32)).decode()
SIGNING_KEY = secrets.token_hex(32)
PROXY_SECRET = secrets.token_hex(24)
STATUS_TOKEN = secrets.token_hex(8)
SHADOW_GRACE_SECONDS = 30


def sh(*arguments: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(arguments[:7])} failed\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    return result


def pinned(service: str) -> str:
    compose = (ROOT / "compose.prod.yml").read_text(encoding="utf-8")
    match = re.search(rf"^  {re.escape(service)}:\n(?:(?!^  \S).*\n)*?    image: (\S+)\n", compose, re.MULTILINE)
    assert match, f"no image for {service}"
    return match.group(1)


def wait(check, what: str, seconds: int = 90) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if check():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


ORIGIN_SERVER = r'''
import http.server, socket, socketserver
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = ("origin-ok host=%s path=%s via=%s\n" % (self.headers.get("Host"), self.path, self.client_address[0])).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args): pass
class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True
Server(("::", 80), Handler).serve_forever()
'''

REQUESTS = r'''
import http.client, json, sys
address, port = sys.argv[1], int(sys.argv[2])
out = []
for item in json.loads(sys.argv[3]):
    host, path = item
    connection = http.client.HTTPConnection(address, port, timeout=10)
    try:
        connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        body = response.read().decode("utf-8", "replace")
        out.append({"status": response.status, "headers": {k.lower(): v for k, v in response.getheaders()}, "body": body[:200]})
    except Exception as error:
        out.append({"status": "error", "error": str(error)})
    finally:
        connection.close()
print(json.dumps(out))
'''

HANDSHAKE = r'''
import hashlib, socket, ssl, sys
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); context.check_hostname = False; context.verify_mode = ssl.CERT_NONE
with socket.create_connection((sys.argv[1], 8443), timeout=5) as raw:
    with context.wrap_socket(raw, server_hostname=sys.argv[2]) as tls:
        print(hashlib.sha256(tls.getpeercert(True)).hexdigest())
'''

# One script creates the domains of a spec and compiles each, exactly as the control plane's job does.
DOMAINS = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Jobs\ReconcileEdgeDomain;
use App\Jobs\PublishChangeLogSegments;
use App\Models\Domain;
use App\Support\RequestRuleData;
$spec = json_decode(file_get_contents($argv[1]), true, flags: JSON_THROW_ON_ERROR);
foreach ($spec as $item) {
    $domain = Domain::query()->where('name', $item['name'])->first();
    if ($domain === null) {
        $domain = Domain::query()->create(['name' => $item['name'], 'display_name' => $item['name'], 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now(), 'waf_profile' => 'off']);
    } else {
    }
    foreach ($item['records'] ?? [] as $name) {
        $domain->dnsRecords()->updateOrCreate(['name' => $name, 'type' => 'A'], ['content' => '8.8.8.8', 'content_hash' => hash('sha256', $name), 'mode' => 'proxied', 'ttl' => 60,
            'origin' => ['host' => $item['origin'], 'port' => 80, 'scheme' => 'http', 'host_header' => $name, 'sni' => null, 'verify_tls' => false, 'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => null]]);
    }
    foreach ($item['block'] ?? [] as $path) {
        $domain->securityRules()->firstOrCreate(['fingerprint' => 'block-'.$path], ['name' => 'Block '.$path, 'action' => 'block', 'priority' => 50, 'conditions' => [['field' => 'path', 'operator' => 'equals', 'value' => $path]]]);
    }
    if (isset($item['redirect'])) {
        $domain->requestRules()->create(RequestRuleData::validate(['type' => 'redirect', 'priority' => 10, 'conditions' => [['field' => 'path', 'operator' => 'equals', 'value' => $item['redirect']]], 'action' => ['target' => 'url', 'url' => '/moved', 'status_code' => 301, 'preserve_query' => false]]));
    }
    if (isset($item['cache_bypass'])) {
        $domain->requestRules()->create(RequestRuleData::validate(['type' => 'cache', 'priority' => 20, 'conditions' => [['field' => 'path', 'operator' => 'starts_with', 'value' => $item['cache_bypass']]], 'action' => ['mode' => 'bypass']]));
    }
    if (isset($item['cache_settings'])) {
        $domain->update(['cache_settings' => $item['cache_settings']]);
    }
    if (isset($item['certificate'])) {
        $certificate = $domain->tlsCertificates()->create(['kind' => 'custom', 'status' => 'active', 'certificate_pem' => file_get_contents($item['certificate']['certificate']), 'chain_pem' => '',
            'private_key_ciphertext' => file_get_contents($item['certificate']['key']), 'names' => $item['records'], 'fingerprint_sha256' => str_repeat('a', 64), 'not_before' => now()->subDay(), 'expires_at' => now()->addMonth()]);
        $domain->update(['tls_mode' => 'custom', 'active_tls_certificate_id' => $certificate->id]);
    }
    // A reconcile that finds the revision moved returns and the queue dispatches it again.
    foreach (range(1, ($item['unproxy'] ?? false) ? 3 : 1) as $_) {
        (new ReconcileEdgeDomain($domain->id))->handle();
    }
}
(new PublishChangeLogSegments)->handle();
echo 'compiled';
"""

SETTINGS = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Models\SystemSetting;
// A direct write, not the settings screen: nothing here reconciles any domain, so only the log can carry the change.
$row = SystemSetting::query()->findOrFail($argv[1]);
$row->update(['values' => [...$row->values, ...json_decode($argv[2], true, flags: JSON_THROW_ON_ERROR)], 'revision' => $row->revision + 1]);
echo 'set';
"""

PLACEMENT = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Jobs\PublishChangeLogSegments;
use App\Jobs\ReconcileAllEdgeDomains;
use App\Models\Operation;
$operation = Operation::query()->create(['type' => 'edge.global_reconcile', 'status' => 'pending', 'input' => []]);
(new ReconcileAllEdgeDomains($operation->id))->handle();
(new PublishChangeLogSegments)->handle();
echo 'reconciled';
"""

APPEND = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Actions\AppendChangeLogEntries;
use App\Jobs\PublishChangeLogSegments;
use Illuminate\Support\Facades\DB;
$entries = json_decode(file_get_contents($argv[1]), true, flags: JSON_THROW_ON_ERROR);
DB::transaction(fn () => AppendChangeLogEntries::execute($entries));
(new PublishChangeLogSegments)->handle();
echo 'appended';
"""


def certificate(work: pathlib.Path, name: str, names: list[str]) -> dict[str, str]:
    key, crt = work / f"{name}.key", work / f"{name}.crt"
    sh("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", f"/CN={names[0]}",
       "-addext", "subjectAltName=" + ",".join(f"DNS:{value}" for value in names), "-keyout", str(key), "-out", str(crt))
    key.chmod(0o644)
    return {"certificate": f"/work/{name}.crt", "key": f"/work/{name}.key", "fingerprint": hashlib.sha256(base64.b64decode("".join(
        re.search(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", crt.read_text(), re.S).group(1).split()))).hexdigest()}


def main() -> None:
    environment = {
        "APP_ENV": "local", "APP_DEBUG": "false", "APP_KEY": APP_KEY, "APP_URL": "https://edge-control:8443", "DB_CONNECTION": "pgsql", "DB_HOST": DATABASE,
        "DB_PORT": "5432", "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": DB_PASSWORD, "CACHE_STORE": "array", "SESSION_DRIVER": "array",
        "QUEUE_CONNECTION": "sync", "LOG_CHANNEL": "stderr", "EDGE_ARTIFACT_SIGNING_KEY": SIGNING_KEY,
        "EDGE_IDENTITY_CA_CERTIFICATE": "/work/ca.crt", "EDGE_IDENTITY_CA_PRIVATE_KEY": "/work/ca.key", "EDGE_PROXY_SECRET_FILE": "/work/edge-proxy-secret.conf",
        "OBJECT_STORE_ENABLED": "false",
    }
    flags = [item for key, value in environment.items() for item in ("-e", f"{key}={value}")]

    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-apply-") as name:
        work = pathlib.Path(name)
        work.chmod(0o755)
        for directory in ("state", "runtime", "store", "hub-cache", "hub-state"):
            (work / directory).mkdir()
            (work / directory).chmod(0o777)

        def core(*arguments: str, entrypoint: str = "php", detach: bool = False, extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
            command = ["docker", "run", "--rm" if not detach else "-d", "--network", NETWORK, *flags, "-v", f"{ROOT / 'core'}:/app",
                       "--mount", f"type=volume,src={VENDOR_VOLUME},dst=/app/vendor,readonly", "-v", f"{work}:/work:ro", "--tmpfs", "/app/storage:mode=1777",
                       "--tmpfs", "/app/bootstrap/cache:mode=1777", "--tmpfs", "/tmp:mode=1777", *extra, "--entrypoint", entrypoint, CORE_IMAGE, *arguments]
            return sh(*command)

        def scalar(query: str) -> str:
            return sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", query).stdout.strip()

        def write_php(file: str, body: str) -> None:
            (work / file).write_text(body)

        def create(spec: list[dict]) -> None:
            (work / "spec.json").write_text(json.dumps(spec))
            core("/work/domains.php", "/work/spec.json")

        def head() -> int:
            return int(scalar("SELECT coalesce(max(last_sequence), 0) FROM change_log_segments WHERE published_at IS NOT NULL"))

        def agent_row(column: str) -> str:
            return scalar(f"SELECT coalesce(({column})::text, '') FROM edges WHERE kind = 'pop' ORDER BY created_at LIMIT 1")

        def applied() -> int:
            return int(agent_row("change_log_applied_sequence") or 0)

        def shadow() -> dict:
            return json.loads(agent_row("capacity->'change_log_shadow'") or "{}")

        def logs(container: str) -> str:
            result = sh("docker", "logs", container, check=False)
            return result.stdout + result.stderr

        def client(address: str, port: int, items: list[tuple[str, str]]) -> list[dict]:
            return json.loads(sh("docker", "run", "--rm", "--network", f"container:{CELL}", PYTHON, "python", "-c", REQUESTS, address, str(port), json.dumps(items)).stdout)

        def serve(host: str, path: str = "/", address: str = "127.0.0.1") -> dict:
            return client(address, 8080, [(host, path)])[0]

        # PKI and the proxy secret, as in the hub qualification.
        for command in (
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=E2E Edge Identity CA", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(work / "ca.key"), "-out", str(work / "ca.crt")],
            ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=edge-control", "-addext", "subjectAltName=DNS:edge-control", "-keyout", str(work / "server.key"), "-out", str(work / "server.csr")],
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", "/CN=bootstrap", "-keyout", str(work / "bootstrap.key"), "-out", str(work / "bootstrap.crt")],
        ):
            sh(*command)
        sh("openssl", "x509", "-req", "-in", str(work / "server.csr"), "-CA", str(work / "ca.crt"), "-CAkey", str(work / "ca.key"), "-set_serial", "100", "-days", "1",
           "-copy_extensions", "copy", "-out", str(work / "server.crt"))
        (work / "edge-proxy-secret.conf").write_text(f'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "{PROXY_SECRET}";\n')
        for path in work.glob("*.key"):
            path.chmod(0o644)
        write_php("domains.php", DOMAINS)
        write_php("settings.php", SETTINGS)
        write_php("append.php", APPEND)
        write_php("placement.php", PLACEMENT)
        secure = certificate(work, "secure", ["secure.e2e.test", "www.secure.e2e.test"])

        # A disposable network with both address families; another run's subnet may be taken, so try a few.
        for attempt in range(30):
            shade = secrets.randbelow(150) + 100
            subnet4, subnet6 = f"10.213.{shade}.0/24", f"fd00:cd0f:e2e0:{shade:x}::/64"
            if sh("docker", "network", "create", "--internal", "--ipv6", "--subnet", subnet4, "--subnet", subnet6, NETWORK, check=False).returncode == 0:
                break
        else:
            raise AssertionError("no free subnet for the disposable network")
        containers: list[str] = []
        try:
            sh("docker", "run", "-d", "--name", DATABASE, "--network", NETWORK, "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf", "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}", pinned("control-db"))
            wait(lambda: sh("docker", "exec", DATABASE, "pg_isready", "-U", "cdnf", "-d", "cdnf", check=False).returncode == 0, "PostgreSQL")
            time.sleep(3)
            core("/app/artisan", "migrate", "--force")
            core("-F", entrypoint="php-fpm", detach=True, extra=("--name", FPM, "--network-alias", "core-fpm", "--user", "root"))
            containers.append(FPM)
            sh("docker", "run", "-d", "--name", NGINX, "--network", NETWORK, "--network-alias", "edge-control", "-v", f"{ROOT / 'core'}:/app:ro",
               "-v", f"{ROOT / 'docker/nginx/edge-control.conf'}:/etc/nginx/conf.d/edge-control.conf:ro", "-v", f"{work / 'server.crt'}:/run/secrets/edge-control-server.crt:ro",
               "-v", f"{work / 'server.key'}:/run/secrets/edge-control-server.key:ro", "-v", f"{work / 'ca.crt'}:/run/secrets/edge-identity-ca.crt:ro",
               "-v", f"{work / 'edge-proxy-secret.conf'}:/run/secrets/edge-proxy-secret.conf:ro", "nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8")
            containers.append(NGINX)
            wait(lambda: sh("docker", "exec", NGINX, "wget", "-q", "-O", "/dev/null", "--no-check-certificate", "https://127.0.0.1:8443/healthz", check=False).returncode == 0, "the control plane TLS listener")

            # An origin that answers on both address families, allowed as a private origin network.
            sh("docker", "run", "-d", "--name", ORIGIN, "--network", NETWORK, PYTHON, "python", "-c", ORIGIN_SERVER)
            containers.append(ORIGIN)
            inspected = json.loads(sh("docker", "inspect", ORIGIN).stdout)[0]["NetworkSettings"]["Networks"][NETWORK]
            origin4, origin6 = inspected["IPAddress"], inspected["GlobalIPv6Address"]
            assert origin4 and origin6, inspected
            core("/work/settings.php", "origin_safety", json.dumps({"private_origin_allowlist": [subnet4, subnet6]}))

            def enrol(label: str, hub: bool) -> tuple[str, str]:
                data = json.loads(core("/app/artisan", "cdnf:edges:enroll", label, "--country=DE", "--continent=EU", *(["--hub"] if hub else ["--ipv4=1.1.1.1", "--ipv6=2606:4700:4700::1111"])).stdout.strip().splitlines()[-1])
                return data["edge_id"], data["bootstrap_token"]

            base_env = {"EDGE_CONTROL_URL": "https://edge-control:8443", "EDGE_CONTROL_CA_CERTIFICATE": "/work/ca.crt", "EDGE_IDENTITY_CA_CERTIFICATE": "/work/ca.crt"}

            def start_hub() -> str:
                container = f"cdnf-e2e-apply-hub-{RUN}"
                sh("docker", "rm", "-f", container, check=False)
                env = {**base_env, "EDGE_ID": hub_id, "EDGE_BOOTSTRAP_TOKEN": hub_token, "EDGE_STATE_DIR": "/state", "EDGE_RUNTIME_DIR": "/runtime", "EDGE_HUB_CACHE_DIR": "/hubcache", "EDGE_HUB_LISTEN": ":8443"}
                sh("docker", "run", "-d", "--name", container, "--network", NETWORK, "--network-alias", "hub-a", "--user", "10101:10101", *[i for k, v in env.items() for i in ("-e", f"{k}={v}")],
                   "-v", f"{work}:/work:ro", "-v", f"{work / 'hub-state'}:/state", "-v", f"{work / 'hub-cache'}:/hubcache", "--tmpfs", "/runtime:uid=10101", AGENT_IMAGE, "--hub")
                return container

            hub_id, hub_token = enrol("hub-a", True)
            hub = start_hub()
            containers.append(hub)
            pop_id, pop_token = enrol("pop-1", False)
            cells = scalar(f"SELECT string_agg(c.name || '=' || coalesce(p.name, ''), ',' ORDER BY c.name) FROM edge_cells c LEFT JOIN edge_pools p ON p.id = c.edge_pool_id WHERE c.edge_id = '{pop_id}'")
            assignments = {pair.split("=")[0]: pair.split("=")[1] for pair in cells.split(",")}
            # Like a production PoP, one cell serves the shared pool; the other slots stay unassigned.
            serving = "cell-01"
            assert assignments[serving] == "shared-default", assignments
            scalar(f"UPDATE edge_cells SET edge_pool_id = NULL WHERE edge_id = '{pop_id}' AND name <> '{serving}' RETURNING 1")

            # The set of varied domains: every kind of content the records and the shared objects can carry.
            names = ["plain", "v6", "rules", "secure", "cached", "multi"]
            create([
                {"name": "plain.e2e.test", "origin": origin4, "records": ["www.plain.e2e.test"]},
                {"name": "v6.e2e.test", "origin": origin6, "records": ["www.v6.e2e.test"]},
                {"name": "rules.e2e.test", "origin": origin4, "records": ["www.rules.e2e.test"], "block": ["/blocked"], "redirect": "/old", "cache_bypass": "/live"},
                {"name": "secure.e2e.test", "origin": origin4, "records": ["secure.e2e.test", "www.secure.e2e.test"], "certificate": secure},
                {"name": "cached.e2e.test", "origin": origin4, "records": ["www.cached.e2e.test"], "cache_settings": {"edge_ttl_seconds": 120, "query_policy": "ignore_all"}},
                {"name": "multi.e2e.test", "origin": origin6, "records": ["a.multi.e2e.test", "b.multi.e2e.test", "c.multi.e2e.test"]},
            ])
            hosts = {"plain": "www.plain.e2e.test", "v6": "www.v6.e2e.test", "rules": "www.rules.e2e.test", "secure": "www.secure.e2e.test", "cached": "www.cached.e2e.test", "multi": "b.multi.e2e.test"}
            first_head = head()
            assert first_head > 0 and scalar("SELECT count(*) FROM change_log WHERE kind = 'domain'") == "6"
            records = json.loads(scalar("SELECT body FROM change_log_objects WHERE digest = (SELECT digest FROM change_log WHERE kind = 'domain' AND key = 'secure.e2e.test')"))
            assert all(isinstance(value, str) for value in records["tls"]["certificates"]), records["tls"]

            agent = f"cdnf-e2e-apply-agent-{RUN}"

            def start_agent() -> None:
                sh("docker", "rm", "-f", agent, check=False)
                env = {**base_env, "EDGE_ID": pop_id, "EDGE_BOOTSTRAP_TOKEN": pop_token, "EDGE_STATE_DIR": "/state", "EDGE_RUNTIME_DIR": "/runtime", "EDGE_STORE_DIR": "/store",
                       "EDGE_RUNTIME_STORE": "true", "EDGE_STORE_FROM_CHANGE_LOG": "true", "EDGE_HUBS": f"{hub_id}=https://hub-a:8443", "EDGE_STATUS_TOKEN": STATUS_TOKEN,
                       "EDGE_CELL_ASSIGNMENTS": json.dumps({serving: "shared-default"}), "EDGE_CELL_STATUS_URLS": f"http://{CELL}:9080/passive-failures"}
                sh("docker", "run", "-d", "--name", agent, "--network", NETWORK, "--user", "10101:10101", *[i for k, v in env.items() for i in ("-e", f"{k}={v}")],
                   "-v", f"{work}:/work:ro", "-v", f"{work / 'state'}:/state", "-v", f"{work / 'runtime'}:/runtime", "-v", f"{work / 'store'}:/store", AGENT_IMAGE)

            start_agent()
            containers.append(agent)
            sh("docker", "run", "-d", "--name", CELL, "--network", NETWORK, "--network-alias", CELL, "--tmpfs", "/var/cache/nginx:rw,size=64m", "--tmpfs", "/var/lib/nginx/tmp:rw,size=32m",
               "-e", f"EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/current/{serving}.json", "-e", f"EDGE_CELL_NAME={serving}", "-e", f"EDGE_STATUS_TOKEN={STATUS_TOKEN}",
               "-v", f"{work / 'runtime'}:/var/lib/cdnfoundry/runtime:ro", "-v", f"{work / 'store'}:/var/lib/cdnfoundry/store",
               "-v", f"{work / 'bootstrap.crt'}:/run/edge/tls.crt:ro", "-v", f"{work / 'bootstrap.key'}:/run/edge/tls.key:ro", RUNTIME_IMAGE)
            containers.append(CELL)
            wait(lambda: applied() >= first_head and int(agent_row("active_sequence") or 0) > 0, "the agent to apply the log and activate the artifacts", 180)

            def serves(host: str, address: str = "127.0.0.1", path: str = "/") -> bool:
                try:
                    return serve(host, path, address)["status"] == 200
                except Exception:
                    return False

            for label, host in hosts.items():
                wait(lambda host=host: serves(host), f"the cell to serve {host}", 90)

            # 1. Every kind of domain is served, over both address families, from what the log carried.
            for label, host in hosts.items():
                for address in ("127.0.0.1", "::1"):
                    answer = serve(host, "/", address)
                    assert answer["status"] == 200 and f"host={host}" in answer["body"], (label, address, answer)
                    assert "cdnf-ray" in answer["headers"], answer["headers"]
            assert serve(hosts["rules"], "/blocked")["status"] == 403
            moved = serve(hosts["rules"], "/old")
            assert moved["status"] == 301 and moved["headers"]["location"] == "/moved", moved
            assert serve("unknown.e2e.test")["status"] == 421
            handshake = sh("docker", "run", "--rm", "--network", f"container:{CELL}", PYTHON, "python", "-c", HANDSHAKE, "127.0.0.1", "www.secure.e2e.test").stdout.strip()
            assert handshake == secure["fingerprint"], "the cell must present the custom certificate the log carried"
            position = applied()
            assert position == head() and int(agent_row("change_log_verified_sequence")) == position
            print(f"1. {len(hosts)} varied domains served over IPv4 and IPv6; applied sequence {position}")

            # 2. The comparison finds no difference once the activations settle.
            time.sleep(SHADOW_GRACE_SECONDS + 8)
            report = shadow()
            assert report["compared"] == 6 and report["differences"] == 0 and report["invalid"] == 0 and report["missing"] == 0, report
            assert report["equal"] + report["artifact_ahead"] + report["log_ahead"] == 6, report
            assert report["equal"] == 6, report
            print(f"2. shadow comparison after {SHADOW_GRACE_SECONDS} s: {report}")

            # 3. A domain change travels through the log.
            before = head()
            started = time.time()
            create([{"name": "plain.e2e.test", "block": ["/secret"]}])
            wait(lambda: serve(hosts["plain"], "/secret")["status"] == 403, "the new block rule to be served", 90)
            print(f"3. a domain change was served {time.time() - started:.1f} s after the commit; sequence {before} to {head()}")
            assert scalar(f"SELECT count(*) FROM change_log WHERE sequence > {before}") == "1", "a change of one domain is one entry"
            wait(lambda: applied() == head(), "the applied sequence to reach the head")

            # 4. A platform default change is one entry that reaches every domain, with no artifact for any of them.
            artifacts = scalar("SELECT count(*) FROM edge_artifacts")
            before = head()
            core("/work/settings.php", "public_headers", json.dumps({"prefix": "edge-"}))
            create([{"name": "plain.e2e.test"}])
            entries = scalar(f"SELECT string_agg(kind, ',') FROM change_log WHERE sequence > {before}")
            assert entries == "platform_defaults", entries
            assert int(scalar("SELECT count(*) FROM edge_artifacts")) == int(artifacts) + 1, "only the recompiled domain gets an artifact"
            started = time.time()
            for label, host in hosts.items():
                wait(lambda host=host: "edge-ray" in serve(host)["headers"], f"{host} to follow the platform default", 120)
            assert all("cdnf-ray" not in serve(host)["headers"] for host in hosts.values())
            print(f"4. one platform_defaults entry reached all {len(hosts)} domains {time.time() - started:.1f} s after the commit; artifacts delivered: 1")
            wait(lambda: shadow().get("log_ahead", 0) >= len(hosts) - 1, "the comparison to see the log ahead of the artifacts", 60)
            ahead = shadow()
            assert ahead["differences"] == 0, ahead
            create([{"name": value + ".e2e.test"} for value in names if value != "plain"])
            wait(lambda: shadow().get("equal") == 6 and shadow().get("log_ahead") == 0, "the artifacts to catch up with the log", 120)
            print(f"   with the artifacts delivered afterwards: {shadow()}")

            # 5. Removing the proxied records tombstones the domain.
            sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-v", "ON_ERROR_STOP=1", "-c",
               "UPDATE dns_records SET mode = 'dns_only', origin = NULL WHERE domain_id = (SELECT id FROM domains WHERE name = 'multi.e2e.test')")
            create([{"name": "multi.e2e.test", "unproxy": True}])
            wait(lambda: serve(hosts["multi"])["status"] == 421, "the removed domain to stop being served", 90)
            assert scalar("SELECT count(*) FROM change_log WHERE kind = 'domain' AND tombstone") == "1"
            assert serve(hosts["plain"])["status"] == 200
            wait(lambda: applied() == head(), "the tombstone to be applied")
            print("5. a tombstone removed the domain from the store; the others kept serving")

            # 6. A segment altered on the hub is refused; the agent falls back to the control region; serving never stops.
            statuses: list[object] = []
            stop = threading.Event()

            def traffic() -> None:
                while not stop.is_set():
                    try:
                        statuses.append(serve(hosts["v6"])["status"])
                    except Exception as error:  # a failed probe is a failed check
                        statuses.append(str(error))
                    time.sleep(0.25)

            watcher = threading.Thread(target=traffic)
            watcher.start()
            try:
                sh("docker", "stop", agent)
                before = head()
                create([{"name": "rules.e2e.test", "block": ["/tampered"]}])
                after = head()
                hub_verified = lambda: int(scalar(f"SELECT coalesce(change_log_verified_sequence, 0) FROM edges WHERE id = '{hub_id}'") or 0)
                wait(lambda: hub_verified() >= after, "the hub to verify and cache the new segment", 90)
                sh("docker", "stop", hub)
                cached = sorted((work / "hub-cache" / "cache" / "segments").glob("*.json"))[-1]
                body = cached.read_bytes()
                assert b'"kind":"domain"' in body and int(cached.stem) > before - 1, cached
                cached.write_bytes(body.replace(b'"kind":"domain"', b'"kind":"doma1n"', 1))
                sh("docker", "start", hub)
                wait(lambda: logs(hub).count("hub_started") >= 2, "the hub to listen again", 60)
                time.sleep(2)
                sh("docker", "start", agent)
                wait(lambda: serve(hosts["rules"], "/tampered")["status"] == 403, "the honest segment to be applied from the control region", 120)
                # The artifacts can deliver the rule before the agent reads the log, so the refusal is waited for by itself.
                wait(lambda: "change_log_segment_refused" in logs(agent), "the altered segment to be refused", 60)
                wait(lambda: applied() == head(), "the applied sequence to reach the head", 60)
                log = logs(agent)
                refusals = [line for line in log.splitlines() if "change_log_segment_refused" in line]
                assert refusals, "no refusal logged: " + "\n".join(line[:300] for line in log.splitlines() if "change_log" in line)[-2500:]
                assert "change_log_segment_applied" in log, log[-1500:]
            finally:
                stop.set()
                watcher.join()
            assert statuses and all(status == 200 for status in statuses), sorted(set(map(str, statuses)))
            print(f"6. the altered segment was refused, the control region delivered it, and {len(statuses)} requests during it all answered 200")

            # 7. The host computes placement from the log, and a revision is deployed by the sequence it serves.
            core("/work/settings.php", "edge_runtime", json.dumps({"publish_placement": True, "acknowledge_by_sequence": True}))
            core("/work/placement.php")
            served = lambda: int(agent_row("change_log_served_sequence") or 0)
            wait(lambda: served() == head(), "the host to serve the whole log", 90)
            report = shadow()
            assert report["refused"] == [] and report["refused_more"] is False and report["differences"] == 0, report
            assert report["compared"] == 5 and report["equal"] == 5, f"the computed cells must be the planned ones: {report}"
            sh("docker", "stop", agent)
            create([{"name": "plain.e2e.test", "block": ["/by-sequence"]}, {"name": "logonly.e2e.test", "origin": origin4, "records": ["www.logonly.e2e.test"]}])
            # Neither revision can arrive as an artifact, so only the log can deliver and acknowledge them.
            deleted = scalar("WITH gone AS (DELETE FROM edge_artifacts a USING domains d WHERE d.id = a.domain_id AND a.revision = d.revision AND d.name IN ('plain.e2e.test', 'logonly.e2e.test') RETURNING 1) SELECT count(*) FROM gone")
            assert deleted == "2", deleted
            state = lambda name: scalar(f"SELECT p.state || ' ' || (d.active_edge_revision IS NOT DISTINCT FROM d.revision) FROM domains d JOIN domain_edge_placements p ON p.domain_id = d.id WHERE d.name = '{name}'")
            assert state("plain.e2e.test") == "deploying false", state("plain.e2e.test")
            started = time.time()
            sh("docker", "start", agent)
            wait(lambda: serve(hosts["plain"], "/by-sequence")["status"] == 403, "the change to be served without its artifact", 90)
            wait(lambda: serves("www.logonly.e2e.test"), "a domain with no artifact to be served from the log", 90)
            for name_ in ("plain.e2e.test", "logonly.e2e.test"):
                wait(lambda name_=name_: state(name_) == "active true", f"{name_} to be deployed by sequence", 60)
            assert shadow()["log_only"] == 1, shadow()
            print(f"7. computed placement equals the plan; two revisions without artifacts were served and deployed by sequence {served()} in {time.time() - started:.1f} s")

            # 8. Entries that fail validation keep their previous records and do not stop the log.
            broken = json.loads(scalar("SELECT body FROM change_log_objects WHERE digest = (SELECT digest FROM change_log WHERE kind = 'domain' AND key = 'plain.e2e.test' ORDER BY sequence DESC LIMIT 1)"))
            broken["hostnames"] = [{"hostname": "www.plain.e2e.test", "type": "A", "ttl": 60, "tls_certificate_id": None, "origin": {"port": 80}}]
            (work / "poison.json").write_text(json.dumps([
                {"kind": "domain", "key": "plain.e2e.test", "body": broken},
                {"kind": "cache_profile", "key": "poisoned", "body": {"name": "poisoned"}},
            ]))
            before = head()
            core("/work/append.php", "/work/poison.json")
            wait(lambda: applied() == head() > before, "the agent to move past the poisoned segment", 90)
            time.sleep(7)
            report = shadow()
            assert report["entries_rejected"] == 2 and "plain.e2e.test" in report["rejection"] + json.dumps(report), report
            assert serve(hosts["plain"])["status"] == 200 and serve(hosts["plain"], "/secret")["status"] == 403, "the previous record keeps serving"
            assert "change_log_entry_rejected" in logs(agent)
            # A later good entry for the same object is applied.
            create([{"name": "plain.e2e.test", "block": ["/after"]}])
            wait(lambda: serve(hosts["plain"], "/after")["status"] == 403, "a good entry to follow the rejected ones", 90)
            print(f"8. two invalid entries were rejected and reported; the log went on: {report['rejection'][:100]}")

            # 9. Full snapshots and retention: a hub and a host whose stores are empty start from the snapshot, because the
            # first segments are gone, and serve every domain without reading them.
            core("/work/settings.php", "change_log", json.dumps({"snapshots_enabled": True, "retention_enabled": True}))
            wait(lambda: applied() == head(), "the host to apply the head before the first snapshot")
            core("/app/artisan", "cdnf:change-log:snapshot", "--force")
            floor = int(scalar("SELECT min(sequence) FROM change_log_snapshots WHERE published_at IS NOT NULL"))
            create([{"name": "v6.e2e.test", "block": ["/after-first"]}])
            wait(lambda: applied() == head() and int(scalar(f"SELECT coalesce(change_log_verified_sequence, 0) FROM edges WHERE id = '{hub_id}'")) == head(), "the host and the hub to read the change")
            core("/app/artisan", "cdnf:change-log:snapshot", "--force")
            assert scalar("SELECT count(*) FROM change_log_snapshots WHERE published_at IS NOT NULL") == "2"
            core("/app/artisan", "cdnf:change-log:prune")
            first_segment = int(scalar("SELECT min(first_sequence) FROM change_log_segments"))
            assert first_segment > floor > 1, (first_segment, floor)
            create([{"name": "rules.e2e.test", "block": ["/after-prune"]}])
            sh("docker", "stop", agent, hub)
            shutil.rmtree(work / "hub-cache" / "cache", ignore_errors=True)
            for stale in (work / "hub-cache" / "hub-index.json", work / "state" / "change-log-position.json"):
                stale.unlink(missing_ok=True)
            shutil.rmtree(work / "state" / "change-log-state")
            started = time.time()
            sh("docker", "start", hub)
            wait(lambda: "hub_snapshot_base" in logs(hub), "the empty hub to start from the snapshot", 90)
            sh("docker", "start", agent)
            wait(lambda: "change_log_snapshot_loaded" in logs(agent) and applied() == head(), "the empty store to be filled from the snapshot", 120)
            wait(lambda: serve(hosts["rules"], "/after-prune")["status"] == 403, "the change after the snapshot to be served", 90)
            for address in ("127.0.0.1", "::1"):
                assert serve(hosts["v6"], "/after-first", address)["status"] == 403
                assert serve(hosts["plain"], "/", address)["status"] == 200
                assert serve("www.logonly.e2e.test", "/", address)["status"] == 200
            print(f"9. retention removed the segments before {first_segment}; an empty hub and host started from the snapshot and caught up {time.time() - started:.1f} s after the hub started")

            # 10. What the control plane knows, and the measured cost.
            wait(lambda: applied() == head(), "the final applied sequence")
            assert int(agent_row("change_log_applied_sequence")) == head()
            times = [int(value) for value in re.findall(r'"apply_milliseconds":(\d+)', logs(agent))]
            memory = sh("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", agent).stdout.strip()
            print(f"10. applied sequence {head()} reported; {len(times)} segments applied, apply time per segment max {max(times)} ms; agent memory {memory}")
            print("e2e change log apply passed")
        except BaseException:
            try:
                print("log:", scalar("SELECT string_agg(sequence || ':' || kind || ':' || key || ':' || tombstone, ' ' ORDER BY sequence) FROM (SELECT * FROM change_log ORDER BY sequence DESC LIMIT 5) t"))
                print("artifacts:", scalar("SELECT string_agg(sequence || ':' || kind || ':' || revision, ' ' ORDER BY sequence) FROM (SELECT a.* FROM edge_artifacts a JOIN domains d ON d.id = a.domain_id WHERE d.name = 'multi.e2e.test' ORDER BY sequence DESC LIMIT 5) t"))
                print("domain:", scalar("SELECT revision || ' ' || coalesce(active_edge_revision::text,'-') FROM domains WHERE name = 'multi.e2e.test'"), scalar("SELECT string_agg(mode, ',') FROM dns_records r JOIN domains d ON d.id = r.domain_id WHERE d.name = 'multi.e2e.test'"))
                print("cells:", scalar("SELECT count(*) FROM domain_edge_cells"))
            except BaseException as error:
                print("debug failed", error)
            print("agent log tail:", sh("docker", "logs", "--tail", "25", agent, check=False).stderr[-3000:] if "agent" in dir() else "")
            raise
        finally:
            sh("docker", "rm", "-f", *containers, DATABASE, check=False)
            sh("docker", "network", "rm", NETWORK, check=False)
            subprocess.run(["chmod", "-R", "u+rwX", str(work)], check=False)


if __name__ == "__main__":
    main()
