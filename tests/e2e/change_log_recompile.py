#!/usr/bin/env python3
"""A platform-wide recompile of the change log runs in chunks on its own lane, and the customer lane does not feel it.

Brings up PostgreSQL and a queue store from the pinned images on a disposable network, migrates a throwaway database
with the control image, and seeds the largest dataset the machine holds in a few minutes (default 50,000 proxied
domains with two proxied hostnames each, placed in the default pool). Real queue workers then run the real jobs:

1. Baseline: the queue age of the `edge` lane (the lane of a customer's compile) and the commit-to-log latency of a real
   domain change, measured for a while with nothing else running.
2. Recompile: the same two numbers while `cdnf:change-log:recompile` writes every domain through W workers of the
   `change_log_recompile` lane, with the wall time, the throughput, and how each chunk spent its time.
3. Idempotence: the same recompile again appends nothing, and a domain compiled by its own reconcile appends nothing
   (the batched compile wrote the same bytes).
4. Resume: the recompile is started again from nothing, its workers are killed part way, and a restart with the command
   completes it with no domain written twice and none missing.
5. Calibration: one worker alone, so the append of a chunk is not waiting for another writer.

It prints what it measured and what 1,000,000 domains on 64 workers would take if the measured per-domain cost and the
measured serial append time hold. The extrapolation is arithmetic on those numbers, not a measurement. Needs the control
image (CDNF_CORE_IMAGE) and its vendor volume (CDNF_CORE_VENDOR_VOLUME). Generated keys and a disposable database only.
"""

