#!/usr/bin/env python3
"""Listed networks and verified crawlers from the platform settings to a refused visitor, over IPv4 and IPv6.

The cell tests of both features write the runtime file themselves. This one runs every part together: PostgreSQL, the control
image behind the real edge-control nginx with mutual TLS, the edge agent image and one cell of the edge-runtime image, on one
disposable internal network. An administrator turns the features on and the domains choose through the API. The control plane
downloads the lists over HTTPS with its own checks, from a server on that network which answers for the providers' names. The checks:

1. the choices and the signed data sets reach the cell: a listed visitor is logged, challenged or refused, a false crawler is
   refused, and nobody else is touched;
2. a listed network that holds an address of the platform or of a known crawler is never acted on;
3. with the control plane away, an agent that starts again keeps both data sets;
4. the platform switches end every action.

The visitors use ordinary public addresses, because the control plane leaves private and documentation networks out of a list.
The network is internal, so nothing leaves the machine. CDNF_RUNTIME_STORE=1 makes the cell read its hostnames from the runtime
store. Images: CDNF_CORE_IMAGE with its vendor volume (CDNF_CORE_VENDOR_VOLUME), CDNF_AGENT_IMAGE and CDNF_RUNTIME_IMAGE.
"""

import ipaddress
import json
import os
import pathlib
import re
import secrets
import subprocess
import tempfile
import time

import change_log_apply as base
import verified_crawlers_cell as crawlers
from change_log_apply import sh, wait

STORE = os.environ.get("CDNF_RUNTIME_STORE") == "1"
PREFIX = f"cdnf-e2e-datasets-{base.RUN}"
NETWORK, DATABASE, FPM, NGINX, ORIGIN, LISTS, AGENT, CELL, CLIENT = (
    f"{PREFIX}-{name}" for name in ("net", "db", "fpm", "nginx", "origin", "lists", "agent", "cell", "client"))
BROWSER = "Browser/1"
DUCK = "DuckDuckBot/1.1; (+http://duckduckgo.com/duckduckbot.html)"
BING = "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"
LIST_HOSTS = ["www.spamhaus.org", "www.bing.com", "search.developer.apple.com", "duckduckgo.com", "openai.com", "www.perplexity.ai"]

LIST_SERVER = r'''
import http.server, pathlib, ssl
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        file = pathlib.Path("/work/lists") / self.headers["Host"] / self.path.lstrip("/")
        found = file.is_file()
        body = file.read_bytes() if found else b"no such list"
        self.send_response(200 if found else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args): pass
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/work/lists.crt", "/work/lists.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", 443), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
'''

