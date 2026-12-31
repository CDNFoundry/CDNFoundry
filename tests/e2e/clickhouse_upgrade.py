#!/usr/bin/env python3
"""Qualify ClickHouse schema, aggregation and data continuity on disposable files."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

from docker_images import ensure_image

import yaml

ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = 'clickhouse/clickhouse-server:26.3.12.3-alpine@sha256:c246f5c07d647c5b4f50e99609d1fe3a79e58880ef28c2043edc4bb55762a65d'


def run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, text=True, capture_output=True, timeout=180)


def main() -> None:
    current = yaml.safe_load((ROOT / 'compose.prod.yml').read_text())['services']['clickhouse']['image']
    ensure_image(PREVIOUS)
    ensure_image(current)
    name = 'cdnf-clickhouse-' + uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory(prefix=name) as directory:
        data = Path(directory) / 'data'
        data.mkdir(mode=0o777)
        data.chmod(0o777)

        def query(sql: str, *, readonly: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
            return run('docker', 'exec', name, 'clickhouse-client', '--user',
                       'cdnf_grafana' if readonly else 'cdnf', '--password',
                       'isolated-grafana' if readonly else 'isolated-clickhouse',
                       '--query', sql, check=check)

        # The previous release's own schema, so the migrations run against a database that genuinely lacks the new columns.
        # Kept as a file because CI checks out without tags.
        previous_init = ROOT / 'tests/e2e/fixtures/clickhouse-init-2.0.8.sql'

        def start(image: str) -> None:
            run('docker', 'run', '-d', '--name', name, '--network', 'none', '--memory', '2g',
                '--log-opt', 'max-size=10m', '--log-opt', 'max-file=2',
                '-e', 'CLICKHOUSE_DB=cdnf', '-e', 'CLICKHOUSE_USER=cdnf',
                '-e', 'CLICKHOUSE_PASSWORD=isolated-clickhouse',
                '-e', 'CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1',
                '-e', 'GRAFANA_CLICKHOUSE_PASSWORD=isolated-grafana',
                '-e', 'CLICKHOUSE_INGEST_PASSWORD=isolated-ingest', '-e', 'CLICKHOUSE_READER_PASSWORD=isolated-reader',
                '-e', 'CLICKHOUSE_ZONES_PASSWORD=isolated-zones',
                '-v', f'{data}:/var/lib/clickhouse',
                '-v', f'{previous_init if image == PREVIOUS else ROOT / "docker/clickhouse/init.sql"}:/docker-entrypoint-initdb.d/10-init.sql:ro',
                '-v', f'{ROOT}/docker/clickhouse/users.d/grafana.xml:/etc/clickhouse-server/users.d/grafana.xml:ro',
                '-v', f'{ROOT}/docker/clickhouse/users.d/telemetry.xml:/etc/clickhouse-server/users.d/telemetry.xml:ro', image)
            for _ in range(90):
                if query('SELECT count() FROM cdnf.edge_events', check=False).returncode == 0:
                    return
                time.sleep(1)
            raise RuntimeError('Isolated ClickHouse did not initialize')

        def insert() -> None:
            # The image's entrypoint answers on a temporary server while it initializes and then restarts, so the readiness probe can pass
            # just before the real server restarts. An insert that lands in that window is retried; a persistent failure still fails the run.
            statement = "INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, method, path, status, bytes_out, server_protocol) VALUES (now(), 42, 'qualification.test', 'GET', '/', 200, 123, 'HTTP/2.0')"
            for attempt in range(30):
                if query(statement, check=False).returncode == 0:
                    return
                time.sleep(1)
            query(statement)

        def refuse() -> None:
            query("INSERT INTO cdnf.edge_events (occurred_at, domain_id, hostname, method, path, status, security_action, security_reason, client_ip) "
                  "VALUES (now(), 42, 'qualification.test', 'GET', '/', 403, 'block', 'waf_block', '198.51.100.7'), (now(), 0, 'unserved.test', 'GET', '/', 403, 'block', 'unknown_host', '198.51.100.8')")

        def verify(count: int) -> None:
            assert query('SELECT count() FROM cdnf.edge_events').stdout.strip() == str(count)
            assert query('SELECT sum(requests) FROM cdnf.edge_hourly', readonly=True).stdout.strip() == str(count)
            assert query('TRUNCATE TABLE cdnf.edge_events', readonly=True, check=False).returncode != 0

        try:
            start(PREVIOUS)
            insert()
            refuse()
            verify(3)
            run('docker', 'stop', '--time', '30', name)
            run('docker', 'rm', name)
            start(current)
            verify(3)
            # Every migration is idempotent: a second pass over a migrated database changes nothing and fails nothing.
            for _ in range(2):
                for migration in sorted((ROOT / 'docker/clickhouse/migrations').glob('*.sql')):
                    result = subprocess.run(['docker', 'exec', '-i', name, 'clickhouse-client', '--user', 'cdnf',
                                             '--password', 'isolated-clickhouse', '--multiquery'],
                                            input=migration.read_text(), text=True, capture_output=True, timeout=60)
                    result.check_returncode()
            # Refused requests stored before the upgrade are rolled up once, whatever the number of passes, and later ones by the view.
            refused = 'SELECT domain_id, client_ip, hostname, sum(requests) FROM cdnf.refused_hourly GROUP BY 1, 2, 3 ORDER BY 1 FORMAT CSV'
            assert query(refused).stdout.split() == ['0,"198.51.100.8","",1', '42,"198.51.100.7","qualification.test",1'], query(refused).stdout
            refuse()
            assert query(refused).stdout.split() == ['0,"198.51.100.8","",2', '42,"198.51.100.7","qualification.test",2'], query(refused).stdout
            insert()
            verify(6)
            # The edge time to first byte and the latency rollup pair exist after the upgrade, and the views fill them. The event
            # inserted here has no edge time to first byte, so it is a row with no sample and never a zero.
            assert query("SELECT count() FROM system.columns WHERE database = 'cdnf' AND table = 'edge_events' AND name = 'edge_ttfb_ms'").stdout.strip() == '1'
            # Measure 1 is the first byte, measure 0 the total time (see the histogram migration).
            slots = 'SELECT sumIf(requests, intDiv(slot, 256) = 1), count() > 0 FROM cdnf.edge_latency_hourly ARRAY JOIN mapKeys(timings) AS slot, mapValues(timings) AS requests'
            assert query(slots).stdout.split() == ['0', '1']
            assert query('SELECT count() > 0 FROM cdnf.edge_latency_daily').stdout.strip() == '1'
            run('docker', 'restart', '--time', '30', name)
            for _ in range(60):
                if query('SELECT 1', check=False).returncode == 0:
                    break
                time.sleep(1)
            verify(6)
            print(json.dumps({'qualification': 'clickhouse_upgrade', 'previous': PREVIOUS, 'current': current,
                              'schema_migrations': 'passed', 'latency_rollups': 'passed', 'refused_rollup': 'passed', 'data_continuity': 'passed',
                              'aggregate_queries': 'passed', 'readonly_permissions': 'passed', 'restart': 'passed'}))
        finally:
            run('docker', 'rm', '-fv', name, check=False)
            # Entrypoints chown these disposable bind mounts to their database UID.
            # Return ownership before TemporaryDirectory removes them on non-root CI.
            run('docker', 'run', '--rm', '--network', 'none', '--user', '0:0',
                '--memory', '64m', '--pids-limit', '32', '--entrypoint', 'chown',
                '-v', f'{data}:/qualification-data', PREVIOUS,
                '-R', f'{os.getuid()}:{os.getgid()}', '/qualification-data')


if __name__ == '__main__':
    main()
