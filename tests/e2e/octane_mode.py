#!/usr/bin/env python3
"""The optional Octane mode from the built images, with a disposable PostgreSQL, PgBouncer and two Valkey instances.

Octane serves the panels and the API behind the web image's Octane configuration while PHP-FPM keeps running beside it.
The script signs in through the panel, alternates two users over the same workers, changes a platform setting, uploads a
file, streams an export, loses ClickHouse, restarts PostgreSQL, PgBouncer and both Valkey instances, recycles the workers,
stops Octane while a request is running, and switches the web server back to PHP-FPM.

Usage: CDNF_CORE_IMAGE=... CDNF_WEB_IMAGE=... CDNF_CONTROL_DB_IMAGE=... python3 tests/e2e/octane_mode.py
Everything it creates is named with one random prefix and removed at the end.
"""
from __future__ import annotations

import base64
import concurrent.futures
import html
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from cdnfoundry_fleet.database_cluster import pgbouncer_config, users_file  # noqa: E402

CORE = os.environ.get("CDNF_CORE_IMAGE", "cdnf-octane-core:e2e")
WEB = os.environ.get("CDNF_WEB_IMAGE", "cdnf-octane-web:e2e")
POOLER = os.environ.get("CDNF_CONTROL_DB_IMAGE", "cdnf-octane-control-db:e2e")
RUN = "cdnf-octane-" + secrets.token_hex(3)
HOST = "control.localhost"
ADMIN = ("admin@example.test", "e2e-" + secrets.token_urlsafe(18))
USERS = {"first": "first@example.test", "second": "second@example.test"}
APP_KEY = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode()
DB_PASSWORD, REDIS_PASSWORD = secrets.token_hex(16), secrets.token_hex(16)


def compose_image(service: str) -> str:
    """The pinned image of a service of compose.prod.yml."""
    text = (ROOT / "compose.prod.yml").read_text(encoding="utf-8")
    block = text[text.index(f"\n  {service}:\n"):]
    return re.search(r"image: (\S+@sha256:[0-9a-f]{64})", block).group(1)


def docker(*args: str, check: bool = True, stdin: str | None = None, timeout: int = 300) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, input=stdin, timeout=timeout, check=False)
    if check and done.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:6])} failed: {(done.stderr or done.stdout).strip()[-800:]}")
    return done.stdout.strip()


def name(part: str) -> str:
    return f"{RUN}-{part}"


def wait(label: str, condition, seconds: int = 120, every: float = 0.5):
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


def published(container: str, port: int) -> int:
    return int(docker("port", name(container), f"{port}/tcp").splitlines()[0].rsplit(":", 1)[1])


def psql(sql: str) -> str:
    return docker("exec", name("db"), "psql", "-U", "cdnf", "-d", "cdnf", "-h", "127.0.0.1", "-tAc", sql)


def set_read_limit(value: int) -> None:
    psql("update system_settings set \"values\" = jsonb_set(\"values\"::jsonb, '{account_reads_per_minute}', '%d'), revision = revision + 1 where \"group\" = 'rate_limits'" % value)


def artisan(env: Path, code: str) -> str:
    return docker("exec", "-u", "www-data", "-e", "HOME=/tmp", name("core"), "php", "artisan", "tinker", "--execute", code)


class Client:
    def __init__(self, port: int) -> None:
        self.port, self.cookies, self.token = port, {}, None

    def request(self, method: str, path: str, body: str | bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, str, dict[str, str]]:
        sent = {"Host": HOST, "X-Forwarded-Proto": "https", "X-Forwarded-Host": HOST, "X-Forwarded-Port": "443", **(headers or {})}
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if self.token:
            sent.setdefault("Authorization", f"Bearer {self.token}")
            sent.setdefault("Accept", "application/json")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=90)
        try:
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            text = response.read().decode("utf-8", "replace")
            received = {}
            for header, value in response.getheaders():
                received[header.lower()] = value
                if header.lower() == "set-cookie":
                    key, _, rest = value.partition("=")
                    self.cookies[key] = rest.split(";", 1)[0]
            return response.status, text, received
        finally:
            connection.close()

    def sign_in(self, email: str, password: str, panel: str = "/admin") -> None:
        """The panel's own Livewire sign-in form, with its CSRF token and session cookie."""
        status, page, _ = self.request("GET", f"{panel}/login")
        assert status == 200, f"login page answered {status}"
        uri = re.search(r'data-update-uri="([^"]+)"', page).group(1)
        token = re.search(r'data-csrf="([^"]+)"', page).group(1)
        snapshots = [html.unescape(m) for m in re.findall(r'wire:snapshot="([^"]+)"', page)]
        snapshot = next(s for s in snapshots if "login" in json.loads(s)["memo"]["name"].lower())
        body = json.dumps({"_token": token, "components": [{"snapshot": snapshot, "updates": {"data.email": email, "data.password": password},
                                                             "calls": [{"path": "", "method": "authenticate", "params": []}]}]})
        status, answer, _ = self.request("POST", re.sub(r"^https?://[^/]+", "", uri), body, {"Content-Type": "application/json", "X-Livewire": "1", "X-CSRF-TOKEN": token})
        assert status == 200 and "redirect" in answer, f"sign-in answered {status}: {answer[:300]}"


