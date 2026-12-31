#!/usr/bin/env python3
"""ClickHouse work per event at low traffic, and no loss when ClickHouse restarts.

Two private ClickHouse and Vector pairs run side by side on the production schema and pipeline. One keeps the batch times of
docker/vector/vector.yaml, the other uses the 1 and 2 second batches it replaced. Both get the same 3.4 events a second, about what
a nearly idle installation records. The test counts the insert flushes into edge_events and their CPU time from system.query_log.
The shipped pipeline must need less than half the flushes and less CPU time. Then ClickHouse of the shipped pair is restarted
while events arrive, and every event must be stored.

    python3 tests/e2e/telemetry_insert_cost.py [--seconds 60]
"""
from __future__ import annotations

import argparse
import base64
import json
import pathlib
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
from telemetry_count_parity import CLICKHOUSE, PASSWORDS, TOKEN, VECTOR, run  # noqa: E402

BEFORE = {"clickhouse_edge": 2, "clickhouse_edge_counts": 2, "clickhouse_dns": 2, "clickhouse_security": 1, "clickhouse_origin_probes": 1}


class Pair:
    def __init__(self, name: str, folder: pathlib.Path, batches: dict[str, int]) -> None:
        self.name, self.sent = f"cdnf-e2e-insert-cost-{name}-{uuid.uuid4().hex[:6]}", 0
        config = yaml.safe_load((ROOT / "docker/vector/vector.yaml").read_text())
        for sink, seconds in batches.items():
            config["sinks"][sink]["batch"]["timeout_secs"] = seconds
        self.config = folder / f"{name}.yaml"
        self.config.write_text(yaml.safe_dump(config))
        self.config.chmod(0o644)

    def start(self) -> None:
        run("docker", "network", "create", self.name)
        run("docker", "run", "-d", "--name", f"{self.name}-ch", "--network", self.name, "--network-alias", "clickhouse",
            "-e", "CLICKHOUSE_DB=cdnf", "-e", "CLICKHOUSE_USER=cdnf", "-e", f"CLICKHOUSE_PASSWORD={PASSWORDS['cdnf']}",
            "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", "-e", f"GRAFANA_CLICKHOUSE_PASSWORD={PASSWORDS['cdnf_grafana']}",
            "-e", f"CLICKHOUSE_INGEST_PASSWORD={PASSWORDS['cdnf_ingest']}", "-e", f"CLICKHOUSE_READER_PASSWORD={PASSWORDS['cdnf_reader']}",
            "-e", f"CLICKHOUSE_ZONES_PASSWORD={PASSWORDS['cdnf_zones']}",
            "-v", f"{ROOT}/docker/clickhouse/init.sql:/docker-entrypoint-initdb.d/10-init.sql:ro",
            "-v", f"{ROOT}/docker/clickhouse/users.d/grafana.xml:/etc/clickhouse-server/users.d/grafana.xml:ro",
            "-v", f"{ROOT}/docker/clickhouse/users.d/telemetry.xml:/etc/clickhouse-server/users.d/telemetry.xml:ro", CLICKHOUSE)

    def ready(self) -> None:
        self.wait(lambda: self.sql("EXISTS TABLE cdnf.edge_volume_1m", check=False) == "1", "the schema")
        time.sleep(6)
        self.wait(lambda: self.sql("SELECT 1", check=False) == "1", "ClickHouse")
        run("docker", "run", "-d", "--name", f"{self.name}-vector", "--network", self.name, "-p", "127.0.0.1::8686", "-v", "/vector-data-dir",
            "-e", "CDNF_TELEMETRY_EDGE_ID=e2e-edge", "-e", "CDNF_TELEMETRY_POP=e2e-pop", "-e", "CDNF_TELEMETRY_REGION=e2e-region",
            "-e", "CLICKHOUSE_ENDPOINT=http://clickhouse:8123", "-e", "CLICKHOUSE_USER=cdnf_ingest",
            "-e", f"CLICKHOUSE_PASSWORD={PASSWORDS['cdnf_ingest']}", "-e", f"EDGE_STATUS_TOKEN={TOKEN}",
            "-e", "VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true", "-v", f"{self.config}:/etc/vector/vector.yaml:ro", VECTOR)
        self.port = run("docker", "port", f"{self.name}-vector", "8686/tcp").stdout.strip().rsplit(":", 1)[1]
        self.wait(self.send, "Vector")

    @staticmethod
    def wait(check, what: str, seconds: int = 90) -> None:
        for _ in range(seconds):
            if check():
                return
            time.sleep(1)
        raise RuntimeError(f"{what} did not become ready")

    def sql(self, sql: str, check: bool = True) -> str:
        return run("docker", "exec", f"{self.name}-ch", "clickhouse-client", "-u", "cdnf", "--password", PASSWORDS["cdnf"], "-q", sql, check=check).stdout.strip()

    def send(self) -> bool:
        """One event; every fifth is a request the edge blocked, which takes the security sink."""
        blocked = self.sent % 5 == 0
        event = {"domain_id": 42, "hostname": "cost.test", "path": f"/{self.sent}", "status": 403 if blocked else 200, "edge_id": "cell-01",
                 "event_type": "security" if blocked else "request", "security_action": "block" if blocked else "allow"}
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}", data=json.dumps(event).encode(), headers={
            "Content-Type": "application/json", "Authorization": "Basic " + base64.b64encode(f"cdnf:{TOKEN}".encode()).decode()})
        try:
            urllib.request.urlopen(request, timeout=3).close()
        except (OSError, urllib.error.URLError):
            return False
        self.sent += 1
        return True

    def stored(self) -> int:
        return int(self.sql("SELECT uniqExact(path) FROM cdnf.edge_events WHERE hostname = 'cost.test'", check=False) or 0)

    def cost(self) -> tuple[int, float]:
        """Insert flushes into edge_events and the CPU seconds of every insert since the start."""
        self.sql("SYSTEM FLUSH LOGS")
        flushes, cpu = self.sql("""SELECT countIf(has(tables, 'cdnf.edge_events') AND (query_kind = 'AsyncInsertFlush' OR (query_kind = 'Insert' AND written_rows > 0 AND NOT has(mapKeys(ProfileEvents), 'AsyncInsertQuery')))),
            sum(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']) / 1e6
            FROM system.query_log WHERE type = 'QueryFinish' AND query_kind IN ('Insert', 'AsyncInsertFlush') AND has(databases, 'cdnf')""").split("\t")
        return int(flushes), float(cpu)

    def stop(self) -> None:
        run("docker", "rm", "-fv", f"{self.name}-vector", f"{self.name}-ch", check=False)
        run("docker", "network", "rm", self.name, check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=int, default=60)
    seconds = parser.parse_args().seconds
    with tempfile.TemporaryDirectory(prefix="cdnf-e2e-insert-cost-") as directory:
        folder = pathlib.Path(directory)
        folder.chmod(0o755)
        before, shipped = Pair("before", folder, BEFORE), Pair("shipped", folder, {})
        try:
            for pair in (before, shipped):
                pair.start()
            for pair in (before, shipped):
                pair.ready()
            start = {pair.name: pair.cost() for pair in (before, shipped)}
            first = {pair.name: pair.sent for pair in (before, shipped)}
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                assert before.send() and shipped.send()
                time.sleep(1 / 3.4)
            results = {}
            for label, pair in (("before", before), ("shipped", shipped)):
                pair.wait(lambda pair=pair: pair.stored() == pair.sent, "every event", 30)
                flushes, cpu = (now - then for now, then in zip(pair.cost(), start[pair.name]))
                results[label] = {"events": pair.sent - first[pair.name], "flushes": flushes, "insert_cpu_seconds": round(cpu, 2)}
            print(json.dumps(results, indent=1))
            assert results["shipped"]["flushes"] * 2 < results["before"]["flushes"], results
            assert results["shipped"]["insert_cpu_seconds"] < results["before"]["insert_cpu_seconds"], results

            run("docker", "stop", f"{shipped.name}-ch")
            for _ in range(30):
                assert shipped.send(), "Vector must take events while ClickHouse is down"
                time.sleep(0.2)
            run("docker", "start", f"{shipped.name}-ch")
            shipped.wait(lambda: shipped.stored() == shipped.sent, "every event after the restart", 120)
            print(json.dumps({"events_kept_across_a_restart": shipped.sent}))
        finally:
            before.stop()
            shipped.stop()


if __name__ == "__main__":
    main()
