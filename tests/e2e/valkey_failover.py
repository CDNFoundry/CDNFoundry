#!/usr/bin/env python3
"""Measures automatic failover of the queue Valkey with three members, three Sentinels and a router, under real Laravel jobs.

Real containers: the pinned Valkey image (one primary, two replicas, three Sentinels), HAProxy from the control database
image as the router that answers under the name the application already uses, and the production core image dispatching
and processing queued jobs with Laravel's Redis queue. Two processes also take the scheduler lease as two schedulers do.
In each scenario the primary is killed, frozen, cut off from everything, or cut off from its replicas and Sentinels only.
Every job is counted in a separate ledger.

Usage: CDNF_CORE_IMAGE=... CDNF_CONTROL_DB_IMAGE=... python3 tests/e2e/valkey_failover.py [--scenario kill] [--runs 1]
This is a measurement of a design that Fleet does not install. Everything it creates has one random prefix and is removed.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE = os.environ.get("CDNF_CORE_IMAGE", "ghcr.io/cdnfoundry/cdnfoundry-core:ha-test")
ROUTER = os.environ.get("CDNF_CONTROL_DB_IMAGE", "ghcr.io/cdnfoundry/cdnfoundry-control-db:ha-test")
RUN = "cdnf-vkfo-" + secrets.token_hex(3)
PASSWORD = secrets.token_urlsafe(18)
APP_KEY = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode()
SCENARIOS = ("kill", "freeze", "partition", "isolate")
MEMBERS = ("v1", "v2", "v3")
DOWN_AFTER_MS = 5000
MAX_LAG_SECONDS = 3
RETRY_AFTER = 10

# Dispatches and processes jobs with the application's own queue; each mode is one long-running container.
DRIVER = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$kernel = $app->make(Illuminate\Contracts\Console\Kernel::class);
$kernel->bootstrap();

function ledger(): Predis\Client { static $c; return $c ??= new Predis\Client(['host' => 'ledger', 'read_write_timeout' => 5]); }

class ProofJob implements Illuminate\Contracts\Queue\ShouldQueue
{
    use Illuminate\Foundation\Bus\Dispatchable, Illuminate\Queue\InteractsWithQueue, Illuminate\Bus\Queueable;
    public function __construct(public int $id) {}
    public function handle(): void { usleep(20000); ledger()->hincrby('runs', (string) $this->id, 1); }
}

[$mode, $name] = [$argv[1], $argv[2] ?? ''];
if ($mode === 'dispatch') {
    for ($id = 0; ! ledger()->get('stop'); $id++) {
        try {
            ProofJob::dispatch($id)->onConnection('redis')->onQueue('proof');
            ledger()->hset('acked', (string) $id, (string) microtime(true));
        } catch (Throwable $e) {
            ledger()->rpush('refused', microtime(true).' '.substr($e->getMessage(), 0, 120));
            app('redis')->purge('default');
        }
        usleep(20000);
    }
} elseif ($mode === 'work') {
    while (true) {
        try {
            $kernel->call('queue:work', ['connection' => 'redis', '--queue' => 'proof', '--sleep' => 0.1, '--tries' => 0, '--max-time' => 2]);
        } catch (Throwable $e) {
            app('redis')->purge('default');
            usleep(200000);
        }
    }
} elseif ($mode === 'lead') {
    config(['cluster.node' => $name, 'cluster.scheduler_lease_seconds' => 6]);
    while (true) {
        $at = microtime(true);
        try {
            // The same two calls as App\Support\Cluster::leads(), with the answer of the server counted only when it came back.
            $lock = Illuminate\Support\Facades\Cache::lock(App\Support\Cluster::LEASE, 6, $name);
            if ($lock->get() || $lock->refresh(6)) {
                ledger()->rpush('leader', json_encode(['node' => $name, 'from' => $at, 'to' => microtime(true)]));
            }
        } catch (Throwable $e) {
            app('redis')->purge('default');
        }
        usleep(300000);
    }
}
"""


def docker(*args: str, check: bool = True, timeout: int = 120) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False)
    if check and done.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:6])} failed: {(done.stderr or done.stdout).strip()[-600:]}")
    return done.stdout.strip()


def image(service: str) -> str:
    text = (ROOT / "compose.prod.yml").read_text(encoding="utf-8")
    return re.search(r"image: (\S+@sha256:[0-9a-f]{64})", text[text.index(f"\n  {service}:\n"):]).group(1)


def name(part: str) -> str:
    return f"{RUN}-{part}"


def wait(label: str, condition, seconds: float = 60, every: float = 0.5):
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


def valkey(part: str, *command: str, port: int = 6379) -> str:
    return docker("exec", "-e", f"REDISCLI_AUTH={PASSWORD}", name(part), "valkey-cli", "-p", str(port), *command, check=False)


def ledger(*command: str) -> str:
    return docker("exec", name("ledger"), "valkey-cli", *command)