import argparse
import base64
import json
import os
import pathlib
import re
import secrets
import statistics
import subprocess
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
CORE_IMAGE = os.environ.get("CDNF_CORE_IMAGE", "cdnfoundry-dev-core:latest")
VENDOR_VOLUME = os.environ.get("CDNF_CORE_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
RUN = secrets.token_hex(4)
NETWORK = f"cdnf-e2e-recompile-{RUN}"
DATABASE = f"cdnf-e2e-recompile-db-{RUN}"
QUEUE = f"cdnf-e2e-recompile-queue-{RUN}"
DB_PASSWORD = secrets.token_hex(12)
QUEUE_PASSWORD = secrets.token_hex(12)
APP_KEY = "base64:" + base64.b64encode(os.urandom(32)).decode()
ENVIRONMENT = {
    "APP_ENV": "local", "APP_DEBUG": "false", "APP_KEY": APP_KEY, "DB_CONNECTION": "pgsql", "DB_HOST": DATABASE, "DB_PORT": "5432",
    "DB_DATABASE": "cdnf", "DB_USERNAME": "cdnf", "DB_PASSWORD": DB_PASSWORD, "CACHE_STORE": "redis", "SESSION_DRIVER": "array",
    "QUEUE_CONNECTION": "redis", "REDIS_CLIENT": "predis", "REDIS_HOST": QUEUE, "REDIS_PASSWORD": QUEUE_PASSWORD, "REDIS_PORT": "6379", "REDIS_PREFIX": "e2e:",
    "LOG_CHANNEL": "stderr", "LOG_LEVEL": "error",
}


def sh(*arguments: str, check: bool = True, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(arguments[:6])} failed\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    return result


def pinned(service: str) -> str:
    compose = (ROOT / "compose.prod.yml").read_text(encoding="utf-8")
    match = re.search(rf"^  {re.escape(service)}:\n(?:(?!^  \S).*\n)*?    image: (\S+)\n", compose, re.MULTILINE)
    assert match, f"no image for {service}"
    return match.group(1)


def docker_php(work: pathlib.Path, *command: str, name: str | None = None, detach: bool = False, entrypoint: str = "php") -> list[str]:
    flags = [item for key, value in ENVIRONMENT.items() for item in ("-e", f"{key}={value}")]
    run = ["docker", "run", "--network", NETWORK, *flags, "-v", f"{ROOT / 'core'}:/app", "--mount", f"type=volume,src={VENDOR_VOLUME},dst=/app/vendor,readonly",
           "-v", f"{work}:/work:ro", "--tmpfs", "/app/storage:mode=1777", "--tmpfs", "/app/bootstrap/cache:mode=1777", "--tmpfs", "/tmp:mode=1777", "--entrypoint", entrypoint]
    run += ["-d", "--name", name] if detach else ["--rm"]
    return [*run, CORE_IMAGE, *command]


def artisan(work: pathlib.Path, *arguments: str) -> str:
    return sh(*docker_php(work, "/app/artisan", *arguments)).stdout


def psql(query: str) -> str:
    return sh("docker", "exec", DATABASE, "psql", "-U", "cdnf", "-d", "cdnf", "-At", "-c", query).stdout.strip()


def redis(*arguments: str) -> str:
    return sh("docker", "exec", "-e", f"REDISCLI_AUTH={QUEUE_PASSWORD}", QUEUE, "valkey-cli", *arguments).stdout.strip()


def start_workers(work: pathlib.Path, name: str, queue: str, count: int) -> None:
    script = f"for i in $(seq {count}); do php /app/artisan queue:work redis --queue={queue} --sleep=0.2 --tries=3 --timeout=540 --max-time=7200 & done; wait"
    sh(*docker_php(work, "-c", script, name=name, detach=True, entrypoint="sh"))


def percentiles(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    pick = lambda fraction: round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 1)
    return {"n": len(ordered), "p50": pick(0.5), "p95": pick(0.95), "p99": pick(0.99), "max": round(ordered[-1], 1)}


PROBE = r"""<?php
// Measures the customer lane while it runs: the queue age of a job on `edge` five times a second, and how long a real
// domain change takes to reach the change log once every two seconds. Stops when `probe:stop` is set in the queue store.
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use App\Jobs\ReconcileEdgeDomain;
use App\Models\Domain;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Redis;

Redis::del('probe:stop', 'probe:ages');
$domains = Domain::query()->where('id', '<=', 20)->orderBy('id')->get();
$pending = [];
$latencies = [];
$tick = 0;
$flag = [];
while (! Redis::get('probe:stop')) {
    $pushed = microtime(true);
    dispatch(function () use ($pushed): void {
        Illuminate\Support\Facades\Redis::rpush('probe:ages', (string) round((microtime(true) - $pushed) * 1000, 1));
    })->onQueue('edge');
    if ($tick % 10 === 0 && count($pending) < 6) {
        $domain = $domains[intdiv($tick, 10) % $domains->count()];
        $head = DB::table('change_log_heads')->where('kind', 'domain')->where('key', $domain->name)->value('sequence');
        $flag[$domain->id] = ! ($flag[$domain->id] ?? true);
        $domain->proxy_settings = [...ReconcileEdgeDomain::defaults(), 'enabled' => $flag[$domain->id]];
        $domain->revision = $domain->revision + 1;
        $domain->save();
        ReconcileEdgeDomain::dispatch($domain->id);
        $pending[] = ['name' => $domain->name, 'head' => $head, 'at' => microtime(true)];
    }
    foreach ($pending as $index => $item) {
        $now = DB::table('change_log_heads')->where('kind', 'domain')->where('key', $item['name'])->value('sequence');
        if ($now !== $item['head']) {
            $latencies[] = round((microtime(true) - $item['at']) * 1000, 1);
            unset($pending[$index]);
        }
    }
    $tick++;
    usleep(200000);
}
sleep(3);
echo json_encode(['ages' => array_map('floatval', Redis::lrange('probe:ages', 0, -1)), 'latencies' => $latencies, 'unfinished' => count($pending)]);
"""

PARITY = r"""<?php
// A domain compiled by its own reconcile appends nothing after the batched recompile wrote it: the same bytes.
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
use Illuminate\Support\Facades\DB;
$before = (int) DB::table('change_log')->max('sequence');
foreach (array_map('intval', array_slice($argv, 1)) as $id) {
    DB::table('domains')->where('id', $id)->update(['revision' => DB::raw('revision + 1')]);
    (new App\Jobs\ReconcileEdgeDomain($id))->handle();
}
echo json_encode(['appended' => (int) DB::table('change_log')->max('sequence') - $before]);
"""


def seed(domains: int) -> None:
    pool = psql("SELECT id FROM edge_pools ORDER BY id LIMIT 1")
    assert pool, "the migrations create no default pool"
    origin = '{"host":"8.8.8.8","port":80,"scheme":"http","host_header":null,"sni":null,"verify_tls":false,"connect_timeout_ms":1000,"response_timeout_ms":5000,"retry_count":0,"websocket":false,"health_check":null}'
    psql(f"INSERT INTO domains(name, display_name, lifecycle_state, revision, nameservers_verified_at, created_at, updated_at) "
         f"SELECT 'rc-'||g||'.example.test', 'rc-'||g||'.example.test', 'active', 1, now(), now(), now() FROM generate_series(1, {domains}) g")
    psql("INSERT INTO dns_records(domain_id, type, name, content, content_hash, ttl, mode, origin, created_at, updated_at) "
         f"SELECT d.id, 'A', v.label||d.name, '8.8.8.8', md5(d.name||v.label)||md5(v.label||d.name), 60, 'proxied', '{origin}'::jsonb, now(), now() "
         "FROM domains d CROSS JOIN (VALUES ('www.'), ('api.')) v(label)")
    psql(f"INSERT INTO domain_edge_placements(domain_id, active_pool_id, state, desired_revision, created_at, updated_at) SELECT id, {pool}, 'active', 1, now(), now() FROM domains")
    psql("UPDATE domains SET active_edge_revision = 1")
    psql("ANALYZE")


def reset_log() -> None:
    redis("flushall")
    psql("TRUNCATE change_log_recompile_chunks, change_log_recompiles, change_log_segments, change_log, change_log_heads, change_log_objects RESTART IDENTITY CASCADE")
    psql("ALTER SEQUENCE change_log_sequence RESTART")


def run_status() -> dict[str, int | str]:
    row = psql("SELECT status, domains_total, domains_compiled, entries_appended, domains_skipped, domains_rejected FROM change_log_recompiles ORDER BY id DESC LIMIT 1")
    if not row:
        return {"status": "none", "total": 0, "compiled": 0, "entries": 0, "skipped": 0, "rejected": 0, "chunks_done": 0, "chunks": 0}
    status, total, compiled, entries, skipped, rejected = row.split("|")
    done, chunks = psql("SELECT count(*) FILTER (WHERE status = 'completed'), count(*) FROM change_log_recompile_chunks WHERE recompile_id = (SELECT max(id) FROM change_log_recompiles)").split("|")
    return {"status": status, "total": int(total), "compiled": int(compiled), "entries": int(entries), "skipped": int(skipped), "rejected": int(rejected), "chunks_done": int(done), "chunks": int(chunks)}


def wait_complete(seconds: int, kill_at: float | None = None) -> tuple[float, list[tuple[float, int]]]:
    started = time.monotonic()
    samples: list[tuple[float, int]] = []
    while time.monotonic() - started < seconds:
        status = run_status()
        samples.append((round(time.monotonic() - started, 1), int(status["compiled"])))
        if kill_at is not None and status["chunks"] and status["chunks_done"] >= kill_at * status["chunks"]:
            return time.monotonic() - started, samples
        if status["status"] in ("completed", "failed"):
            return time.monotonic() - started, samples
        time.sleep(0.5)
    raise AssertionError(f"the recompile did not finish in {seconds} s: {run_status()}")


def chunk_times() -> dict[str, float]:
    row = psql("SELECT count(*), avg(compile_milliseconds), avg(append_milliseconds), max(append_milliseconds), avg(domains_compiled), avg(lock_milliseconds) FROM change_log_recompile_chunks WHERE status = 'completed' AND recompile_id = (SELECT max(id) FROM change_log_recompiles)")
    count, compile_ms, append_ms, append_max, domains, lock_ms = row.split("|")
    return {"chunks": int(count), "compile_ms": float(compile_ms), "append_ms": float(append_ms), "append_max_ms": float(append_max), "domains": float(domains), "lock_ms": float(lock_ms)}


def probe_while(work: pathlib.Path, action) -> dict:
    name = f"cdnf-e2e-recompile-probe-{RUN}"
    sh(*docker_php(work, "/work/probe.php", name=name, detach=True))
    time.sleep(8)
    try:
        result = action()
    finally:
        time.sleep(2)
        redis("set", "e2e:probe:stop", "1")
    output = sh("docker", "wait", name).stdout
    logs = sh("docker", "logs", name).stdout.strip().splitlines()
    sh("docker", "rm", "-f", name, check=False)
    data = json.loads(logs[-1])
    return {"probe": data, "action": result, "wait_exit": output.strip()}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--domains", type=int, default=50000)
    parser.add_argument("--workers", type=int, default=8, help="workers on the recompile lane")
    parser.add_argument("--edge-workers", type=int, default=3, help="workers on the customer lane, as in production")
    parser.add_argument("--baseline-seconds", type=int, default=40)
    parser.add_argument("--output", help="write the measurements as JSON to this file")
    options = parser.parse_args()
    report: dict = {"domains": options.domains, "workers": options.workers, "edge_workers": options.edge_workers, "cpus": os.cpu_count()}
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-recompile-") as name:
        work = pathlib.Path(name)
        work.chmod(0o755)
        (work / "probe.php").write_text(PROBE)
        (work / "parity.php").write_text(PARITY)
        sh("docker", "network", "create", "--internal", NETWORK)
        containers = [DATABASE, QUEUE]
        try:
            sh("docker", "run", "-d", "--name", DATABASE, "--network", NETWORK, "-e", "POSTGRES_DB=cdnf", "-e", "POSTGRES_USER=cdnf", "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}",
               pinned("control-db"), "postgres", "-c", "shared_buffers=512MB", "-c", "max_connections=300", "-c", "synchronous_commit=on")
            sh("docker", "run", "-d", "--name", QUEUE, "--network", NETWORK, pinned("redis"), "valkey-server", "--requirepass", QUEUE_PASSWORD, "--save", "", "--appendonly", "no")
            for _ in range(90):
                if sh("docker", "exec", DATABASE, "pg_isready", "-U", "cdnf", "-d", "cdnf", check=False).returncode == 0:
                    break
                time.sleep(1)
            time.sleep(3)
            artisan(work, "migrate", "--force")
            seeded = time.monotonic()
            seed(options.domains)
            report["seed_seconds"] = round(time.monotonic() - seeded, 1)
            reset_log()

            edge, lane = f"cdnf-e2e-recompile-edge-{RUN}", f"cdnf-e2e-recompile-lane-{RUN}"
            containers += [edge, lane]
            start_workers(work, edge, "edge", options.edge_workers)
            time.sleep(6)

            # 1. The customer lane alone.
            baseline = probe_while(work, lambda: time.sleep(options.baseline_seconds))
            report["baseline"] = {"queue_age_ms": percentiles(baseline["probe"]["ages"]), "change_to_log_ms": percentiles(baseline["probe"]["latencies"])}
            print("baseline", json.dumps(report["baseline"]))

            # 2. The same lane while every domain is recompiled.
            reset_log()
            start_workers(work, lane, "change_log_recompile", options.workers)
            time.sleep(6)

            def recompile() -> dict:
                started = time.monotonic()
                print(artisan(work, "cdnf:change-log:recompile").strip())
                planned = time.monotonic() - started
                seconds, samples = wait_complete(3600)
                return {"plan_seconds": round(planned, 2), "wall_seconds": round(seconds + planned, 1), "samples": samples}

            during = probe_while(work, recompile)
            status = run_status()
            timing = chunk_times()
            wall = during["action"]["wall_seconds"]
            assert status["status"] == "completed", status
            # A probe's own change moves a domain's revision under the chunk; that domain is left to its own reconcile.
            assert status["compiled"] + status["skipped"] == options.domains and status["rejected"] == 0 and status["skipped"] <= 40, status
            domain_entries = int(psql("SELECT count(*) FROM change_log WHERE kind = 'domain'"))
            distinct = int(psql("SELECT count(DISTINCT key) FROM change_log WHERE kind = 'domain'"))
            assert distinct == options.domains and domain_entries >= distinct, (domain_entries, distinct)
            report["recompile"] = {
                "wall_seconds": wall, "plan_seconds": during["action"]["plan_seconds"], "domains_per_second": round(options.domains / wall, 1),
                "domains_per_second_per_worker": round(options.domains / wall / options.workers, 1), "entries": domain_entries + int(psql("SELECT count(*) FROM change_log WHERE kind <> 'domain'")),
                "chunks": timing["chunks"], "chunk_domains": timing["domains"], "compile_ms_per_chunk": round(timing["compile_ms"]), "append_ms_per_chunk": round(timing["append_ms"]), "writer_lock_ms_per_chunk": round(timing["lock_ms"]),
                "append_ms_max": round(timing["append_max_ms"]), "run": status,
                "queue_age_ms": percentiles(during["probe"]["ages"]), "change_to_log_ms": percentiles(during["probe"]["latencies"]), "unfinished_probe_changes": during["probe"]["unfinished"],
            }
            print("recompile", json.dumps(report["recompile"]))

            # 3. Idempotence.
            while int(redis("llen", "e2e:queues:edge")) > 0:
                time.sleep(1)
            time.sleep(5)
            before = int(psql("SELECT max(sequence) FROM change_log"))
            print(artisan(work, "cdnf:change-log:recompile", "--force").strip())
            seconds, _ = wait_complete(3600)
            again = run_status()
            assert again["status"] == "completed" and again["entries"] == 0 and int(psql("SELECT max(sequence) FROM change_log")) == before, again
            parity_output = sh(*docker_php(work, "/work/parity.php", "21", str(options.domains // 2), str(options.domains - 5)))
            json_lines = [line for line in parity_output.stdout.splitlines() if line.startswith("{")]
            assert json_lines, parity_output.stdout + parity_output.stderr
            parity = json.loads(json_lines[-1])
            assert parity["appended"] == 0, f"a domain compiled by its own reconcile differs from the batched record: {parity}"
            report["idempotent"] = {"second_run_entries": again["entries"], "second_run_seconds": round(seconds, 1), "reconcile_after_recompile_appended": parity["appended"]}
            print("idempotent", json.dumps(report["idempotent"]))

            # 4. Resume after the workers are killed part way.
            sh("docker", "rm", "-f", lane)
            reset_log()
            start_workers(work, lane, "change_log_recompile", options.workers)
            time.sleep(6)
            print(artisan(work, "cdnf:change-log:recompile").strip())
            wait_complete(3600, kill_at=0.3)
            sh("docker", "rm", "-f", lane)
            midway = run_status()
            assert midway["status"] == "running" and 0 < midway["chunks_done"] < midway["chunks"], midway
            before_resume = int(psql("SELECT count(*) FROM change_log WHERE kind = 'domain'"))
            start_workers(work, lane, "change_log_recompile", options.workers)
            time.sleep(6)
            psql("UPDATE change_log_recompile_chunks SET updated_at = now() - interval '30 minutes' WHERE status IN ('pending', 'running')")
            print(artisan(work, "cdnf:change-log:recompile").strip())
            wait_complete(3600)
            final = run_status()
            domain_rows = int(psql("SELECT count(*) FROM change_log WHERE kind = 'domain'"))
            distinct = int(psql("SELECT count(DISTINCT key) FROM change_log WHERE kind = 'domain'"))
            assert final["status"] == "completed" and domain_rows == distinct == options.domains, (final, domain_rows, distinct)
            report["resume"] = {"chunks_done_when_killed": midway["chunks_done"], "chunks": midway["chunks"], "domain_entries_when_killed": before_resume, "domain_entries_after": domain_rows, "duplicates": domain_rows - distinct}
            print("resume", json.dumps(report["resume"]))

            # 5. One worker alone: what a chunk costs when its append waits for no other writer.
            sh("docker", "rm", "-f", lane)
            reset_log()
            start_workers(work, lane, "change_log_recompile", 1)
            time.sleep(6)
            print(artisan(work, "cdnf:change-log:recompile").strip())
            deadline = time.monotonic() + 1800
            while time.monotonic() < deadline and run_status()["chunks_done"] < min(6, run_status()["chunks"] or 6):
                time.sleep(1)
            alone = chunk_times()
            sh("docker", "rm", "-f", lane)
            report["single_worker"] = {k: round(v, 1) for k, v in alone.items()}
            print("single worker", json.dumps(report["single_worker"]))

            # Arithmetic on the numbers above, for 1,000,000 domains on 64 workers.
            per_domain_ms = alone["compile_ms"] / alone["domains"]
            chunk = 1000
            serial_seconds = (1_000_000 / chunk) * (alone["lock_ms"] / 1000) * (chunk / alone["domains"])
            parallel_seconds = 1_000_000 * per_domain_ms / 1000 / 64
            report["extrapolation"] = {
                "compile_ms_per_domain_one_worker": round(per_domain_ms, 2), "append_ms_per_chunk_one_worker": round(alone["append_ms"], 1), "writer_lock_ms_per_chunk_one_worker": round(alone["lock_ms"], 1),
                "parallel_compile_seconds_64_workers": round(parallel_seconds), "serial_writer_lock_seconds": round(serial_seconds),
                "estimate_minutes": round((max(parallel_seconds, serial_seconds)) / 60, 1),
                "assumes": "compile cost per domain and the append time of a chunk stay as measured here, the 64 workers do not slow each other, and the database is not slower than this one",
            }
            print("extrapolation", json.dumps(report["extrapolation"]))
        finally:
            sh("docker", "rm", "-f", *containers, check=False)
            sh("docker", "network", "rm", NETWORK, check=False)
    print(json.dumps(report, indent=2))
    if options.output:
        pathlib.Path(options.output).write_text(json.dumps(report, indent=2))
    print("e2e change log recompile passed")


if __name__ == "__main__":
    main()
