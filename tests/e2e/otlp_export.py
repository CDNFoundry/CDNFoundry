#!/usr/bin/env python3
"""Qualify OTLP export against a real OpenTelemetry Collector, with disposable containers only.

A ClickHouse server with the platform schema, the Collector, and the control-plane code with a throw-away SQLite database run on
their own network. The real push job reads real rows and sends them over TLS. The run proves that the Collector accepts and
decodes the records, that the custom headers arrive, that only the domain's own rows leave, that the client address is truncated,
that a receiver that is down keeps the rows and delivers them afterwards, and that an answer which forbids a retry drops the
batch and counts it. The development stack is not touched.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import tempfile
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
RUN = f"cdnf-otlp-{secrets.token_hex(4)}"
CLICKHOUSE = "clickhouse/clickhouse-server:26.8.7.19-alpine@sha256:2bece7c646f08865eadc2000a60427e2964adf2b46908a6d476dfa7cc5408720"
COLLECTOR = "otel/opentelemetry-collector:0.167.0@sha256:5aa3a4501ec3748a48ec7bc1558ce8803d8250f3f859cd8fbc789f3f771dac83"
DEVELOPMENT_CORE = "cdnfoundry-dev-core:latest"
VENDOR = os.environ.get("CDNF_VENDOR_VOLUME", "cdnfoundry-dev_core-vendor")
API_KEY = "collector-key-" + secrets.token_hex(8)

COLLECTOR_CONFIG = """
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
        include_metadata: true
        tls:
          cert_file: /srv/cert.pem
          key_file: /srv/key.pem
processors:
  transform:
    log_statements:
      - set(log.attributes["received.api_key"], otelcol.client.metadata["x-api-key"][0])
    trace_statements:
      - set(span.attributes["received.api_key"], otelcol.client.metadata["x-api-key"][0])
exporters:
  file:
    path: /out/otlp.jsonl
    flush_interval: 200ms
service:
  telemetry:
    metrics:
      level: none
  pipelines:
    logs:
      receivers: [otlp]
      processors: [transform]
      exporters: [file]
    traces:
      receivers: [otlp]
      processors: [transform]
      exporters: [file]
"""

# One step per call against the same SQLite file, so the state survives between steps as it does between scheduler runs.
STEP = r"""<?php
require '/app/vendor/autoload.php';
$app = require '/app/bootstrap/app.php';
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();

use App\Jobs\PushDomainLogs;
use App\Jobs\TestLogPushDestination;
use App\Models\Domain;
use App\Models\LogPushDestination;
use App\Models\Operation;
use App\Models\SystemSetting;
use App\Support\LogPush\DestinationData;

