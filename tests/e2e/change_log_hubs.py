#!/usr/bin/env python3
"""Regional hubs relay the signed change log: delivery through a hub, fallback, and a tampered segment.

Brings up PostgreSQL, the real control plane (the control image behind the real edge-control nginx with mutual TLS),
two hubs and agents that are the real edge-agent binary built from this checkout, all on one disposable internal
network with generated keys. With `--store off` (the default) the control plane serves the log from PostgreSQL; with
`--store on` it also uploads to the pinned object store and serves from there. The checks:

1. a change committed in the control plane reaches an agent through its first hub, verified;
2. with both hubs stopped, delivery continues through the control region (a hub outage only adds latency);
3. a hub whose cached segment was altered on disk is refused by a fresh agent, which gets the log from the control
   region and records nothing unverified;
4. a hub's own state shows only verified sequences and the control plane records them;
5. the authority behind the identities is replaced, and changed back halfway, while changes keep arriving through the
   hubs: no host enrols again, an agent of the last release that cannot follow is named, and one that was off the whole
   time is the only one that loses its identity.

Needs the control image (CDNF_CORE_IMAGE) with its vendor volume (CDNF_CORE_VENDOR_VOLUME) and the pinned images of
compose.prod.yml. Nothing is persisted.
"""

import argparse
import base64
import json
import os
import pathlib
import re
import secrets
import subprocess
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
CORE_IMAGE = os.environ.get("CDNF_CORE_IMAGE", "cdnfoundry-dev-core:latest")
VENDOR_VOLUME = os.environ.get("CDNF_CORE_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
RUNTIME_IMAGE = os.environ.get("CDNF_E2E_RUNTIME_IMAGE", "alpine:latest")
# An agent from before hosts could follow a replacement of the identity authority.
OLDER_AGENT_TAG = os.environ.get("CDNF_E2E_OLDER_AGENT_TAG", "v2.12.0")
GO_IMAGE = os.environ.get("CDNF_E2E_GO_IMAGE", "golang:1.26")
RUN = secrets.token_hex(4)
NETWORK = f"cdnf-e2e-hubs-{RUN}"
DATABASE = f"cdnf-e2e-hubs-db-{RUN}"
STORE = f"cdnf-e2e-hubs-store-{RUN}"
FPM = f"cdnf-e2e-hubs-fpm-{RUN}"
NGINX = f"cdnf-e2e-hubs-nginx-{RUN}"
ACCESS_KEY = "cdnf" + secrets.token_hex(12)
SECRET_KEY = secrets.token_hex(24)
DB_PASSWORD = secrets.token_hex(12)
APP_KEY = "base64:" + base64.b64encode(os.urandom(32)).decode()
SIGNING_KEY = secrets.token_hex(32)
PROXY_SECRET = secrets.token_hex(24)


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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--store", choices=["on", "off"], default="off")
    store_on = parser.parse_args().store == "on"
    environment = {
        "APP_ENV": "local", "APP_DEBUG": "false", "APP_KEY": APP_KEY, "APP_URL": "https://edge-control:8443", "DB_CONNECTION": "pgsql", "DB_HOST": DATABASE,
        "DB_PORT": "5432", "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": DB_PASSWORD, "CACHE_STORE": "array", "SESSION_DRIVER": "array",
        "QUEUE_CONNECTION": "sync", "LOG_CHANNEL": "stderr", "EDGE_ARTIFACT_SIGNING_KEY": SIGNING_KEY,
        "EDGE_IDENTITY_CA_CERTIFICATE": "/work/identity-ca.crt", "EDGE_IDENTITY_CA_PRIVATE_KEY": "/work/identity-ca.key",
        "EDGE_IDENTITY_NEXT_CA_PRIVATE_KEY": "/work/identity-next-ca.key", "EDGE_IDENTITY_ISSUER": "current", "EDGE_PROXY_SECRET_FILE": "/work/edge-proxy-secret.conf",
        "OBJECT_STORE_ENABLED": "true" if store_on else "false", "OBJECT_STORE_ENDPOINT": f"http://{STORE}:8333" if store_on else "",
        "OBJECT_STORE_ACCESS_KEY": ACCESS_KEY, "OBJECT_STORE_SECRET_KEY": SECRET_KEY,
    }

    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-hubs-") as name:
        work = pathlib.Path(name)
        work.chmod(0o755)
        (work / "bin").mkdir()
        (work / "state").mkdir()

        def core(*arguments: str, entrypoint: str = "php", detach: bool = False, extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
            flags = [item for key, value in environment.items() for item in ("-e", f"{key}={value}")]
            command = ["docker", "run", "--rm" if not detach else "-d", "--network", NETWORK, *flags, "-v", f"{ROOT / 'core'}:/app",
                       "--mount", f"type=volume,src={VENDOR_VOLUME},dst=/app/vendor,readonly", "-v", f"{work}:/work:ro", "--tmpfs", "/app/storage:mode=1777",
                       "--tmpfs", "/app/bootstrap/cache:mode=1777", "--tmpfs", "/tmp:mode=1777", *extra, "--entrypoint", entrypoint, CORE_IMAGE, *arguments]
            return sh(*command)

        def artisan(*arguments: str) -> subprocess.CompletedProcess[str]:
            return core("/app/artisan", *arguments)

        def scalar(query: str) -> str:
            return sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", query).stdout.strip()

        def compile_domain(domain: str) -> int:
            (work / "compile.php").write_text(COMPILE)
            core("/work/compile.php", domain)
            return int(scalar("SELECT max(last_sequence) FROM change_log_segments WHERE published_at IS NOT NULL"))

        # PKI: an identity authority, a server certificate for the control hostname, and a proxy secret shared by nginx and PHP.
        for command in (
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=E2E Edge Identity CA", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(work / "ca.key"), "-out", str(work / "ca.crt")],
            ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=edge-control", "-addext", "subjectAltName=DNS:edge-control", "-keyout", str(work / "server.key"), "-out", str(work / "server.csr")],
        ):
            sh(*command)
        sh("openssl", "x509", "-req", "-in", str(work / "server.csr"), "-CA", str(work / "ca.crt"), "-CAkey", str(work / "ca.key"), "-set_serial", "100", "-days", "1",
           "-copy_extensions", "copy", "-out", str(work / "server.crt"))
        (work / "identity-ca.crt").write_text((work / "ca.crt").read_text())
        (work / "identity-ca.key").write_text((work / "ca.key").read_text())
        (work / "edge-proxy-secret.conf").write_text(f'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "{PROXY_SECRET}";\n')
        for path in work.glob("*.key"):
            path.chmod(0o644)  # a disposable key readable by the containers' users

        sh("docker", "run", "--rm", "-v", f"{ROOT / 'edge-agent'}:/src:ro", "-v", "cdnf-e2e-gomod:/go/pkg/mod", "-v", f"{work / 'bin'}:/out", "-w", "/src", "-e", "CGO_ENABLED=0", GO_IMAGE,
           "go", "build", "-o", "/out/edge-agent", ".", timeout=600)
        (work / "older").mkdir()
        subprocess.run(f"git archive {OLDER_AGENT_TAG} edge-agent | tar -x -C {work / 'older'}", cwd=ROOT, shell=True, check=True)
        sh("docker", "run", "--rm", "-v", f"{work / 'older' / 'edge-agent'}:/src:ro", "-v", "cdnf-e2e-gomod:/go/pkg/mod", "-v", f"{work / 'bin'}:/out", "-w", "/src", "-e", "CGO_ENABLED=0", GO_IMAGE,
           "go", "build", "-buildvcs=false", "-o", "/out/older-agent", ".", timeout=600)
        sh("docker", "network", "create", "--internal", NETWORK)
        containers: list[str] = []
        try:
            sh("docker", "run", "-d", "--name", DATABASE, "--network", NETWORK, "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf", "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}", pinned("control-db"))
            wait(lambda: sh("docker", "exec", DATABASE, "pg_isready", "-U", "cdnf", "-d", "cdnf", check=False).returncode == 0, "PostgreSQL")
            time.sleep(3)
            if store_on:
                (work / "s3.json").write_text(json.dumps({"identities": [{"name": "cdnfoundry", "credentials": [{"accessKey": ACCESS_KEY, "secretKey": SECRET_KEY}], "actions": ["Admin", "Read", "Write", "List"]}]}))
                sh("docker", "run", "-d", "--name", STORE, "--network", NETWORK, "--read-only", "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
                   "--cap-add", "SETGID", "--cap-add", "SETUID", "--tmpfs", "/tmp:size=64m", "-v", f"{work / 's3.json'}:/run/secrets/object-store-s3.json:ro", pinned("object-store"),
                   "server", "-dir=/data", "-ip.bind=0.0.0.0", "-master.volumeSizeLimitMB=256", "-volume.max=20", "-filer", "-s3", "-s3.config=/run/secrets/object-store-s3.json")
                containers.append(STORE)
                wait(lambda: sh("docker", "exec", STORE, "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8333/status", check=False).returncode == 0, "the object store")
                time.sleep(3)
            artisan("migrate", "--force")

            # The real control plane: PHP-FPM behind the real edge-control nginx configuration.
            core("-F", entrypoint="php-fpm", detach=True, extra=("--name", FPM, "--network-alias", "core-fpm", "--user", "root"))
            containers.append(FPM)
            sh("docker", "run", "-d", "--name", NGINX, "--network", NETWORK, "--network-alias", "edge-control", "-v", f"{ROOT / 'core'}:/app:ro",
               "-v", f"{ROOT / 'docker/nginx/edge-control.conf'}:/etc/nginx/conf.d/edge-control.conf:ro", "-v", f"{work / 'server.crt'}:/run/secrets/edge-control-server.crt:ro",
               "-v", f"{work / 'server.key'}:/run/secrets/edge-control-server.key:ro", "-v", f"{work / 'identity-ca.crt'}:/run/secrets/edge-identity-ca.crt:ro",
               "-v", f"{work / 'edge-proxy-secret.conf'}:/run/secrets/edge-proxy-secret.conf:ro", "nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8")
            containers.append(NGINX)
            wait(lambda: sh("docker", "exec", NGINX, "wget", "-q", "-O", "/dev/null", "--no-check-certificate", "https://127.0.0.1:8443/healthz", check=False).returncode == 0, "the control plane TLS listener")

            # Enrol two hubs and two PoPs with the real command, and start the real agent binary for each.
            def enrol(label: str, hub: bool) -> tuple[str, str]:
                arguments = ["cdnf:edges:enroll", label, "--country=DE", "--continent=EU"] + (["--hub"] if hub else [])
                data = json.loads(artisan(*arguments).stdout.strip().splitlines()[-1])
                return data["edge_id"], data["bootstrap_token"]

            def start(label: str, edge_id: str, token: str, *extra_env: str, hub: bool = False, state: pathlib.Path | None = None, binary: str = "edge-agent") -> str:
                state = state or work / "state" / label
                state.mkdir(parents=True, exist_ok=True)
                env = {"EDGE_CONTROL_URL": "https://edge-control:8443", "EDGE_CONTROL_CA_CERTIFICATE": "/work/ca.crt", "EDGE_IDENTITY_CA_CERTIFICATE": "/work/ca.crt", "EDGE_ID": edge_id,
                       "EDGE_BOOTSTRAP_TOKEN": token, "EDGE_STATE_DIR": "/state", "EDGE_RUNTIME_DIR": "/runtime", "EDGE_HUB_CACHE_DIR": "/hubcache", "EDGE_HUB_LISTEN": ":8443"}
                container = f"cdnf-e2e-hubs-{label}-{RUN}"
                sh("docker", "rm", "-f", container, check=False)
                sh("docker", "run", "-d", "--name", container, "--network", NETWORK, "--network-alias", label, *[item for key, value in env.items() for item in ("-e", f"{key}={value}")],
                   *extra_env, "-v", f"{work}:/work:ro", "-v", f"{work / 'bin' / binary}:/usr/local/bin/edge-agent:ro", "-v", f"{state}:/state", "-v", f"{state.parent / (label + '-cache')}:/hubcache",
                   "--tmpfs", "/runtime", RUNTIME_IMAGE, "/usr/local/bin/edge-agent", *(["--hub"] if hub else []))
                if container not in containers:
                    containers.append(container)
                return container

            hubs = {}
            for label in ("hub-a", "hub-b"):
                (work / "state" / (label + "-cache")).mkdir(exist_ok=True)
                hub_id, token = enrol(label, True)
                hubs[label] = (hub_id, token, start(label, hub_id, token, hub=True))
            pop_id, pop_token = enrol("pop-1", False)
            hub_list = ",".join(f"{hubs[label][0]}=https://{label}:8443" for label in ("hub-a", "hub-b"))
            assert scalar("SELECT count(*) FROM edges WHERE kind = 'hub'") == "2" and scalar("SELECT count(*) FROM edges WHERE kind = 'pop'") == "1"

            head = compile_domain("first.example.test")
            assert head > 0

            def hub_verified(label: str) -> int:
                return int(scalar(f"SELECT coalesce(max(change_log_verified_sequence), 0) FROM edges WHERE id = '{hubs[label][0]}'") or 0)

            wait(lambda: hub_verified("hub-a") >= head and hub_verified("hub-b") >= head, "both hubs to verify the log and report it", 120)

            def agent_position(container: str) -> int:
                result = sh("docker", "exec", container, "cat", "/state/change-log-position.json", check=False)
                return json.loads(result.stdout)["sequence"] if result.returncode == 0 and result.stdout.strip() else 0

            def logs(container: str) -> str:
                result = sh("docker", "logs", container, check=False)
                return result.stdout + result.stderr

            # 1. Delivery through the first hub.
            agent = start("agent-1", pop_id, pop_token, "-e", f"EDGE_HUBS={hub_list}")
            wait(lambda: agent_position(agent) >= head, "the agent to verify the log through a hub", 90)
            first_log = logs(agent)
            assert '"source":"hub ' + hubs["hub-a"][0] in first_log and '"source":"control"' not in first_log, first_log[-1500:]
            before = time.time()
            head = compile_domain("second.example.test")
            wait(lambda: agent_position(agent) >= head, "a new change to reach the agent through the hub", 90)
            through_hub = time.time() - before
            assert '"source":"control"' not in logs(agent), "delivery stayed on the hub path"
            print(f"commit to verified at the agent through a hub: {through_hub:.1f} s (poll interval 5 s)")

            # 2. Both hubs stop: delivery continues through the control region, and the agent never stopped serving its loop.
            for label in ("hub-a", "hub-b"):
                sh("docker", "stop", hubs[label][2])
            head = compile_domain("third.example.test")
            wait(lambda: agent_position(agent) >= head, "the agent to fall back to the control region", 120)
            assert '"source":"control"' in logs(agent), "the agent must report the fallback source"
            for label in ("hub-a", "hub-b"):
                sh("docker", "start", hubs[label][2])

            # 3. A segment altered in a hub's cache is refused by a fresh agent, which still gets a verified log from control.
            sh("docker", "stop", hubs["hub-a"][2])
            segment = work / "state" / "hub-a-cache" / "cache" / "segments" / ("%016d.json" % 1)
            assert segment.exists(), f"the hub never cached segment 1 under {segment.parent}"
            body = segment.read_bytes()
            assert b'"kind":"domain"' in body
            segment.write_bytes(body.replace(b'"kind":"domain"', b'"kind":"doma1n"', 1))
            sh("docker", "start", hubs["hub-a"][2])
            time.sleep(3)
            fresh_id, fresh_token = enrol("pop-2", False)
            fresh = start("agent-2", fresh_id, fresh_token, "-e", f"EDGE_HUBS={hubs['hub-a'][0]}=https://hub-a:8443")
            wait(lambda: agent_position(fresh) >= head, "a fresh agent to verify the whole log", 120)
            fresh_log = logs(fresh)
            assert "change_log_segment_refused" in fresh_log, fresh_log[-1500:]
            assert '"source":"control"' in fresh_log
            document = json.loads(sh("docker", "exec", fresh, "cat", "/state/change-log-position.json").stdout)
            assert document["sequence"] == head and document["digest"] == scalar("SELECT digest FROM change_log_segments ORDER BY last_sequence DESC LIMIT 1")
            # 5. Replace the identity authority under load: two hubs, a current agent, an agent of the last release, and one that is switched off.
            def authorities() -> dict:
                return json.loads(artisan("cdnf:edge-identity:status").stdout.strip().splitlines()[-1])

            def deploy(issuer: str, *certificates: str) -> None:
                """One step, as Fleet deploys it: the files change, then the application and the identity listener restart."""
                environment["EDGE_IDENTITY_ISSUER"] = issuer
                (work / "identity-ca.crt").write_text("".join((work / f"{name}.crt").read_text() for name in certificates))
                sh("docker", "rm", "-f", FPM)
                core("-F", entrypoint="php-fpm", detach=True, extra=("--name", FPM, "--network-alias", "core-fpm", "--user", "root"))
                sh("docker", "restart", "-t", "2", NGINX)

            def still_delivers(name: str, *agents: str) -> None:
                head = compile_domain(name)
                wait(lambda: all(agent_position(a) >= head for a in agents), f"{name} to reach every agent", 120)

            sh("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", "/CN=E2E Edge Identity CA next", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
               "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(work / "next.key"), "-out", str(work / "next.crt"))
            (work / "next.key").chmod(0o644)
            older_id, older_token = enrol("pop-older", False)
            older = start("agent-older", older_id, older_token, "-e", f"EDGE_HUBS={hub_list}", binary="older-agent")
            still_delivers("before.example.test", agent, fresh, older)
            identity = (work / "state" / "agent-1" / "identity.json").read_bytes()
            sh("docker", "stop", fresh)
            registered = scalar("SELECT string_agg(name || registered_at, ',' ORDER BY name) FROM edges")

            (work / "identity-next-ca.key").write_text((work / "next.key").read_text())
            (work / "identity-next-ca.key").chmod(0o644)
            deploy("current", "ca", "next")
            wait(lambda: authorities()["not_informed"] == ["pop-2", "pop-older"], "every running agent of this release to trust both authorities", 120)
            assert authorities()["on_next"] == [] and (work / "state" / "agent-1" / "identity.json").read_bytes() == identity, "trusting a second authority changes no identity"
            # The last release knows nothing of this and keeps working; once updated it follows without enrolling.
            still_delivers("announced.example.test", agent, older)
            older = start("agent-older", older_id, "", "-e", f"EDGE_HUBS={hub_list}")
            wait(lambda: authorities()["not_informed"] == ["pop-2"], "the updated agent to trust both authorities", 120)

            moving = ["hub-a", "hub-b", "pop-1", "pop-older"]
            deploy("next", "ca", "next")
            wait(lambda: authorities()["on_next"] == moving, "every running host to hold an identity from the next authority", 180)
            still_delivers("moved.example.test", agent, older)
            # Halfway, the operator goes back, and then forward again.
            deploy("current", "ca", "next")
            wait(lambda: authorities()["on_next"] == [], "every host to return to the current authority", 180)
            still_delivers("returned.example.test", agent, older)
            deploy("next", "ca", "next")
            wait(lambda: authorities()["on_next"] == moving, "every host to move again", 180)

            (work / "identity-ca.key").write_text((work / "next.key").read_text())
            (work / "identity-next-ca.key").unlink()
            deploy("current", "next")
            wait(lambda: not set(authorities()["not_informed"]) & set(moving), "every running host to drop the old authority", 180)
            still_delivers("finished.example.test", agent, older)
            # With only the next authority left, hubs and agents still accept each other.
            # An agent logs its source when it changes, so the last entry names the one in use. A hub that was missed once is asked again within minutes.
            wait(lambda: all(re.findall(r'"change_log_source_changed".*?"source":"(\w+)', logs(container))[-1] == "hub" for container in (agent, older)), "delivery through a hub", 400)
            final = {host["name"]: host["authority"] for host in authorities()["hosts"]}
            assert final == {**dict.fromkeys(moving, "current"), "pop-2": None}, final
            sh("docker", "start", fresh)
            time.sleep(12)
            stuck = agent_position(fresh)
            head = compile_domain("after.example.test")
            wait(lambda: agent_position(agent) >= head, "the last change to reach the moved agent", 90)
            time.sleep(10)
            assert agent_position(fresh) == stuck < head, "a host that was off the whole time has to be enrolled again"
            assert all("identity_authorities_rejected" not in logs(c) for c in (agent, older, hubs["hub-a"][2], hubs["hub-b"][2]))
            assert scalar("SELECT string_agg(name || registered_at, ',' ORDER BY name) FROM edges") == registered, "no host enrolled again"
            if store_on:
                # The store really holds the log: its head names the newest segment, read through the filer of the store itself.
                stored = json.loads(sh("docker", "exec", STORE, "wget", "-q", "-O", "-", "http://127.0.0.1:8888/buckets/cdnfoundry-change-log/head.json").stdout)
                assert stored["last_sequence"] == head, stored
            print("e2e change log hubs passed (store " + ("on" if store_on else "off") + ")")
        finally:
            sh("docker", "rm", "-f", *containers, DATABASE, check=False)
            sh("docker", "network", "rm", NETWORK, check=False)
            subprocess.run(["chmod", "-R", "u+rwX", str(work)], check=False)


COMPILE = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
$name = $argv[1];
$domain = Domain::query()->create(['name' => $name, 'display_name' => $name, 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
$domain->dnsRecords()->create(['name' => "www.$name", 'type' => 'A', 'content' => '8.8.8.8', 'content_hash' => hash('sha256', '8.8.8.8'), 'mode' => 'proxied', 'ttl' => 60,
    'origin' => ['host' => '8.8.8.8', 'port' => 80, 'scheme' => 'http', 'host_header' => "www.$name", 'sni' => null, 'verify_tls' => false, 'connect_timeout_ms' => 1000, 'response_timeout_ms' => 5000, 'retry_count' => 0, 'websocket' => false, 'health_check' => null]]);
(new ReconcileEdgeDomain($domain->id))->handle();
(new App\Jobs\PublishChangeLogSegments)->handle();
echo 'compiled';
"""

if __name__ == "__main__":
    main()
