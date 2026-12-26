#!/usr/bin/env python3
"""Two application nodes from the built images, a disposable PostgreSQL and Valkey, and the real gateway configuration.

One side plays the control node (databases, both Valkey instances, the gateway, core, web, Horizon, scheduler), the other
an application node that reaches them only through the listeners Fleet renders. The script keeps a panel session across
both nodes, kills the scheduler that holds the lease, then kills a whole node under steady requests, and counts failures.

Usage: CDNF_CORE_IMAGE=... CDNF_WEB_IMAGE=... python3 tests/e2e/application_nodes.py
Everything it creates is named with one random prefix and removed at the end.
"""
from __future__ import annotations

import base64
import html
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from cdnfoundry_fleet import application  # noqa: E402

CORE = os.environ.get("CDNF_CORE_IMAGE", "cdnf-appnode-core:e2e")
WEB = os.environ.get("CDNF_WEB_IMAGE", "cdnf-appnode-web:e2e")
RUN = "cdnf-appnodes-" + secrets.token_hex(3)
HOST = "control.localhost"
ADMIN = ("admin@example.test", "e2e-" + secrets.token_urlsafe(18))
NODES = {"control": "control-1", "app": "app-1"}


def compose_image(service: str) -> str:
    """The pinned image of a service of compose.prod.yml."""
    text = (ROOT / "compose.prod.yml").read_text(encoding="utf-8")
    block = text[text.index(f"\n  {service}:\n"):]
    return re.search(r"image: (\S+@sha256:[0-9a-f]{64})", block).group(1)


def horizon_memory() -> str:
    """Horizon gets the limit of compose.prod.yml: all its queue workers share it."""
    text = (ROOT / "compose.prod.yml").read_text(encoding="utf-8")
    return re.search(r"mem_limit: \$\{HORIZON_MEMORY:-(\d+m)\}", text).group(1)


def docker(*args: str, check: bool = True, stdin: str | None = None, timeout: int = 300) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, input=stdin, timeout=timeout, check=False)
    if check and done.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:6])} failed: {(done.stderr or done.stdout).strip()[-600:]}")
    return done.stdout.strip()


def name(part: str) -> str:
    return f"{RUN}-{part}"


def address(container: str) -> str:
    return docker("inspect", "-f", '{{(index .NetworkSettings.Networks "' + RUN + '").IPAddress}}', name(container))


def published(container: str, port: int) -> int:
    return int(docker("port", name(container), f"{port}/tcp").splitlines()[0].rsplit(":", 1)[1])


def wait(label: str, condition, seconds: int = 180, every: float = 1.0):
    deadline = time.monotonic() + seconds
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = condition()
            if value:
                return value
        except Exception as exc:  # retried until the deadline
            last = exc
        time.sleep(every)
    raise AssertionError(f"timed out waiting for {label}: {last}")


def healthy(container: str, *command: str) -> bool:
    return subprocess.run(["docker", "exec", name(container), *command], capture_output=True, timeout=60, check=False).returncode == 0


def environment(work: Path, node: str, kind: str) -> Path:
    values = {
        "APP_ENV": "production", "APP_DEBUG": "false", "APP_KEY": APP_KEY, "APP_URL": f"https://{HOST}",
        "SESSION_SECURE_COOKIE": "true", "CACHE_STORE": "redis", "SESSION_DRIVER": "redis", "QUEUE_CONNECTION": "redis",
        "DB_CONNECTION": "pgsql", "DB_HOST": "control-db", "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": DB_PASSWORD,
        "REDIS_HOST": "redis", "REDIS_CACHE_HOST": "cache", "REDIS_PASSWORD": REDIS_PASSWORD, "REDIS_CLIENT": "predis",
        "REDIS_PORT": "6379", "REDIS_CACHE_PORT": str(application.LISTENERS["cache"][0]) if kind == "application" else "6379",
        "CLICKHOUSE_URL": "http://127.0.0.1:1", "CLICKHOUSE_DATABASE": "cdnf", "OBJECT_STORE_ENABLED": "false",
        "DNS_DISTRIBUTION": "axfr", "LOG_CHANNEL": "stderr", "LOG_STACK": "stderr", "ACME_ENABLED": "false",
        "APPLICATION_NODE_NAME": node, "APPLICATION_NODE_KIND": kind, "CONTROL_NODE_NAME": "", "CONTROL_PEER_ADDRESSES": "",
    }
    path = work / f"{node}.env"
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    return path