$input = json_decode(base64_decode($argv[2]), true);
$set = function (string $group, array $values): void {
    $row = SystemSetting::query()->findOrFail($group);
    $row->update(['values' => [...$row->values, ...$values]]);
};
$run = function (string $class, ...$arguments): void {
    app()->forgetInstance(App\Support\PlatformSettings::class);
    app()->call([new $class(...$arguments), 'handle']);
};
if ($argv[1] === 'setup') {
    Illuminate\Support\Facades\Artisan::call('migrate', ['--force' => true]);
    $set('origin_safety', ['private_origin_allowlist' => [$input['collector'].'/32', ...(isset($input['collector6']) ? [$input['collector6'].'/128'] : [])]]);
    $set('log_push', ['domain_user_log_push' => true, 'otlp_export' => true, 'ingest_margin_seconds' => 5]);
    $set('tracing', ['enabled' => true, 'max_sample_percent' => 100]);
    app()->forgetInstance(App\Support\PlatformSettings::class);
    $domain = Domain::query()->forceCreate([...(isset($input['domain_id']) ? ['id' => $input['domain_id']] : []), 'name' => 'otlp.example.test', 'display_name' => 'otlp.example.test', 'revision' => 1, 'lifecycle_state' => 'active', 'nameservers_verified_at' => now()]);
    $data = DestinationData::validate($input['destination']);
    $destination = new LogPushDestination(['domain_id' => $domain->id, 'kind' => $data['kind'], 'name' => $data['name'], 'datasets' => $data['datasets'], 'destination_hint' => $data['hint'],
        'truncate_client_ip' => $data['truncate'], 'sample_percent' => $data['sample_percent'], 'status' => 'active', 'cursors' => [], 'consecutive_failures' => 0, 'failures_total' => 0, 'rows_pushed' => 0, 'bytes_pushed' => 0]);
    $destination->storeSecrets($data['secrets']);
    $destination->save();
    echo json_encode(['domain' => $domain->id, 'destination' => $destination->id]);
} elseif ($argv[1] === 'add') {
    $data = DestinationData::validate($input['destination']);
    $destination = new LogPushDestination(['domain_id' => $input['domain'], 'kind' => $data['kind'], 'name' => $data['name'], 'datasets' => $data['datasets'], 'destination_hint' => $data['hint'],
        'truncate_client_ip' => false, 'status' => 'active', 'cursors' => [], 'consecutive_failures' => 0, 'failures_total' => 0, 'rows_pushed' => 0, 'bytes_pushed' => 0]);
    $destination->storeSecrets($data['secrets']);
    $destination->save();
    $destination->forceFill(['created_at' => now()->subMinutes(10)])->save();
    echo json_encode(['domain' => $input['domain'], 'destination' => $destination->id]);
} elseif ($argv[1] === 'test') {
    $operation = Operation::query()->create(['domain_id' => $input['domain'], 'type' => 'log_push.test', 'status' => 'pending', 'input' => ['destination_id' => $input['destination']]]);
    $run(TestLogPushDestination::class, $operation->id);
    echo json_encode($operation->refresh()->only(['status', 'error']));
} else {
    $destination = LogPushDestination::query()->findOrFail($input['destination']);
    if (isset($input['url'])) {
        $destination->storeSecrets([...$destination->secrets(), 'url' => $input['url']]);
    }
    $destination->forceFill(['next_run_at' => null])->save();
    $run(PushDomainLogs::class, $destination->id);
    echo json_encode($destination->refresh()->only(['rows_pushed', 'rejected_rows', 'consecutive_failures', 'last_error', 'bytes_pushed']));
}
"""


def run(*args: str, check: bool = True) -> str:
    result = subprocess.run(args, cwd=ROOT, text=True, capture_output=True, timeout=300, stdin=subprocess.DEVNULL)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(args[:6])} failed: {(result.stderr or result.stdout)[-2000:]}")
    return result.stdout.strip()


def wait_for(predicate, what: str, timeout: float = 90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {what}")


def clickhouse(query: str, check: bool = True) -> str:
    return run("docker", "exec", f"{RUN}-clickhouse", "clickhouse-client", "--host", "clickhouse", "--user", "cdnf", "--password", "cdnf-dev-only", "--query", query, check=check)


def insert(domain_id: int, path: str, count: int) -> list[str]:
    ids = [str(uuid.uuid4()) for _ in range(count)]
    values = ", ".join(
        f"(now64(3), toUUID('{event_id}'), {domain_id}, 'www.otlp.example.test', 'GET', '{path}', 200, 100, 'MISS', '203.0.113.77', 'SG', 'request', 'edge-internal', 'req-{event_id[:8]}', 512)"
        for event_id in ids
    )
    clickhouse("INSERT INTO cdnf.edge_events (occurred_at,event_id,domain_id,hostname,method,path,status,bytes_out,cache_status,client_ip,country,event_type,edge_id,request_id,bytes_sent) VALUES " + values)
    return ids


def step(name: str, payload: dict) -> dict:
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    out = run("docker", "exec", f"{RUN}-core", "php", "/srv/step.php", name, encoded)
    # An exception a command does not catch is printed to standard output with exit code 0.
    try:
        return json.loads(out.splitlines()[-1])
    except (IndexError, ValueError):
        raise RuntimeError(f"step {name} printed no result: {out[-2000:]}") from None


def received(directory: pathlib.Path, kind: str, scope: str) -> list[dict]:
    path = directory / "out" / "otlp.jsonl"
    records = []
    for line in path.read_text().splitlines() if path.exists() else []:
        for resource in json.loads(line).get(kind, []):
            for group in resource.get(scope, []):
                records += group.get("logRecords", group.get("spans", []))
    return records


def attributes(record: dict) -> dict:
    # The Collector writes a zero value as an empty object.
    return {item["key"]: next(iter(item["value"].values()), None) for item in record.get("attributes", [])}


def delivered(directory: pathlib.Path) -> list[dict]:
    return [r for r in received(directory, "resourceLogs", "scopeLogs") if attributes(r).get("url.test") is None and attributes(r).get("path") != "/cdnfoundry-log-push-test"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--core-image", help="an image that already holds the code, instead of this checkout on the development image")
    image = parser.parse_args().core_image
    code = [] if image else ["-v", f"{ROOT}/core:/app:ro", "-v", f"{VENDOR}:/app/vendor:ro", "-v", f"{ROOT}/VERSION:/VERSION:ro", "--tmpfs", "/app/bootstrap/cache:size=16m"]
    directory = pathlib.Path(tempfile.mkdtemp(prefix=f"{RUN}-"))
    directory.chmod(0o755)
    (directory / "out").mkdir()
    (directory / "out").chmod(0o777)
    try:
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(directory / "key.pem"), "-out", str(directory / "cert.pem"), "-days", "1",
            "-subj", "/CN=cdnf-collector", "-addext", "subjectAltName=DNS:cdnf-collector")
        (directory / "key.pem").chmod(0o644)
        (directory / "collector.yaml").write_text(COLLECTOR_CONFIG)
        (directory / "step.php").write_text(STEP)
        run("docker", "network", "create", RUN)
        run("docker", "run", "-d", "--name", f"{RUN}-clickhouse", "--network", RUN, "--network-alias", "clickhouse", "--memory", "1g", "--cpus", "2",
            "-e", "CLICKHOUSE_DB=cdnf", "-e", "CLICKHOUSE_USER=cdnf", "-e", "CLICKHOUSE_PASSWORD=cdnf-dev-only", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1",
            "-e", "GRAFANA_CLICKHOUSE_PASSWORD=cdnf-grafana-dev-only", "-e", "CLICKHOUSE_INGEST_PASSWORD=cdnf-ingest-dev-only",
            "-e", "CLICKHOUSE_READER_PASSWORD=cdnf-reader-dev-only", "-e", "CLICKHOUSE_ZONES_PASSWORD=cdnf-zones-dev-only",
            "-v", f"{ROOT}/docker/clickhouse/init.sql:/docker-entrypoint-initdb.d/10-init.sql:ro",
            "-v", f"{ROOT}/docker/clickhouse/users.d/telemetry.xml:/etc/clickhouse-server/users.d/telemetry.xml:ro", CLICKHOUSE)
        run("docker", "run", "-d", "--name", f"{RUN}-collector", "--network", RUN, "--network-alias", "cdnf-collector", "--memory", "256m", "--cpus", "1",
            "-v", f"{directory}:/srv:ro", "-v", f"{directory}/out:/out", COLLECTOR, "--config=/srv/collector.yaml")
        collector = run("docker", "inspect", "-f", f'{{{{(index .NetworkSettings.Networks "{RUN}").IPAddress}}}}', f"{RUN}-collector")
        run("docker", "run", "-d", "--name", f"{RUN}-core", "--network", RUN, "--memory", "512m", "--cpus", "2", "--user", "0:0", "--entrypoint", "sleep",
            *code, "-v", f"{directory}:/srv:ro", "--tmpfs", "/tmp:size=64m", "--tmpfs", "/app/storage:size=64m",
            "-e", "APP_ENV=testing", "-e", "APP_KEY=base64:" + base64.b64encode(secrets.token_bytes(32)).decode(), "-e", "APP_CONFIG_CACHE=/tmp/config.php",
            "-e", "DB_CONNECTION=sqlite", "-e", "DB_DATABASE=/tmp/otlp.sqlite", "-e", "CACHE_STORE=array", "-e", "QUEUE_CONNECTION=sync", "-e", "LOG_CHANNEL=stderr",
            "-e", "OBJECT_STORE_ENABLED=false", "-e", "LOG_PUSH_TEST_CA_FILE=/srv/cert.pem",
            "-e", "CLICKHOUSE_URL=http://clickhouse:8123", "-e", "CLICKHOUSE_DATABASE=cdnf", "-e", "CLICKHOUSE_USER=cdnf_reader", "-e", "CLICKHOUSE_PASSWORD=cdnf-reader-dev-only",
            image or DEVELOPMENT_CORE, "600")
        run("docker", "exec", f"{RUN}-core", "sh", "-c", "mkdir -p /app/storage/framework/views /app/storage/framework/cache /app/storage/logs && touch /tmp/otlp.sqlite")
        wait_for(lambda: clickhouse("EXISTS TABLE cdnf.edge_events", check=False) == "1", "ClickHouse")

        state = step("setup", {"collector": collector, "destination": {"kind": "otlp", "name": "collector", "datasets": ["http_requests"],
                     "url": "https://cdnf-collector:4318", "truncate_client_ip": True, "headers": [{"name": "X-Api-Key", "value": API_KEY}]}})
        tested = step("test", state)
        assert tested["status"] == "succeeded", tested

        mine = insert(state["domain"], "/a", 3)
        insert(state["domain"] + 1, "/other-domain", 2)
        time.sleep(7)
        result = step("push", state)
        assert result["rows_pushed"] == 3 and result["consecutive_failures"] == 0 and result["bytes_pushed"] > 0, result
        wait_for(lambda: len(delivered(directory)) >= 3, "the Collector to write the records", 20)
        records = delivered(directory)
        assert {attributes(r)["cdnfoundry.event_id"] for r in records} == set(mine), "the Collector did not get exactly the domain's rows"
        first = attributes(records[0])
        assert first["received.api_key"] == API_KEY, "the custom header did not arrive"
        assert first["client_ip"] == "203.0.113.0" and first["status"] == "200" and first["path"] == "/a", first
        assert records[0]["severityNumber"] == 9 and int(records[0]["timeUnixNano"]) > 0
        everything = (directory / "out" / "otlp.jsonl").read_text()
        for forbidden in ("edge-internal", "other-domain"):
            assert forbidden not in everything, f"leaked: {forbidden}"

        # A receiver that is down keeps the rows, and they arrive once it is back.
        run("docker", "stop", "-t", "2", f"{RUN}-collector")
        held = insert(state["domain"], "/held", 2)
        time.sleep(7)
        result = step("push", state)
        assert result["rows_pushed"] == 3 and result["consecutive_failures"] == 1 and result["rejected_rows"] == 0, result
        run("docker", "start", f"{RUN}-collector")
        time.sleep(3)
        result = step("push", state)
        assert result["rows_pushed"] == 5 and result["consecutive_failures"] == 0, result
        wait_for(lambda: set(held) <= {attributes(r)["cdnfoundry.event_id"] for r in delivered(directory)}, "the held rows", 20)

        # An error answer that forbids a retry (here 404 for a wrong path) drops the batch once and counts it.
        insert(state["domain"], "/refused", 2)
        time.sleep(7)
        result = step("push", {**state, "url": "https://cdnf-collector:4318/wrong/v1/logs"})
        assert result["rejected_rows"] == 2 and result["consecutive_failures"] == 1 and "404" in result["last_error"], result
        result = step("push", {**state, "url": "https://cdnf-collector:4318/v1/logs"})
        assert result["rows_pushed"] == 5 and result["rejected_rows"] == 2, result
        print("OTLP export qualification passed")
    finally:
        for name in ("core", "collector", "clickhouse"):
            run("docker", "rm", "-f", "-v", f"{RUN}-{name}", check=False)
        run("docker", "network", "rm", RUN, check=False)
        shutil.rmtree(directory, ignore_errors=True)


if __name__ == "__main__":
    main()