def router_config() -> str:
    """A connection goes to the member that says it is the primary and still has a replica."""
    servers = "".join(f"  server {member} {member}:6379 check\n" for member in MEMBERS)
    return f"""global
  maxconn 4000
  log stdout format raw local0 notice
defaults
  mode tcp
  log global
  timeout connect 2s
  timeout client 1h
  timeout server 1h
  timeout check 2s
resolvers docker
  nameserver dns 127.0.0.11:53
  hold valid 2s
listen valkey
  bind *:6379
  option tcp-check
  tcp-check send AUTH\\ {PASSWORD}\\r\\n
  tcp-check expect string +OK
  tcp-check send info\\ replication\\r\\n
  tcp-check expect rstring role:master\\r\\nconnected_slaves:[1-9]
  default-server inter 1s fastinter 500ms downinter 500ms fall 2 rise 1 on-marked-down shutdown-sessions resolvers docker init-addr libc,none
{servers}"""


class Lab:
    def __init__(self) -> None:
        self.work = Path(tempfile.mkdtemp(prefix=RUN))
        self.work.chmod(0o755)
        self.peer, self.front = name("peer"), name("front")

    def start(self) -> None:
        docker("network", "create", self.peer)
        docker("network", "create", self.front)
        docker("run", "-d", "--name", name("ledger"), "--network", self.front, "--network-alias", "ledger", "--memory", "128m", image("redis"))
        docker("run", "-d", "--name", name("cache"), "--network", self.front, "--network-alias", "cache", "--memory", "128m",
               image("redis"), "valkey-server", "--requirepass", PASSWORD, "--save", "")
        for index, member in enumerate(MEMBERS):
            replica = ["--replicaof", "v1", "6379"] if index else []
            docker("create", "--name", name(member), "--network", self.peer, "--network-alias", member, "--memory", "256m", "--cpus", "1",
                   image("redis"), "valkey-server", "--requirepass", PASSWORD, "--masterauth", PASSWORD, "--appendonly", "yes",
                   "--maxmemory", "128mb", "--maxmemory-policy", "noeviction", "--replica-announce-ip", member,
                   "--min-replicas-to-write", "1", "--min-replicas-max-lag", str(MAX_LAG_SECONDS), "--repl-timeout", "5", *replica)
            docker("network", "connect", "--alias", member, self.front, name(member))
            docker("start", name(member))
        wait("two replicas", lambda: "connected_slaves:2" in valkey("v1", "info", "replication"))
        for index in (1, 2, 3):
            config = self.work / f"sentinel-{index}.conf"
            config.write_text("port 26379\nsentinel resolve-hostnames yes\nsentinel announce-hostnames yes\n"
                              f"sentinel monitor queue v1 6379 2\nsentinel auth-pass queue {PASSWORD}\n"
                              f"sentinel down-after-milliseconds queue {DOWN_AFTER_MS}\nsentinel failover-timeout queue 30000\n"
                              "sentinel parallel-syncs queue 1\n", encoding="utf-8")
            config.chmod(0o666)  # Sentinel rewrites its own file
            docker("run", "-d", "--name", name(f"s{index}"), "--network", self.peer, "--memory", "64m", "-v", f"{self.work}:/conf",
                   "--user", "0", "--entrypoint", "valkey-sentinel", image("redis"), f"/conf/sentinel-{index}.conf")
        wait("three Sentinels", lambda: all("num-other-sentinels\n2" in valkey(f"s{i}", "sentinel", "master", "queue", port=26379) for i in (1, 2, 3)))
        router = self.work / "haproxy.cfg"
        router.write_text(router_config(), encoding="utf-8")
        router.chmod(0o644)
        docker("run", "-d", "--name", name("router"), "--network", self.front, "--network-alias", "redis", "--memory", "128m",
               "-v", f"{router}:/etc/haproxy.cfg:ro", "--entrypoint", "haproxy", ROUTER, "-W", "-db", "-f", "/etc/haproxy.cfg")
        driver = self.work / "driver.php"
        driver.write_text(DRIVER, encoding="utf-8")
        driver.chmod(0o644)
        wait("the router", lambda: "PONG" in docker("exec", "-e", f"REDISCLI_AUTH={PASSWORD}", name("ledger"), "valkey-cli", "-h", "redis", "ping", check=False))
        for part, arguments in (("lead-a", ["lead", "node-a"]), ("lead-b", ["lead", "node-b"]), ("work-1", ["work"]), ("work-2", ["work"]), ("dispatch", ["dispatch"])):
            docker("run", "-d", "--name", name(part), "--network", self.front, "--memory", "384m", "--cpus", "1", "--restart", "unless-stopped",
                   "-v", f"{driver}:/tmp/driver.php:ro", "-e", "APP_ENV=production", "-e", f"APP_KEY={APP_KEY}", "-e", "LOG_CHANNEL=stderr",
                   "-e", "CACHE_STORE=redis", "-e", "QUEUE_CONNECTION=redis", "-e", "REDIS_CLIENT=predis", "-e", "REDIS_HOST=redis",
                   "-e", "REDIS_CACHE_HOST=cache", "-e", f"REDIS_PASSWORD={PASSWORD}", "-e", f"REDIS_QUEUE_RETRY_AFTER={RETRY_AFTER}",
                   "-e", "DB_CONNECTION=sqlite", "-e", "DB_DATABASE=:memory:", "--entrypoint", "php", CORE, "/tmp/driver.php", *arguments)
        wait("jobs being processed", lambda: int(ledger("hlen", "runs") or 0) > 50, 90)

    def primary(self) -> str:
        answer = valkey("s1", "sentinel", "get-master-addr-by-name", "queue", port=26379).split("\n")[0]
        return answer if answer in MEMBERS else ""

    def fail(self, scenario: str, member: str) -> None:
        if scenario == "kill":
            docker("kill", name(member))
        elif scenario == "freeze":
            docker("pause", name(member))
        elif scenario == "partition":
            docker("network", "disconnect", self.peer, name(member))
            docker("network", "disconnect", self.front, name(member))
        else:  # isolate: the router still reaches it, its replicas and the Sentinels do not
            docker("network", "disconnect", self.peer, name(member))

    def heal(self, scenario: str, member: str) -> None:
        if scenario == "kill":
            docker("start", name(member))
        elif scenario == "freeze":
            docker("unpause", name(member))
        else:
            if scenario == "partition":
                docker("network", "connect", "--alias", member, self.front, name(member))
            docker("network", "connect", "--alias", member, self.peer, name(member))

    def stop(self) -> None:
        containers = docker("ps", "-aq", "--filter", f"name={RUN}-", check=False).split()
        if containers:
            docker("rm", "-f", "-v", *containers, check=False)
        for network in (self.peer, self.front):
            docker("network", "rm", network, check=False)
        shutil.rmtree(self.work, ignore_errors=True)