def core_run(env: Path, container: str, *, command: list[str], alias: str | None = None, extra: list[str] | None = None) -> None:
    """A core-image container with the production hardening: read-only root and its own tmpfs, storage shared by all."""
    args = ["run", "-d", "--name", name(container), "--network", name("net"), "--env-file", str(env), "--read-only", "--cap-drop", "ALL",
            "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER", "--cap-add", "SETGID", "--cap-add", "SETUID",
            "--memory", "1g", "--pids-limit", "128", "--tmpfs", "/tmp", "--tmpfs", "/app/bootstrap/cache:rw,mode=1777", "-v", f"{name('storage')}:/app/storage",
            *(["--network-alias", alias] if alias else []), *(extra or [])]
    docker(*args, CORE, *command)


def start_web(mode: str) -> None:
    docker("rm", "-f", name("web"), check=False)
    command = [] if mode == "fpm" else ["nginx", "-c", "/etc/nginx/cdnf/octane.conf", "-g", "daemon off;"]
    docker("run", "-d", "--name", name("web"), "--network", name("net"), "-p", "127.0.0.1::8080", "--memory", "256m", WEB, *command)


def web_client() -> Client:
    return Client(published("web", 8080))


def serving() -> None:
    wait("the web server to reach the application", lambda: web_client().request("GET", "/up")[0] == 200)


def api(user: str, tokens: dict[str, str], path: str) -> tuple[int, str, dict[str, str]]:
    client = web_client()
    client.token = tokens[user]
    return client.request("GET", path)