APP_KEY = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode()
DB_PASSWORD, REDIS_PASSWORD = secrets.token_hex(16), secrets.token_hex(16)


def core_run(env: Path, container: str, *, networks: list[str], hosts: list[str], command: list[str], memory: str = "1g") -> None:
    """A core-image container with the production hardening: read-only root, its own storage."""
    args = ["run", "-d", "--name", name(container), "--network", RUN, "--env-file", str(env), "--read-only", "--cap-drop", "ALL",
            "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER", "--cap-add", "SETGID", "--cap-add", "SETUID",
            "--memory", memory, "--tmpfs", "/tmp", "--tmpfs", "/app/bootstrap/cache:rw,mode=1777", "-v", f"{name(container)}:/app/storage"]
    for host in hosts:
        args += ["--add-host", host]
    docker(*args, CORE, *command)
    for network, alias in (item.split(":") for item in networks):
        docker("network", "connect", "--alias", alias, network, name(container))


def start_node(work: Path, key: str, hosts: list[str]) -> None:
    node, kind = NODES[key], "control" if key == "control" else "application"
    env = environment(work, node, kind)
    docker("network", "create", name(f"{key}-fpm"))
    core_run(env, f"{key}-core", networks=[f"{name(key + '-fpm')}:core-fpm"], hosts=hosts, command=["php-fpm", "-F"])
    docker("run", "-d", "--name", name(f"{key}-web"), "--network", RUN, "-p", "127.0.0.1::8080", "--memory", "256m", WEB)
    docker("network", "connect", name(f"{key}-fpm"), name(f"{key}-web"))
    core_run(env, f"{key}-horizon", networks=[], hosts=hosts, command=["sh", "-c", "php artisan cdnf:control:guard && exec php artisan horizon"], memory=horizon_memory())
    core_run(env, f"{key}-scheduler", networks=[], hosts=hosts, command=["sh", "-c", "php artisan cdnf:control:guard && exec php artisan schedule:work"])
    if key == "control":
        docker("network", "connect", "--alias", "web", name("gateway-net"), name("control-web"))


class Client:
    """HTTPS to the gateway with its own certificate authority unchecked, or plain HTTP to one node as the gateway would call it."""

    def __init__(self, port: int, *, tls: bool) -> None:
        self.port, self.tls, self.cookies = port, tls, {}

    def request(self, method: str, path: str, body: str | None = None, headers: dict[str, str] | None = None) -> tuple[int, str]:
        sent = {"Host": HOST, **(headers or {})}
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if self.tls:
            context = ssl._create_unverified_context()
            connection = http.client.HTTPSConnection(HOST, self.port, timeout=15, context=context)
            connection.sock = context.wrap_socket(socket.create_connection(("127.0.0.1", self.port), timeout=15), server_hostname=HOST)
        else:
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            sent.update({"X-Forwarded-Proto": "https", "X-Forwarded-Host": HOST, "X-Forwarded-Port": "443"})
        try:
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            text = response.read().decode("utf-8", "replace")
            for header, value in response.getheaders():
                if header.lower() == "set-cookie":
                    key, _, rest = value.partition("=")
                    self.cookies[key] = rest.split(";", 1)[0]
            return response.status, text
        finally:
            connection.close()

    def sign_in(self) -> None:
        """The panel's own sign-in form, so the session is the one an administrator has."""
        status, page = self.request("GET", "/admin/login")
        assert status == 200, f"login page answered {status}"
        uri = re.search(r'data-update-uri="([^"]+)"', page).group(1)
        token = re.search(r'data-csrf="([^"]+)"', page).group(1)
        snapshots = [html.unescape(m) for m in re.findall(r'wire:snapshot="([^"]+)"', page)]
        names = [json.loads(s)["memo"]["name"] for s in snapshots]
        snapshot = next((s for s, component in zip(snapshots, names) if "login" in component.lower()), None)
        assert snapshot, f"no sign-in component on the login page: {names}"
        body = json.dumps({"_token": token, "components": [{"snapshot": snapshot, "updates": {"data.email": ADMIN[0], "data.password": ADMIN[1]},
                                                             "calls": [{"path": "", "method": "authenticate", "params": []}]}]})
        status, answer = self.request("POST", re.sub(r"^https?://[^/]+", "", uri), body, {"Content-Type": "application/json", "X-Livewire": "1", "X-CSRF-TOKEN": token})
        assert status == 200 and "redirect" in answer, f"sign-in answered {status}: {answer[:300]}"