def run(scenario: str) -> dict[str, object]:
    lab = Lab()
    try:
        lab.start()
        time.sleep(3)
        old = lab.primary()
        failed_at = time.time()
        lab.fail(scenario, old)
        new = wait("another primary", lambda: (p := lab.primary()) and p != old and p, 90, 0.2)
        elected = time.time() - failed_at

        def writing_again():
            times = [float(value) for value in ledger("hvals", "acked").split()]
            refused = [float(line.split()[0]) for line in ledger("lrange", "refused", "0", "-1").splitlines() if line]
            start = max([value for value in refused if value > failed_at], default=failed_at)
            later = [value for value in times if value > max(start, failed_at + 1)]
            return min(later) if later and time.time() - min(later) > 3 else None

        resumed = wait("writes to work again", writing_again, 90) - failed_at
        time.sleep(8)
        lab.heal(scenario, old)
        wait("the old primary to be a replica", lambda: "role:slave" in valkey(old, "info", "replication"), 90)
        time.sleep(5)
        ledger("set", "stop", "1")
        # A job a worker had taken when the primary was lost runs again only after retry_after.
        time.sleep(RETRY_AFTER + 5)
        key = wait("the queue keys", lambda: docker("exec", "-e", f"REDISCLI_AUTH={PASSWORD}", name("ledger"), "valkey-cli", "-h", "redis", "--scan", "--pattern", "*queues:proof*") or "none")
        prefix = key.split("\n")[0].split("queues:proof")[0] if key != "none" else ""

        def empty():
            return all(docker("exec", "-e", f"REDISCLI_AUTH={PASSWORD}", name("ledger"), "valkey-cli", "-h", "redis", command, f"{prefix}queues:proof{suffix}", check=False) == "0"
                       for command, suffix in (("llen", ""), ("zcard", ":reserved"), ("zcard", ":delayed")))

        wait("the queue to drain", empty, 120, 2)
        acked = set(ledger("hkeys", "acked").split())
        raw = ledger("hgetall", "runs").split()
        runs = {raw[i]: int(raw[i + 1]) for i in range(0, len(raw), 2)}
        holds = [json.loads(line) for line in ledger("lrange", "leader", "0", "-1").splitlines() if line]
        holds.sort(key=lambda hold: hold["from"])
        # A scheduler believes it leads for the 6 s of its lease after each renewal. Another one taking the lease inside that
        # time means two ran the schedule.
        overlaps = sum(1 for a, b in zip(holds, holds[1:]) if a["node"] != b["node"] and b["from"] - a["from"] < 5.5)
        return {"scenario": scenario, "old_primary": old, "new_primary": new, "elected_seconds": round(elected, 1),
                "writes_again_seconds": round(resumed, 1), "acked": len(acked), "lost": len(acked - set(runs)),
                "run_twice": sum(1 for count in runs.values() if count > 1), "refused_dispatches": int(ledger("llen", "refused")),
                "two_schedulers": overlaps}
    except BaseException:
        for part in ("router", "s1", "dispatch", "work-1", "v2"):
            done = subprocess.run(["docker", "logs", "--tail", "15", name(part)], capture_output=True, text=True, check=False)
            print(f"--- {part}\n{done.stdout[-1500:]}{done.stderr[-1500:]}")
        raise
    finally:
        lab.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", choices=SCENARIOS, action="append")
    parser.add_argument("--runs", type=int, default=1)
    options = parser.parse_args()
    results = []
    for scenario in options.scenario or SCENARIOS:
        for _ in range(options.runs):
            results.append(run(scenario))
            print(json.dumps(results[-1]), flush=True)


if __name__ == "__main__":
    main()