def domains(user: str, tokens: dict[str, str]) -> list[str]:
    status, body, _ = api(user, tokens, "/api/domains")
    assert status == 200, f"{user}: {status} {body[:200]}"
    return [row["name"] for row in json.loads(body)["data"]]


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix=RUN))
    work.chmod(0o755)
    results: dict[str, object] = {}
    try:
        docker("network", "create", name("net"))
        docker("run", "-d", "--name", name("db"), "--network", name("net"), "--network-alias", "control-db", "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf",
               "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}", "-v", f"{name('pgdata')}:/var/lib/postgresql", "--memory", "768m", compose_image("control-db"))
        for alias in ("redis", "cache"):
            docker("run", "-d", "--name", name(alias), "--network", name("net"), "--network-alias", alias, "--memory", "256m", "-v", f"{name(alias + '-data')}:/data",
                   compose_image("redis"), "valkey-server", "--requirepass", REDIS_PASSWORD, "--appendonly", "yes")
        wait("PostgreSQL", lambda: subprocess.run(["docker", "exec", name("db"), "pg_isready", "-h", "127.0.0.1", "-U", "cdnf"], capture_output=True, check=False).returncode == 0)
        (work / "pgbouncer.ini").write_text(pgbouncer_config(), encoding="utf-8")
        (work / "users.txt").write_text(users_file("cdnf", DB_PASSWORD), encoding="utf-8")
        for file in work.iterdir():
            file.chmod(0o644)
        docker("run", "-d", "--name", name("pooler"), "--network", name("net"), "--network-alias", "db-pooler", "--memory", "256m",
               "-v", f"{work}/pgbouncer.ini:/etc/pgbouncer/pgbouncer.ini:ro", "-v", f"{work}/users.txt:/etc/pgbouncer/users.txt:ro",
               POOLER, "pgbouncer", "/etc/pgbouncer/pgbouncer.ini")

        env = work / "app.env"
        env.write_text("".join(f"{k}={v}\n" for k, v in {
            "APP_ENV": "production", "APP_DEBUG": "false", "APP_KEY": APP_KEY, "APP_URL": f"https://{HOST}", "SESSION_SECURE_COOKIE": "false",
            "CACHE_STORE": "redis", "SESSION_DRIVER": "redis", "QUEUE_CONNECTION": "redis",
            "DB_CONNECTION": "pgsql", "DB_HOST": "db-pooler", "DB_POOLED": "true", "DB_DIRECT_HOST": "control-db", "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": DB_PASSWORD,
            "REDIS_HOST": "redis", "REDIS_CACHE_HOST": "cache", "REDIS_PASSWORD": REDIS_PASSWORD, "REDIS_CLIENT": "predis",
            # Nothing listens here, so every analytics screen and API runs in its outage path.
            "CLICKHOUSE_URL": "http://127.0.0.1:1", "CLICKHOUSE_DATABASE": "cdnf", "OBJECT_STORE_ENABLED": "false",
            "DNS_DISTRIBUTION": "axfr", "LOG_CHANNEL": "stderr", "LOG_STACK": "stderr", "ACME_ENABLED": "false",
            # The docker bridge is not a trusted proxy here, so a forged forwarded address must be ignored.
            "TRUSTED_PROXIES": "192.0.2.1",
        }.items()), encoding="utf-8")
        docker("volume", "create", name("storage"))
        docker("run", "--rm", "--network", name("net"), "--env-file", str(env), "-e", "DB_HOST=control-db", "-e", "DB_POOLED=false", "-v", f"{name('storage')}:/app/storage", CORE,
               "php", "artisan", "migrate", "--force")

        core_run(env, "core", command=["php-fpm", "-F"], alias="core-fpm")
        core_run(env, "octane", command=["cdnf-octane"], alias="octane-app", extra=["-e", "OCTANE_LISTEN_ALIAS=octane-app", "-e", "CDNF_APPLICATION_SERVER=octane", "--stop-signal", "SIGTERM"])
        wait("the tools container", lambda: docker("exec", name("core"), "php", "-v", check=False))
        tokens = json.loads(artisan(env, f"""
$admin = App\\Models\\User::query()->create(['name'=>'Admin','email'=>'{ADMIN[0]}','password'=>'{ADMIN[1]}','type'=>App\\Enums\\UserType::Admin]);
$tokens = ['admin' => $admin->createToken('e2e')->plainTextToken];
foreach (['first' => '{USERS['first']}', 'second' => '{USERS['second']}'] as $key => $email) {{
    $user = App\\Models\\User::query()->create(['name'=>ucfirst($key),'email'=>$email,'password'=>'{ADMIN[1]}','type'=>App\\Enums\\UserType::User]);
    $domain = App\\Models\\Domain::query()->create(['name'=>$key.'.example.test','display_name'=>$key,'lifecycle_state'=>App\\Enums\\DomainLifecycleState::Active,'nameservers_verified_at'=>now()]);
    $domain->users()->attach($user);
    $tokens[$key] = $user->createToken('e2e')->plainTextToken;
    $tokens[$key.'_domain'] = (string) $domain->id;
}}
echo json_encode($tokens);""").splitlines()[-1])

        # The reads below are far more than one account may make a minute by default.
        set_read_limit(10000)

        start_web("octane")
        serving()
        processes = docker("top", name("octane"), "-eo", "pid,args")
        assert "swoole" in processes and "php-fpm" not in processes, processes
        # Five request workers and no task workers, whatever the number of CPUs of the host.
        assert "task worker" not in processes and processes.count("swoole") <= 8, processes
        assert "php-fpm" in docker("top", name("core"), "-eo", "pid,args")
        results["server"] = "Octane on Swoole answers; PHP-FPM keeps running in core"
        assert web_client().request("GET", "/edge/v1/anything")[0] == 404
        assert web_client().request("GET", "/index.php")[0] in (200, 302, 404)

        # Panel session, CSRF, and a forged forwarded address from a client that is no trusted proxy.
        session = web_client()
        session.sign_in(*ADMIN)
        for path in ("/admin", "/admin/domains", "/admin/telemetry"):
            status, page, _ = session.request("GET", path, headers={"X-Forwarded-For": "203.0.113.9"})
            assert status == 200, f"{path} answered {status}"
        status, _, _ = session.request("POST", "/admin/logout", "", {"Content-Type": "application/x-www-form-urlencoded"})
        assert status == 419, f"a post without the CSRF token answered {status}"
        address = psql("select ip_address from audit_logs where action = 'auth.login' order by id desc limit 1")
        assert address and not address.startswith("203.0.113.") and address != docker("inspect", "-f", '{{(index .NetworkSettings.Networks "' + name("net") + '").IPAddress}}', name("web")), address
        results["session"] = f"signed in, pages 200, CSRF enforced, client address recorded as under PHP-FPM ({address})"

        # ClickHouse is down: the analytics API says so, twice through the same workers.
        for _ in range(2):
            status, body, _ = api("first", tokens, f"/api/domains/{tokens['first_domain']}/analytics/summary")
            assert status == 503 and "analytics_unavailable" in body, f"{status} {body[:200]}"
        results["clickhouse_outage"] = "pages 200, analytics API 503 analytics_unavailable"

        # Users alternate over the same five workers, concurrently; none sees the other's domain.
        def one(turn: int) -> None:
            user = ("first", "second")[turn % 2]
            assert domains(user, tokens) == [f"{user}.example.test"], user
            status = api(user, tokens, "/api/admin/system/settings")[0]
            assert status == 403, status
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            list(pool.map(one, range(200)))
        assert web_client().request("GET", "/api/domains", headers={"Accept": "application/json"})[0] == 401
        pages = {}
        for user in ("first", "second"):
            client = web_client()
            client.sign_in(USERS[user], ADMIN[1], "/app")
            pages[user] = client
        for _ in range(10):
            for user, other in (("first", "second"), ("second", "first")):
                status, page, _ = pages[user].request("GET", "/app/domains")
                assert status == 200 and f"{user}.example.test" in page and f"{other}.example.test" not in page and USERS[other] not in page, (user, status)
        results["isolation"] = "200 alternating API requests and 20 panel pages: no other user's data, admin API 403, no token 401"

        # A platform setting another process changes is used by the next request.
        def limit() -> str:
            return api("first", tokens, "/api/domains")[2].get("x-ratelimit-limit", "")
        before = limit()
        set_read_limit(4321)
        assert before != "4321" and limit() == "4321", (before, limit())
        results["settings"] = f"rate limit {before} to 4321 on the next request"

        # A streamed CSV export and a Livewire upload.
        status, body, headers = api("first", tokens, f"/api/domains/{tokens['first_domain']}/usage/export?format=csv")
        assert status == 200 and "text/csv" in headers.get("content-type", ""), f"{status} {body[:200]}"
        # Livewire checks a relative signature, so it is signed the same way here.
        upload = artisan(env, "echo Illuminate\\Support\\Facades\\URL::temporarySignedRoute('livewire.upload-file', now()->addMinutes(5), [], false);").splitlines()[-1]
        boundary = "e2e" + secrets.token_hex(8)
        content = "-----BEGIN CERTIFICATE-----\n" + "A" * 4000 + "\n"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[]\"; filename=\"site.pem\"\r\nContent-Type: application/x-pem-file\r\n\r\n{content}\r\n--{boundary}--\r\n")
        # Signing in replaced the session and its CSRF token; take the one of a signed-in page.
        csrf = re.search(r'data-csrf="([^"]+)"', session.request("GET", "/admin")[1]).group(1)
        status, answer, _ = session.request("POST", upload, body.encode(), {"Content-Type": f"multipart/form-data; boundary={boundary}", "X-CSRF-TOKEN": csrf, "Accept": "application/json"})
        assert status == 200, f"upload answered {status}: {answer[:300]}"
        stored = json.loads(answer)["paths"][0].rsplit("/", 1)[-1]  # the answer is signature:/file name
        size = docker("exec", name("core"), "sh", "-c", f"wc -c < \"$(find /app/storage -name '{stored}' | head -1)\"")
        assert int(size) == len(content), size
        results["streaming_upload"] = f"CSV export streamed; upload stored ({size} bytes)"

        # PostgreSQL and PgBouncer restarts, then both Valkey instances: the first requests after them succeed.
        def all_answer(label: str) -> None:
            statuses = [api("first", tokens, "/api/domains")[0] for _ in range(15)] + [session.request("GET", "/admin")[0] for _ in range(5)]
            assert set(statuses) == {200}, (label, statuses)
        for part in ("db", "pooler"):
            docker("restart", name(part))
            wait(f"the database after {part}", lambda: api("first", tokens, "/api/domains")[0] == 200)
            all_answer(part)
        docker("stop", name("db"))
        assert api("first", tokens, "/api/domains")[0] >= 500
        docker("start", name("db"))
        wait("the database again", lambda: api("first", tokens, "/api/domains")[0] == 200)
        all_answer("stopped database")
        docker("restart", name("redis"), name("cache"))
        wait("Valkey", lambda: docker("exec", "-e", f"REDISCLI_AUTH={REDIS_PASSWORD}", name("redis"), "valkey-cli", "ping", check=False) == "PONG")
        time.sleep(1)
        all_answer("Valkey")
        results["reconnect"] = "20 of 20 requests answered after PostgreSQL, PgBouncer and Valkey restarts; 5xx only while PostgreSQL was stopped"

        # Workers are replaced after 500 requests each without a failed request; memory stays within the limit.
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            statuses = list(pool.map(lambda _: web_client().request("GET", "/up")[0], range(3200)))
        assert statuses.count(200) == len(statuses), {s: statuses.count(s) for s in set(statuses)}
        all_answer("recycling")
        results["recycling"] = f"{len(statuses)} requests, every worker replaced, none failed"
        results["memory"] = docker("stats", "--no-stream", "--format", "{{.MemUsage}}", name("octane"))
        anon = int(re.search(r"^anon (\d+)", docker("exec", name("octane"), "cat", "/sys/fs/cgroup/memory.stat"), re.M).group(1))
        assert anon < 768 * 1024 * 1024, f"workers hold {anon} bytes of the 1 GiB limit"

        # A request that never ends is cut off after 60 seconds and its worker replaced.
        def workers() -> set[str]:
            return {line.split()[0] for line in docker("top", name("octane"), "-eo", "pid,args").splitlines() if "swoole" in line}
        before = workers()
        lock = subprocess.Popen(["docker", "exec", name("db"), "psql", "-U", "cdnf", "-d", "cdnf", "-h", "127.0.0.1", "-c",
                                 "begin; lock table domains in access exclusive mode; select pg_sleep(75); commit;"], stdout=subprocess.DEVNULL)
        time.sleep(1)
        started = time.monotonic()
        status = api("first", tokens, "/api/domains")[0]
        assert status in (502, 504) and time.monotonic() - started < 70, (status, time.monotonic() - started)
        wait("a new worker", lambda: workers() - before, 30)
        lock.wait(60)
        all_answer("runaway request")
        results["request_limit"] = f"a blocked request answered {status} after 60 s, its worker was replaced and every later request answered"

        # Stopping Octane (a deploy) finishes the request that is running.
        lock = subprocess.Popen(["docker", "exec", name("db"), "psql", "-U", "cdnf", "-d", "cdnf", "-h", "127.0.0.1", "-c",
                                 "begin; lock table domains in access exclusive mode; select pg_sleep(6); commit;"], stdout=subprocess.DEVNULL)
        time.sleep(1)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            running = pool.submit(api, "first", tokens, "/api/domains")
            time.sleep(1)
            started = time.monotonic()
            stopping = pool.submit(docker, "stop", "--time", "75", name("octane"))
            status, body, _ = running.result(60)
            stopping.result(90)
        lock.wait(30)
        assert status == 200 and "first.example.test" in body, f"the running request answered {status}: {body[:200]}"
        assert time.monotonic() - started < 30, "the stop waited for more than the running request"
        results["graceful_stop"] = f"the request running at stop answered 200; the container stopped {round(time.monotonic() - started, 1)} s later"

        # Back to PHP-FPM: the same session works.
        start_web("fpm")
        serving()
        session.port = published("web", 8080)
        assert session.request("GET", "/admin")[0] == 200
        results["switch_back"] = "the web server serves PHP-FPM again and the session is still signed in"
        print(json.dumps(results, indent=2))
        print("PASS")
    except BaseException:
        print(json.dumps(results, indent=2))
        for part in ("octane", "web", "core", "pooler"):
            done = subprocess.run(["docker", "logs", "--tail", "25", name(part)], capture_output=True, text=True, check=False)
            print(f"--- {part}\n{done.stdout[-3000:]}{done.stderr[-3000:]}", file=sys.stderr)
        raise
    finally:
        containers = [c for c in docker("ps", "-aq", "--filter", f"name={RUN}-", check=False).split() if c]
        if containers:
            docker("rm", "-f", "-v", *containers, check=False)
        for volume in docker("volume", "ls", "-q", "--filter", f"name={RUN}-", check=False).split():
            docker("volume", "rm", volume, check=False)
        docker("network", "rm", name("net"), check=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