def leader() -> str:
    cli = ["exec", "-e", f"REDISCLI_AUTH={REDIS_PASSWORD}", name("redis"), "valkey-cli"]
    keys = docker(*cli, "--scan", "--pattern", "*scheduler:leader").splitlines()
    return docker(*cli, "get", keys[0]).strip('"') if keys else ""


class Load:
    """Steady requests through the gateway from several clients; every answer that is not the expected one is a failure."""

    def __init__(self, port: int, cookies: dict[str, str], workers: int = 4, pause: float = 0.1) -> None:
        self.port, self.cookies, self.pause = port, cookies, pause
        self.stop = threading.Event()
        self.total = 0
        self.failures: list[tuple[float, str, str]] = []
        self.slowest = 0.0
        self.lock = threading.Lock()
        self.threads = [threading.Thread(target=self.run, daemon=True) for _ in range(workers)]

    def run(self) -> None:
        client = Client(self.port, tls=True)
        client.cookies = dict(self.cookies)
        turn = 0
        while not self.stop.is_set():
            path = ("/api/health", "/admin", "/admin/login")[turn % 3]
            turn += 1
            started = time.monotonic()
            try:
                status, _ = client.request("GET", path)
                # A signed-in session is sent on from the login page; a lost session would be sent to it from the panel.
                ok = status == (302 if path == "/admin/login" else 200)
                detail = f"{status}"
            except OSError as exc:
                ok, detail = False, repr(exc)
            with self.lock:
                self.total += 1
                self.slowest = max(self.slowest, time.monotonic() - started)
                if not ok:
                    self.failures.append((started, path, detail))
            self.stop.wait(self.pause)

    def __enter__(self) -> "Load":
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop.set()
        for thread in self.threads:
            thread.join(30)


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix=RUN))
    work.chmod(0o755)
    results: dict[str, object] = {}
    try:
        docker("network", "create", RUN)
        docker("network", "create", name("gateway-net"))
        docker("run", "-d", "--name", name("db"), "--network", RUN, "--network-alias", "control-db", "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf",
               "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}", "--tmpfs", "/var/lib/postgresql", "--memory", "768m", compose_image("control-db"))
        for alias in ("redis", "cache"):
            docker("run", "-d", "--name", name(alias), "--network", RUN, "--network-alias", alias, "--memory", "256m",
                   compose_image("redis"), "valkey-server", "--requirepass", REDIS_PASSWORD, "--save", "")
        wait("PostgreSQL", lambda: healthy("db", "pg_isready", "-h", "127.0.0.1", "-U", "cdnf"))
        env = environment(work, "control-1", "control")
        for command in (["php", "artisan", "migrate", "--force"], ["php", "artisan", "tinker", "--execute",
                        f"App\\Models\\User::query()->create(['name'=>'E2E','email'=>'{ADMIN[0]}','password'=>'{ADMIN[1]}','type'=>App\\Enums\\UserType::Admin]);"]):
            docker("run", "--rm", "--network", RUN, "--env-file", str(env), CORE, *command)

        # The listeners Fleet renders, in the image Fleet runs them in.
        config = work / "listeners.conf"
        config.write_text(application.listeners_config({}, ["control-db", "redis", "cache"]), encoding="utf-8")
        config.chmod(0o644)
        docker("run", "-d", "--name", name("listeners"), "--network", RUN, "--memory", "128m", "--read-only", "--tmpfs", "/var/cache/nginx",
               "--tmpfs", "/var/run", "--tmpfs", "/var/log/nginx", "-v", f"{config}:/etc/nginx/application-listeners.conf:ro",
               "--entrypoint", "nginx", WEB, "-c", "/etc/nginx/application-listeners.conf", "-g", "daemon off;")
        relay = address("listeners")

        start_node(work, "control", [])
        start_node(work, "app", [f"{service}={relay}" for service in ("control-db", "redis", "cache")])

        # The production Caddyfile, with the upstream list Fleet writes for one serving application node.
        allow = work / "allowlists"
        allow.mkdir()
        allow.chmod(0o755)
        state = {"features": {}, "nodes": {"control-1": {"name": "control-1", "role": "control", "enabled": True}, "app-1": {"name": "app-1", "role": "application", "enabled": True, "draining": False, "private_address": address("app-web")}}}
        (allow / "application-upstreams.caddy").write_text(application.upstreams_config(state), encoding="utf-8")
        for file in ("management-networks", "log-sources", "clickhouse-sources", "telemetry-log-sources"):
            (allow / f"{file}.caddy").write_text("remote_ip 0.0.0.0/0 ::/0\n", encoding="utf-8")
        docker("run", "-d", "--name", name("gateway"), "--network", name("gateway-net"), "-p", "127.0.0.1::443", "--memory", "256m",
               "-e", f"CONTROL_HOSTNAME={HOST}", "-e", "TELEMETRY_HOSTNAME=telemetry.localhost", "-e", "GRAFANA_HOSTNAME=http://grafana.localhost",
               "-e", "ACME_CONTACT_EMAIL=ops@example.test", "-e", "LOG_AUTH_TOKEN=unused",
               "-v", f"{ROOT / 'deploy/production/Caddyfile'}:/etc/caddy/Caddyfile:ro", "-v", f"{allow}:/etc/caddy/allowlists:ro", compose_image("caddy"))
        docker("network", "connect", RUN, name("gateway"))

        for key in NODES:
            port = published(f"{key}-web", 8080)
            wait(f"{key} web", lambda port=port: Client(port, tls=False).request("GET", "/api/health")[0] == 200)
            wait(f"{key} Horizon", lambda key=key: healthy(f"{key}-horizon", "php", "artisan", "cdnf:horizon:check"))
            wait(f"{key} scheduler", lambda key=key: healthy(f"{key}-scheduler", "php", "artisan", "cdnf:scheduler:check"), 240, 3)
        gateway = published("gateway", 443)
        wait("gateway", lambda: Client(gateway, tls=True).request("GET", "/api/health")[0] == 200)

        # One session, both nodes.
        session = Client(gateway, tls=True)
        session.sign_in()
        for key in NODES:
            direct = Client(published(f"{key}-web", 8080), tls=False)
            direct.cookies = dict(session.cookies)
            status, _ = direct.request("GET", "/admin")
            assert status == 200, f"the session is not known on {key}: {status}"
        results["session"] = "signed in through the gateway; the panel answers 200 with that session on both nodes"

        # The scheduler holder is killed: the other one takes the lease.
        first = wait("an elected scheduler", leader, 120)
        holder = next(key for key, node in NODES.items() if node == first)
        other = next(node for node in NODES.values() if node != first)
        with Load(gateway, session.cookies) as load:
            time.sleep(5)
            killed = time.monotonic()
            docker("kill", name(f"{holder}-scheduler"))
            wait("the lease to move", lambda: leader() == other, 150, 0.5)
            results["scheduler_takeover_seconds"] = round(time.monotonic() - killed, 1)
            beat = ["exec", "-e", "HOME=/tmp", name(f"{next(k for k, v in NODES.items() if v == other)}-core"), "php", "artisan", "tinker", "--execute",
                    "echo Illuminate\\Support\\Facades\\Cache::get('operations:scheduler_heartbeat');"]
            before = docker(*beat)
            wait("the new holder to run a due task", lambda: docker(*beat) > before, 150, 3)
            results["scheduled_work_resumed_seconds"] = round(time.monotonic() - killed, 1)
        results["scheduler_kill"] = {"holder": first, "requests": load.total, "failed": len(load.failures)}
        assert not load.failures, load.failures[:5]
        docker("start", name(f"{holder}-scheduler"))

        # A whole application node is lost under load.
        with Load(gateway, session.cookies) as load:
            time.sleep(8)
            killed = time.monotonic()
            docker("kill", *(name(f"app-{part}") for part in ("web", "core", "horizon", "scheduler")))
            time.sleep(30)
        failed = [(round(at - killed, 2), path, detail) for at, path, detail in load.failures]
        results["node_kill"] = {"requests": load.total, "failed": len(failed), "failures": failed[:10], "slowest_seconds": round(load.slowest, 1)}
        wait("the lease with the control node", lambda: leader() == NODES["control"], 150)
        state = docker("inspect", "--format", "{{.State.Running}} {{.State.OOMKilled}}", name("control-horizon"))
        assert state == "true false", f"Horizon on the control node: running, out of memory = {state}"
        peak = docker("exec", name("control-horizon"), "cat", "/sys/fs/cgroup/memory.peak")
        results["control_horizon_peak_memory_mib"] = round(int(peak) / 1048576)
        results["control_horizon_memory_limit"] = horizon_memory()
        # The peak counts reclaimable file cache too. A worker the kernel killed is restarted by Horizon, so count the kills.
        cgroup = dict(line.split() for line in docker("exec", name("control-horizon"), "cat", "/sys/fs/cgroup/memory.stat", "/sys/fs/cgroup/memory.events").splitlines())
        results["control_horizon_anonymous_memory_mib"] = round(int(cgroup["anon"]) / 1048576)
        results["control_horizon_out_of_memory_kills"] = int(cgroup["oom_kill"])
        results["control_horizon_file_cache_mib"] = round(int(cgroup["file"]) / 1048576)
        results["control_horizon_times_at_limit"] = int(cgroup["max"])
        results["control_horizon_php_processes"] = int(docker("exec", name("control-horizon"), "sh", "-c", "grep -l '^php' /proc/[0-9]*/comm | wc -l"))
        assert cgroup["oom_kill"] == "0", "the kernel killed a Horizon worker for memory"
        assert healthy("control-horizon", "php", "artisan", "cdnf:horizon:check")
        assert not healthy("app-horizon", "true")

        print(json.dumps(results, indent=2))
        assert len(failed) == 0, "requests failed while a node was lost"
        print("PASS")
    except BaseException:
        print(json.dumps(results, indent=2))
        for part in ("control-horizon", "control-core", "app-core", "control-scheduler", "app-scheduler", "app-horizon", "gateway", "listeners"):
            done = subprocess.run(["docker", "logs", "--tail", "15", name(part)], capture_output=True, text=True, check=False)
            print(f"--- {part}\n{done.stdout[-2000:]}{done.stderr[-2000:]}", file=sys.stderr)
        raise
    finally:
        containers = [c for c in docker("ps", "-aq", "--filter", f"name={RUN}-", check=False).split() if c]
        if containers:
            docker("rm", "-f", *containers, check=False)
        for volume in docker("volume", "ls", "-q", "--filter", f"name={RUN}-", check=False).split():
            docker("volume", "rm", volume, check=False)
        for network in docker("network", "ls", "-q", "--filter", f"name={RUN}", check=False).split():
            docker("network", "rm", network, check=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