# Sends API requests through the whole application as an administrator with a token: routes, policies, validation and jobs.
API = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$kernel = $app->make(Illuminate\Contracts\Http\Kernel::class);
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$user = App\Models\User::query()->firstOrCreate(['email' => 'e2e@example.test'], ['name' => 'E2E', 'password' => Illuminate\Support\Facades\Hash::make(Illuminate\Support\Str::random(40)), 'type' => 'admin']);
$token = $user->createToken('e2e', ['*'])->plainTextToken;
$answers = [];
foreach (json_decode(file_get_contents($argv[1]), true, flags: JSON_THROW_ON_ERROR) as [$method, $path, $body]) {
    $request = Illuminate\Http\Request::create($path, $method, server: ['HTTP_ACCEPT' => 'application/json', 'CONTENT_TYPE' => 'application/json', 'HTTP_AUTHORIZATION' => 'Bearer '.$token], content: json_encode($body));
    $response = $kernel->handle($request);
    $answers[] = [$path, $response->getStatusCode(), json_decode($response->getContent(), true)];
}
echo "\n".json_encode($answers);
"""


def write_lists(work: pathlib.Path, blocks: dict[str, dict[int, ipaddress._BaseNetwork]]) -> None:
    """The files as the providers publish them. The list has the size the control plane asks of a real one."""
    def put(host: str, path: str, body: str) -> None:
        file = work / "lists" / host / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(body)

    others = [str(ipaddress.ip_network((0x2D000000 + index * 512, 24))) for index in range(300)]
    # 1.1.1.0/24 holds the address this PoP is enrolled with, and the crawler block is on DuckDuckGo's own list.
    listed = {4: [str(blocks["listed"][4]), "1.1.1.0/24", str(blocks["crawler"][4]), *others], 6: [str(blocks["listed"][6])]}
    for family in (4, 6):
        rows = [json.dumps({"cidr": cidr, "sblid": "SBL1", "rir": "test"}) for cidr in listed[family]]
        put("www.spamhaus.org", f"drop/drop_v{family}.json", "\n".join([*rows, json.dumps({"type": "metadata", "records": len(rows)})]) + "\n")
    put("duckduckgo.com", "duckduckbot.json", json.dumps({"prefixes": [{"ipv4Prefix": str(blocks["crawler"][4])}]}))
    put("www.bing.com", "toolbox/bingbot.json", json.dumps({"prefixes": [{"ipv4Prefix": "45.128.0.0/24"}, {"ipv6Prefix": str(blocks["crawler"][6])}]}))


def main() -> None:
    environment = {
        "APP_ENV": "local", "APP_DEBUG": "false", "APP_KEY": base.APP_KEY, "APP_URL": "https://edge-control:8443", "DB_CONNECTION": "pgsql",
        "DB_HOST": DATABASE, "DB_PORT": "5432", "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": base.DB_PASSWORD,
        "CACHE_STORE": "array", "SESSION_DRIVER": "array", "QUEUE_CONNECTION": "sync", "LOG_CHANNEL": "stderr",
        "EDGE_ARTIFACT_SIGNING_KEY": base.SIGNING_KEY, "EDGE_IDENTITY_CA_CERTIFICATE": "/work/ca.crt",
        "EDGE_IDENTITY_CA_PRIVATE_KEY": "/work/ca.key", "EDGE_PROXY_SECRET_FILE": "/work/edge-proxy-secret.conf", "OBJECT_STORE_ENABLED": "false",
    }
    flags = [item for key, value in environment.items() for item in ("-e", f"{key}={value}")]
    containers = [DATABASE, FPM, NGINX, ORIGIN, LISTS, AGENT, CELL, CLIENT]

    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-datasets-") as name:
        work = pathlib.Path(name)
        work.chmod(0o755)
        for directory in ("state", "runtime", "store"):
            (work / directory).mkdir()
            (work / directory).chmod(0o777)

        def core(*arguments: str, entrypoint: str = "php", detach: bool = False, extra: tuple[str, ...] = ()) -> str:
            return sh("docker", "run", "-d" if detach else "--rm", "--network", NETWORK, *flags, "-v", f"{base.ROOT / 'core'}:/app",
                      "--mount", f"type=volume,src={base.VENDOR_VOLUME},dst=/app/vendor,readonly", "-v", f"{work}:/work:ro",
                      "--tmpfs", "/app/storage:mode=1777", "--tmpfs", "/app/bootstrap/cache:mode=1777", "--tmpfs", "/tmp:mode=1777",
                      *extra, "--entrypoint", entrypoint, base.CORE_IMAGE,
                      *(("-d", "openssl.cafile=/work/ca.crt", "-d", "curl.cainfo=/work/ca.crt") if entrypoint == "php" else ()), *arguments).stdout

        def scalar(query: str) -> str:
            return sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", query).stdout.strip()

        def api(*requests: tuple[str, str, dict]) -> list:
            (work / "requests.json").write_text(json.dumps(requests))
            answers = json.loads(core("/work/api.php", "/work/requests.json").strip().splitlines()[-1])
            assert all(status in (200, 202) for _, status, _ in answers), answers
            return answers

        def settings(group: str, **values: object) -> tuple[str, str, dict]:
            return ("PATCH", f"/api/admin/system/settings/{group}", {"values": values})

        for command in (
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=E2E Edge Identity CA", "-addext",
             "basicConstraints=critical,CA:TRUE,pathlen:0", "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(work / "ca.key"), "-out", str(work / "ca.crt")],
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", "/CN=bootstrap",
             "-keyout", str(work / "bootstrap.key"), "-out", str(work / "bootstrap.crt")],
        ):
            sh(*command)
        for serial, (label, names) in enumerate({"server": ["edge-control"], "lists": LIST_HOSTS}.items(), start=100):
            sh("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={names[0]}", "-addext", "subjectAltName=" + ",".join(f"DNS:{value}" for value in names),
               "-keyout", str(work / f"{label}.key"), "-out", str(work / f"{label}.csr"))
            sh("openssl", "x509", "-req", "-in", str(work / f"{label}.csr"), "-CA", str(work / "ca.crt"), "-CAkey", str(work / "ca.key"),
               "-set_serial", str(serial), "-days", "1", "-copy_extensions", "copy", "-out", str(work / f"{label}.crt"))
        (work / "edge-proxy-secret.conf").write_text(f'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "{base.PROXY_SECRET}";\n')
        for path in work.glob("*.key"):
            path.chmod(0o644)
        (work / "domains.php").write_text(base.DOMAINS)
        (work / "api.php").write_text(API)

        visitors = None
        try:
            for _ in range(30):
                shade = secrets.randbelow(250) + 1
                prefix4, prefix6 = f"11.217.{shade}", f"2a0e:b107:e2e:{shade:x}"
                if sh("docker", "network", "create", "--internal", "--ipv6", "--subnet", f"{prefix4}.0/24", "--ip-range", f"{prefix4}.0/27",
                      "--subnet", f"{prefix6}::/64", NETWORK, check=False).returncode == 0:
                    break
            else:
                raise AssertionError("no free subnet for the disposable network")
            blocks = {kind: {4: ipaddress.ip_network(f"{prefix4}.{low}/27"), 6: ipaddress.ip_network(f"{prefix6}::{high}/120")}
                      for kind, low, high in (("listed", 64, "4000"), ("crawler", 96, "6000"), ("other", 128, "8000"))}
            write_lists(work, blocks)

            sh("docker", "run", "-d", "--name", DATABASE, "--network", NETWORK, "--memory", "512m", "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf",
               "-e", f"POSTGRES_PASSWORD={base.DB_PASSWORD}", base.pinned("control-db"))
            sh("docker", "run", "-d", "--name", ORIGIN, "--network", NETWORK, "--memory", "128m", base.PYTHON, "python", "-c", base.ORIGIN_SERVER)
            sh("docker", "run", "-d", "--name", LISTS, "--network", NETWORK, "--memory", "128m", *[item for host in LIST_HOSTS for item in ("--network-alias", host)],
               "-v", f"{work}:/work:ro", base.PYTHON, "python", "-c", LIST_SERVER)
            sh("docker", "run", "-d", "--name", CLIENT, "--network", NETWORK, "--memory", "128m", "--cap-add", "NET_ADMIN", base.PYTHON, "sleep", "1800")
            addresses = [f"{block[index]}/{24 if family == 4 else 64}" for kind in blocks.values() for family, block in kind.items() for index in range(1, 13)]
            sh("docker", "exec", CLIENT, "sh", "-c", " && ".join(f"ip addr add {address} dev eth0" for address in addresses))
            wait(lambda: sh("docker", "exec", DATABASE, "psql", "-h", "127.0.0.1", "-U", "cdnf", "-d", "cdnf", "-c", "SELECT 1", check=False).returncode == 0, "PostgreSQL")
            core("/app/artisan", "migrate", "--force")
            core("-F", entrypoint="php-fpm", detach=True, extra=("--name", FPM, "--network-alias", "core-fpm", "--user", "root"))
            sh("docker", "run", "-d", "--name", NGINX, "--network", NETWORK, "--network-alias", "edge-control", "-v", f"{base.ROOT / 'core'}:/app:ro",
               "-v", f"{base.ROOT / 'docker/nginx/edge-control.conf'}:/etc/nginx/conf.d/edge-control.conf:ro",
               *[item for file, target in (("server.crt", "edge-control-server.crt"), ("server.key", "edge-control-server.key"), ("ca.crt", "edge-identity-ca.crt"),
                                           ("edge-proxy-secret.conf", "edge-proxy-secret.conf")) for item in ("-v", f"{work / file}:/run/secrets/{target}:ro")],
               crawlers.NGINX)
            wait(lambda: sh("docker", "exec", NGINX, "wget", "-q", "-O", "/dev/null", "--no-check-certificate", "https://127.0.0.1:8443/healthz", check=False).returncode == 0, "the control plane")

            # What an administrator and the domains choose. Turning crawlers on downloads their lists.
            inspected = json.loads(sh("docker", "inspect", ORIGIN).stdout)[0]["NetworkSettings"]["Networks"][NETWORK]
            enrolled = json.loads(core("/app/artisan", "cdnf:edges:enroll", "pop-1", "--country=DE", "--continent=EU", "--ipv4=1.1.1.1", "--ipv6=2606:4700:4700::1111").strip().splitlines()[-1])
            pop = enrolled["edge_id"]
            names = ("log", "challenge", "block", "crawler", "off")
            (work / "spec.json").write_text(json.dumps([{"name": f"{label}.e2e.test", "origin": inspected["IPAddress"], "records": [f"www.{label}.e2e.test"]} for label in names]))
            api(settings("crawlers", enabled=True), settings("threat_lists", spamhaus_drop=True, edge_actions=True))
            held = scalar("SELECT string_agg(crawler || '=' || prefix_count, ',' ORDER BY crawler) FROM crawler_ranges WHERE fetched_at IS NOT NULL")
            assert held == "bingbot=2,duckduckbot=1", held
            core("/app/artisan", "cdnf:threat-lists:update", "spamhaus_drop")
            assert scalar("SELECT entry_count || ' ' || coalesce(error_code, '-') FROM threat_list_sources WHERE source = 'spamhaus_drop'") == "304 -"
            core("/work/domains.php", "/work/spec.json")
            identifiers = dict(line.split("|") for line in scalar("SELECT split_part(name, '.', 1), id FROM domains").splitlines())
            api(*[("PUT", f"/api/domains/{identifiers[action]}/security/listed-networks", {"action": action}) for action in ("log", "challenge", "block")],
                ("PUT", f"/api/domains/{identifiers['crawler']}/security/crawlers", {"search": True, "ai": False, "false_action": "block"}))
            print("the lists were downloaded and the domains chose through the API", flush=True)

            serving = "cell-01"
            assert scalar(f"SELECT p.name FROM edge_cells c JOIN edge_pools p ON p.id = c.edge_pool_id WHERE c.edge_id = '{pop}' AND c.name = '{serving}'") == "shared-default"
            scalar(f"UPDATE edge_cells SET edge_pool_id = NULL WHERE edge_id = '{pop}' AND name <> '{serving}' RETURNING 1")
            agent_environment = {
                "EDGE_CONTROL_URL": "https://edge-control:8443", "EDGE_CONTROL_CA_CERTIFICATE": "/work/ca.crt", "EDGE_IDENTITY_CA_CERTIFICATE": "/work/ca.crt",
                "EDGE_ID": pop, "EDGE_BOOTSTRAP_TOKEN": enrolled["bootstrap_token"], "EDGE_STATE_DIR": "/state", "EDGE_RUNTIME_DIR": "/runtime",
                "EDGE_STATUS_TOKEN": base.STATUS_TOKEN, "EDGE_CELL_ASSIGNMENTS": json.dumps({serving: "shared-default"}),
                "EDGE_CELL_STATUS_URLS": f"http://{CELL}:9080/passive-failures", **({"EDGE_RUNTIME_STORE": "true", "EDGE_STORE_DIR": "/store"} if STORE else {}),
            }
            sh("docker", "run", "-d", "--name", AGENT, "--network", NETWORK, "--user", "10101:10101", "--memory", "256m",
               *[item for key, value in agent_environment.items() for item in ("-e", f"{key}={value}")], "-v", f"{work}:/work:ro",
               *[item for directory in ("state", "runtime", "store") for item in ("-v", f"{work / directory}:/{directory}")], base.AGENT_IMAGE)
            sh("docker", "run", "-d", "--name", CELL, "--network", NETWORK, "--memory", "1g", "--cpus", "2", "--tmpfs", "/var/cache/nginx:rw,size=64m",
               "--tmpfs", "/var/lib/nginx/tmp:rw,size=32m", "-e", f"EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/current/{serving}.json",
               "-e", f"EDGE_CELL_NAME={serving}", "-e", f"EDGE_STATUS_TOKEN={base.STATUS_TOKEN}", "-e", "EDGE_ACCESS_LOG_STDOUT=true",
               "-v", f"{work / 'runtime'}:/var/lib/cdnfoundry/runtime:ro", "-v", f"{work / 'store'}:/var/lib/cdnfoundry/store",
               "-v", f"{work / 'bootstrap.crt'}:/run/edge/tls.crt:ro", "-v", f"{work / 'bootstrap.key'}:/run/edge/tls.key:ro", base.RUNTIME_IMAGE)
            cell = json.loads(sh("docker", "inspect", CELL).stdout)[0]["NetworkSettings"]["Networks"][NETWORK]
            crawlers.CELL_ADDRESS.update({4: cell["IPAddress"], 6: cell["GlobalIPv6Address"]})
            crawlers.CLIENT = CLIENT
            visitors = crawlers.Visitors()
            turn = 0

            def visit(label: str, kind: str, family: int, agent: str = BROWSER) -> dict:
                nonlocal turn
                turn += 1  # a new address each time, so one refusal never counts against the next request
                return visitors.request(family, str(blocks[kind][family][turn % 12 + 1]), f"www.{label}.e2e.test", agent, f"/{turn}")

            def reaches(status: int, *visitor: object) -> bool:
                try:
                    return visit(*visitor)["status"] == status
                except AssertionError:
                    return False

            wait(lambda: reaches(200, "off", "other", 4), "the cell to serve", 120)
            wait(lambda: reaches(403, "block", "listed", 4), "the listed networks to reach the cell", 120)
            wait(lambda: reaches(403, "crawler", "other", 4, DUCK), "the crawler lists to reach the cell", 120)

            def acts() -> None:
                for family in (4, 6):
                    for label in names:
                        assert visit(label, "other", family)["status"] == 200, (label, family, "any other visitor")
                    assert visit("off", "listed", family)["status"] == 200, "a domain that did not choose"
                    assert visit("log", "listed", family)["status"] == 200
                    assert visit("block", "listed", family)["status"] == 403
                    assert crawlers.challenged(visit("challenge", "listed", family))
                    assert visit("crawler", "crawler", family, DUCK)["status"] == 200, "a verified crawler, or one the list says nothing about"
                    assert visit("crawler", "other", family, BING)["status"] == 200, "a list its operator does not call complete names no false crawler"
                assert visit("crawler", "other", 4, DUCK)["status"] == 403
                assert visit("crawler", "other", 6, DUCK)["status"] == 200, "an IPv4 list says nothing about an IPv6 visitor"

            acts()
            expected = {("listed_network_log", "allow", 200), ("listed_network_block", "block", 403), ("challenge_required", "block", 403)}

            def recorded() -> bool:
                rows = [json.loads(line) for line in sh("docker", "logs", CELL).stdout.splitlines() if line.startswith("{")]
                return {(row["security_reason"], row["security_action"], row["status"]) for row in rows if row.get("security_rule") == "spamhaus_drop"} == expected \
                    and any(row.get("security_reason") == "crawler_false_block" for row in rows)

            wait(recorded, "the access log to name the list", 15)
            print("1. the choices and both data sets reached the cell and acted on the right visitors over IPv4 and IPv6", flush=True)

            assert visit("block", "crawler", 4)["status"] == 200, "a listed network that holds a crawler's addresses"
            sent = json.loads((work / "state" / "listed-networks.json").read_text())["networks"]["lists"][0]
            ranges = list(zip(sent["v4"][0::2], sent["v4"][1::2]))
            assert len(ranges) == 301 and not any(first <= int(ipaddress.ip_address("1.1.1.1")) <= last for first, last in ranges), len(ranges)
            print("2. a network that holds a platform or a crawler address was left out", flush=True)

            sh("docker", "stop", "-t", "1", NGINX)
            sh("docker", "restart", "-t", "2", AGENT)
            time.sleep(12)
            acts()
            print("3. an agent that started without the control plane kept both data sets", flush=True)

            sh("docker", "start", NGINX)
            api(settings("crawlers", enabled=False), settings("threat_lists", edge_actions=False))
            wait(lambda: reaches(200, "block", "listed", 4), "the listed networks switch", 150)
            wait(lambda: reaches(200, "crawler", "other", 4, DUCK), "the crawlers switch", 150)
            for family in (4, 6):
                for label in names:
                    assert visit(label, "listed", family)["status"] == 200, (label, family)
            print("4. the platform switches ended every action", flush=True)

            output = sh("docker", "logs", CELL).stderr
            assert "attempt to" not in output and "stack traceback" not in output, output[-4000:]
            agent_log = sh("docker", "logs", AGENT)
            assert not re.search(r"(listed_networks|crawler_ranges)_rejected", agent_log.stdout + agent_log.stderr)
            print(f"e2e edge data sets passed ({'runtime store' if STORE else 'runtime file'})")
        except BaseException:
            for container in (AGENT, CELL, FPM):
                print(container, sh("docker", "logs", "--tail", "15", container, check=False).stderr[-2500:])
            raise
        finally:
            if visitors is not None:
                visitors.close()
            sh("docker", "rm", "-f", "-v", *containers, check=False)
            sh("docker", "network", "rm", NETWORK, check=False)
            subprocess.run(["chmod", "-R", "u+rwX", str(work)], check=False)


if __name__ == "__main__":
    main()
