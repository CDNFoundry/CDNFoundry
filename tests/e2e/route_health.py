#!/usr/bin/env python3
"""Route health of a real edge agent, read by a real BGP speaker (BIRD) that announces to a BIRD neighbour.

Brings up PostgreSQL, the real control plane (the control image behind the real edge-control nginx with mutual TLS), an
origin, the edge agent with route health on, one edge-runtime cell, a route speaker that runs the shipped check and
BIRD example, and a neighbour, on one disposable internal network with generated keys. The speaker announces one IPv4
and one IPv6 service prefix; what the neighbour holds is what is measured:

1. a healthy host is announced, over IPv4 and IPv6;
2. a stopped, hung and killed OpenResty withdraws it, and it returns after the hold time;
3. a flapping OpenResty withdraws it once and does not return in between;
4. a killed agent withdraws it because the statement expires; a restarted agent does not move it;
5. a control-plane outage, also one that starts while the host is behind, never withdraws it;
6. a host that cannot take new state while the control plane answers is withdrawn after the lag limit and returns;
7. a drain in the control plane and the local maintenance switch withdraw it and give it back;
8. the control plane records the reported state.

This does not show traffic moving between two real sites; that needs real routers.

Needs the control image (CDNF_CORE_IMAGE) with its vendor volume (CDNF_CORE_VENDOR_VOLUME), and the agent and cell images
built from this checkout (CDNF_AGENT_IMAGE, CDNF_RUNTIME_IMAGE). Nothing is persisted.
"""

import json
import pathlib
import re
import secrets
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
import change_log_apply as base  # noqa: E402

sh, wait, pinned = base.sh, base.wait, base.pinned
NGINX_IMAGE = "nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8"
SPEAKER_BASE = "alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf"
RUN = secrets.token_hex(4)
SPEAKER_IMAGE = f"cdnf-e2e-route-speaker:{RUN}"
NETWORK = f"cdnf-e2e-route-{RUN}"
DATABASE, FPM, NGINX, ORIGIN, CELL, AGENT, SPEAKER, PEER = (f"cdnf-e2e-route-{n}-{RUN}" for n in ("db", "fpm", "nginx", "origin", "cell", "agent", "speaker", "peer"))
PREFIXES = ("192.0.2.10/32", "2001:db8:ffff::10/128")
STORE_LAG, HOLD, LIMIT = 20, 8, 10.0

SPEAKER_CONF = """router id 10.0.0.1;
protocol device {{ }}
protocol static anycast4 {{ disabled; ipv4; route {p4} blackhole; }}
protocol static anycast6 {{ disabled; ipv6; route {p6} blackhole; }}
protocol bgp peer4 {{ local {speaker4} as 65001; neighbor {peer4} as 65002; ipv4 {{ import none; export all; }}; connect retry time 1; }}
protocol bgp peer6 {{ local {speaker6} as 65001; neighbor {peer6} as 65002; ipv6 {{ import none; export all; next hop self; }}; connect retry time 1; }}
"""
PEER_CONF = """router id 10.0.0.2;
protocol device {{ }}
protocol bgp speaker4 {{ local {peer4} as 65002; neighbor {speaker4} as 65001; ipv4 {{ import all; export none; }}; connect retry time 1; }}
protocol bgp speaker6 {{ local {peer6} as 65002; neighbor {speaker6} as 65001; ipv6 {{ import all; export none; }}; connect retry time 1; }}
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

    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-route-") as name:
        work = pathlib.Path(name)
        work.chmod(0o755)
        for directory in ("state", "runtime", "health", "speaker-image"):
            (work / directory).mkdir()
            (work / directory).chmod(0o777)

        def core(*arguments: str, entrypoint: str = "php", detach: bool = False, extra: tuple[str, ...] = ()):
            return sh("docker", "run", "--rm" if not detach else "-d", "--network", NETWORK, *flags, "-v", f"{ROOT / 'core'}:/app",
                      "--mount", f"type=volume,src={base.VENDOR_VOLUME},dst=/app/vendor,readonly", "-v", f"{work}:/work:ro", "--tmpfs", "/app/storage:mode=1777",
                      "--tmpfs", "/app/bootstrap/cache:mode=1777", "--tmpfs", "/tmp:mode=1777", *extra, "--entrypoint", entrypoint, base.CORE_IMAGE, *arguments)

        def scalar(query: str) -> str:
            return sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", query).stdout.strip()

        def publish(domain: str) -> None:
            (work / "spec.json").write_text(json.dumps([{"name": domain, "origin": origin, "records": [f"www.{domain}"]}]))
            core("/work/domains.php", "/work/spec.json")

        def statement() -> dict[str, str]:
            payload = (work / "health" / "route-health").read_text().splitlines()[0]
            return dict(field.partition("=")[::2] for field in payload.split())

        def announced() -> int:
            """How many of the two service prefixes the neighbour holds."""
            output = sh("docker", "exec", PEER, "birdc", "show", "route", check=False).stdout
            return sum(prefix in output for prefix in PREFIXES)

        def until(count: int, seconds: float, what: str) -> float:
            started = time.time()
            while time.time() - started < seconds:
                if announced() == count:
                    return time.time() - started
                time.sleep(0.2)
            raise AssertionError(f"{what}: {announced()} prefixes after {seconds}s, statement {statement()}")

        def holds(count: int, seconds: float, what: str) -> None:
            deadline = time.time() + seconds
            while time.time() < deadline:
                assert announced() == count, f"{what}: the neighbour holds {announced()} prefixes, statement {statement()}"
                time.sleep(0.3)

        def changes() -> int:
            """How often the speaker has switched between announce and withdraw, so a blip between two samples is seen too."""
            return sh("docker", "exec", SPEAKER, "cat", "/tmp/speaker.log").stdout.count("route speaker:")

        for command in (
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=E2E Edge Identity CA", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(work / "ca.key"), "-out", str(work / "ca.crt")],
            ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=edge-control", "-addext", "subjectAltName=DNS:edge-control", "-keyout", str(work / "server.key"), "-out", str(work / "server.csr")],
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", "/CN=bootstrap", "-keyout", str(work / "bootstrap.key"), "-out", str(work / "bootstrap.crt")],
        ):
            sh(*command)
        sh("openssl", "x509", "-req", "-in", str(work / "server.csr"), "-CA", str(work / "ca.crt"), "-CAkey", str(work / "ca.key"), "-set_serial", "100", "-days", "1",
           "-copy_extensions", "copy", "-out", str(work / "server.crt"))
        (work / "edge-proxy-secret.conf").write_text(f'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "{base.PROXY_SECRET}";\n')
        for path in work.glob("*.key"):
            path.chmod(0o644)
        (work / "domains.php").write_text(base.DOMAINS)
        (work / "settings.php").write_text(base.SETTINGS)
        (work / "speaker-image" / "Dockerfile").write_text(f"FROM {SPEAKER_BASE}\nRUN apk add --no-cache bird openssl\n")
        sh("docker", "build", "-q", "-t", SPEAKER_IMAGE, str(work / "speaker-image"), timeout=600)

        for _ in range(30):
            shade = secrets.randbelow(150) + 100
            subnet4, subnet6 = f"10.217.{shade}.0/24", f"fd00:cd0f:e2e7:{shade:x}::/64"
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
            core("-F", entrypoint="php-fpm", detach=True, extra=("--name", FPM, "--network-alias", "core-fpm", "--user", "root"))
            containers.append(NGINX)
            sh("docker", "run", "-d", "--name", NGINX, "--network", NETWORK, "--network-alias", "edge-control", "-v", f"{ROOT / 'core'}:/app:ro",
               "-v", f"{ROOT / 'docker/nginx/edge-control.conf'}:/etc/nginx/conf.d/edge-control.conf:ro", "-v", f"{work / 'server.crt'}:/run/secrets/edge-control-server.crt:ro",
               "-v", f"{work / 'server.key'}:/run/secrets/edge-control-server.key:ro", "-v", f"{work / 'ca.crt'}:/run/secrets/edge-identity-ca.crt:ro",
               "-v", f"{work / 'edge-proxy-secret.conf'}:/run/secrets/edge-proxy-secret.conf:ro", NGINX_IMAGE)
            wait(lambda: sh("docker", "exec", NGINX, "wget", "-q", "-O", "/dev/null", "--no-check-certificate", "https://127.0.0.1:8443/healthz", check=False).returncode == 0, "the control plane TLS listener")
            containers.append(ORIGIN)
            sh("docker", "run", "-d", "--name", ORIGIN, "--network", NETWORK, base.PYTHON, "python", "-c", base.ORIGIN_SERVER)
            origin = json.loads(sh("docker", "inspect", ORIGIN).stdout)[0]["NetworkSettings"]["Networks"][NETWORK]["IPAddress"]
            core("/work/settings.php", "origin_safety", json.dumps({"private_origin_allowlist": [subnet4, subnet6]}))

            enrolled = json.loads(core("/app/artisan", "cdnf:edges:enroll", "pop-1", "--country=DE", "--continent=EU", "--ipv4=1.1.1.1", "--ipv6=2606:4700:4700::1111").stdout.strip().splitlines()[-1])
            edge_id = enrolled["edge_id"]
            serving = "cell-01"
            scalar(f"UPDATE edge_cells SET edge_pool_id = NULL WHERE edge_id = '{edge_id}' AND name <> '{serving}' RETURNING 1")
            publish("first.e2e.test")

            agent_env = {
                "EDGE_CONTROL_URL": "https://edge-control:8443", "EDGE_CONTROL_CA_CERTIFICATE": "/work/ca.crt", "EDGE_ID": edge_id, "EDGE_BOOTSTRAP_TOKEN": enrolled["bootstrap_token"],
                "EDGE_STATE_DIR": "/state", "EDGE_RUNTIME_DIR": "/runtime", "EDGE_STATUS_TOKEN": base.STATUS_TOKEN,
                "EDGE_CELL_ASSIGNMENTS": json.dumps({serving: "shared-default"}), "EDGE_CELL_STATUS_URLS": f"http://{CELL}:9080/passive-failures",
                "EDGE_ANYCAST_HEALTH": "true", "EDGE_ANYCAST_HEALTH_DIR": "/health", "EDGE_ANYCAST_STORE_LAG_SECONDS": str(STORE_LAG), "EDGE_ANYCAST_HOLD_SECONDS": str(HOLD),
            }
            containers.append(AGENT)
            sh("docker", "run", "-d", "--name", AGENT, "--network", NETWORK, "--user", "10101:10101", *[i for k, v in agent_env.items() for i in ("-e", f"{k}={v}")],
               "-v", f"{work}:/work:ro", "-v", f"{work / 'state'}:/state", "-v", f"{work / 'runtime'}:/runtime", "-v", f"{work / 'health'}:/health", base.AGENT_IMAGE)
            containers.append(CELL)
            sh("docker", "run", "-d", "--name", CELL, "--network", NETWORK, "--network-alias", CELL, "--tmpfs", "/var/cache/nginx:rw,size=64m", "--tmpfs", "/var/lib/nginx/tmp:rw,size=32m",
               "-e", f"EDGE_RUNTIME_FILE=/var/lib/cdnfoundry/runtime/current/{serving}.json", "-e", f"EDGE_CELL_NAME={serving}", "-e", f"EDGE_STATUS_TOKEN={base.STATUS_TOKEN}",
               "-v", f"{work / 'runtime'}:/var/lib/cdnfoundry/runtime:ro", "-v", f"{work / 'bootstrap.crt'}:/run/edge/tls.crt:ro", "-v", f"{work / 'bootstrap.key'}:/run/edge/tls.key:ro", base.RUNTIME_IMAGE)

            for name_ in (SPEAKER, PEER):
                containers.append(name_)
                sh("docker", "run", "-d", "--name", name_, "--network", NETWORK, "--cap-add", "NET_ADMIN",
                   "-v", f"{work / 'health'}:/health:ro", "-v", f"{work}:/work:ro", "-v", f"{ROOT / 'deploy/production/anycast'}:/opt/anycast:ro", SPEAKER_IMAGE, "sleep", "3600")

            def address(container: str) -> tuple[str, str]:
                network = json.loads(sh("docker", "inspect", container).stdout)[0]["NetworkSettings"]["Networks"][NETWORK]
                return network["IPAddress"], network["GlobalIPv6Address"]

            (speaker4, speaker6), (peer4, peer6) = address(SPEAKER), address(PEER)
            values = dict(p4=PREFIXES[0], p6=PREFIXES[1], speaker4=speaker4, speaker6=speaker6, peer4=peer4, peer6=peer6)
            (work / "speaker.conf").write_text(SPEAKER_CONF.format(**values))
            (work / "peer.conf").write_text(PEER_CONF.format(**values))
            sh("docker", "exec", SPEAKER, "sh", "-c", "mkdir -p /run/bird && bird -c /work/speaker.conf")
            sh("docker", "exec", PEER, "sh", "-c", "mkdir -p /run/bird && bird -c /work/peer.conf")

            wait(lambda: (work / "health" / "route-health.pub").exists(), "the agent's public key")
            # The operator pins the public key once, outside the directory the agent writes.
            (work / "pinned.pub").write_bytes((work / "health" / "route-health.pub").read_bytes())
            sh("docker", "exec", "-d", SPEAKER, "sh", "-c", "/opt/anycast/route-speaker-bird.sh /health/route-health /work/pinned.pub anycast4 anycast6 >/tmp/speaker.log 2>&1")

            # 1. Healthy.
            until(2, 90, "a healthy host to be announced")
            assert statement()["state"] == "serve", statement()
            sh("docker", "exec", SPEAKER, "sh", "/opt/anycast/route-health-check.sh", "/health/route-health", "/work/pinned.pub")
            altered = sh("docker", "exec", SPEAKER, "sh", "-c", "sed '1s/serve/withdraw/' /health/route-health >/tmp/altered; sh /opt/anycast/route-health-check.sh /tmp/altered /work/pinned.pub", check=False)
            forged = sh("docker", "exec", SPEAKER, "sh", "-c", "sed '1s/expires=[0-9]*/expires=9999999999/' /health/route-health >/tmp/forged; sh /opt/anycast/route-health-check.sh /tmp/forged /work/pinned.pub", check=False)
            assert altered.returncode != 0 and forged.returncode != 0
            # The agent replaces the statement every second; no check may fail because of it.
            sh("docker", "exec", SPEAKER, "sh", "-c", "i=0; while [ $i -lt 600 ]; do sh /opt/anycast/route-health-check.sh /health/route-health /work/pinned.pub || exit 1; i=$((i+1)); done")
            print("1. a healthy host is announced over IPv4 and IPv6; altered statements are refused")

            def back(what: str) -> float:
                return until(2, HOLD + 30, what)

            # 2. OpenResty stopped, hung, killed.
            for label, fail, recover in (("stopped", "stop", "start"), ("hung", "pause", "unpause"), ("killed", "kill", "start")):
                sh("docker", fail, CELL)
                gone = until(0, LIMIT, f"a {label} OpenResty to be withdrawn")
                assert "cells_not_ready" in statement()["reasons"], statement()
                sh("docker", recover, CELL)
                returned = back(f"the {label} OpenResty to return")
                assert returned >= HOLD - 1.5, f"returned after {returned:.1f}s, before the hold time"
                print(f"2. OpenResty {label}: withdrawn in {gone:.1f} s, announced again {returned:.1f} s after it came back")

            # 3. Flapping: one withdrawal, no return while it flaps.
            sh("docker", "pause", CELL)
            until(0, LIMIT, "the flapping cell to be withdrawn")
            for _ in range(6):
                sh("docker", "unpause", CELL)
                holds(0, HOLD - 4, "flapping")
                sh("docker", "pause", CELL)
                holds(0, 4, "flapping")
            sh("docker", "unpause", CELL)
            back("the steady cell to return")
            print("3. a flapping OpenResty was withdrawn once and stayed withdrawn until it was steady")

            # 4. Agent restart keeps the route; a dead agent loses it.
            switched = changes()
            sh("docker", "restart", "-t", "2", AGENT)
            holds(2, 10, "an agent restart")
            assert changes() == switched, "an agent restart moved the route"
            sh("docker", "kill", AGENT)
            gone = until(0, LIMIT, "a dead agent to be withdrawn")
            sh("docker", "start", AGENT)
            back("the restarted agent")
            print(f"4. an agent restart did not move the route; a killed agent was withdrawn in {gone:.1f} s")

            # 5. Control-plane outage.
            switched = changes()
            sh("docker", "stop", NGINX)
            holds(2, STORE_LAG + 25, "a control outage")
            sh("docker", "start", NGINX)
            time.sleep(8)
            # The same outage, starting while the host is behind: it cannot take new state, and then control goes away.
            (work / "runtime" / "generations").chmod(0o555)
            # The outage starts a few seconds after the agent learns of the change, however long publication takes.
            started = str(int(time.time()))
            publishing = threading.Thread(target=publish, args=("second.e2e.test",))
            publishing.start()
            wait(lambda: "runtime candidate received" in sh("docker", "logs", "--since", started, AGENT).stderr, "the agent to see the change", 60)
            time.sleep(5)
            sh("docker", "stop", "-t", "1", NGINX)
            publishing.join()
            holds(2, STORE_LAG + 25, "a control outage while behind")
            assert statement()["state"] == "serve"
            (work / "runtime" / "generations").chmod(0o755)
            restored = str(int(time.time()))
            sh("docker", "start", NGINX)
            holds(2, 10, "control returning")
            assert changes() == switched, "the speaker switched during the control outages"
            print(f"5. two control outages of {STORE_LAG + 25} s, one while behind, never withdrew the host")

            # 6. Store too old while the control plane answers. After an outage the agent waits up to a minute before it asks
            # again, so wait until it has: the limit below is for a host that is in contact.
            wait(lambda: "runtime candidate received" in sh("docker", "logs", "--since", restored, AGENT).stderr, "the agent to be back in contact", 90)
            time.sleep(10)
            (work / "runtime" / "generations").chmod(0o555)
            publish("third.e2e.test")
            # The moment the change was committed, not the moment the command that made it returned.
            published = float(scalar("SELECT extract(epoch FROM max(created_at)) FROM edge_artifacts"))
            holds(2, max(0, published + STORE_LAG - 5 - time.time()), "lag under the limit")
            until(0, 45, "a stale store to be withdrawn")
            late = time.time() - published - STORE_LAG
            polls = [line.split('"time":"')[1][11:23] for line in sh("docker", "logs", "--since", str(int(published)), AGENT).stderr.splitlines() if "runtime candidate received" in line]
            print(f"   published at {time.strftime('%H:%M:%S', time.gmtime(published))}; the agent saw the new state at {polls[:12]}")
            assert late <= LIMIT, f"withdrawn {late:.1f}s after the lag limit"
            assert "store_stale" in statement()["reasons"], statement()
            (work / "runtime" / "generations").chmod(0o755)
            returned = back("the caught up host to return")
            print(f"6. a stale store was withdrawn {late:.1f} s after the {STORE_LAG} s limit passed, and returned {returned:.1f} s after it could apply")

            # 7. Drain through the control plane, and local maintenance while the control plane is away.
            scalar(f"UPDATE edges SET drained = true WHERE id = '{edge_id}' RETURNING 1")
            gone = until(0, 20, "a drained edge to be withdrawn")
            assert "requested" in statement()["reasons"], statement()
            sh("docker", "stop", NGINX)
            holds(0, 8, "a drain during a control outage")
            sh("docker", "start", NGINX)
            scalar(f"UPDATE edges SET drained = false WHERE id = '{edge_id}' RETURNING 1")
            back("the undrained edge")
            sh("docker", "stop", NGINX)
            sh("docker", "exec", AGENT, "/usr/local/bin/edge-agent", "--route-withdraw")
            until(0, LIMIT, "local maintenance to withdraw")
            sh("docker", "exec", AGENT, "/usr/local/bin/edge-agent", "--route-restore")
            back("the restored host")
            sh("docker", "start", NGINX)
            print(f"7. a drain withdrew the host in {gone:.1f} s and held through a control outage; the local switch worked without control")

            # 8. The control plane records what the host says.
            wait(lambda: scalar(f"SELECT capacity->'route_health'->>'state' FROM edges WHERE id = '{edge_id}'") == "serve", "the report to reach the control plane", 40)
            print("8. the control plane recorded the reported state")
        except BaseException:
            for container in (AGENT, SPEAKER, PEER):
                result = sh("docker", "logs", container, check=False)
                print(f"--- {container}\n{(result.stdout + result.stderr)[-3000:]}", file=sys.stderr)
            print(sh("docker", "exec", SPEAKER, "cat", "/tmp/speaker.log", check=False).stdout[-2000:], file=sys.stderr)
            print(sh("docker", "exec", PEER, "birdc", "show", "protocols", check=False).stdout, file=sys.stderr)
            raise
        finally:
            for container in containers:
                sh("docker", "rm", "-f", "-v", container, check=False)
            sh("docker", "network", "rm", NETWORK, check=False)
            sh("docker", "image", "rm", SPEAKER_IMAGE, check=False)


if __name__ == "__main__":
    main()
