"""Active series of the central Prometheus for 330 hosts, measured with synthetic targets.

Three regions of 110 edge hosts each export every metric family that leaves a region, with every label value a host can
produce, plus families and labels that must not leave it (domains, CPUs, devices). One Prometheus per region runs the
rendered regional rules; the central Prometheus federates it twice, as it does the two members of a pair, and runs the
rendered deduplication rules. Needs Docker; removes only what it created.
"""
from __future__ import annotations

import itertools
import json
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import monitoring_cluster as cluster  # noqa: E402

IMAGE = "prom/prometheus:v3.13.3@sha256:6976aa8a60fec930796ce5772b8d12da7a318a5daa8d40d69c5c7819a05eeed7"
PYTHON = "python:3.13-alpine"
RUN = f"cdnf-card-{uuid.uuid4().hex[:8]}"
REGIONS, HOSTS_PER_REGION = ("eu", "ap", "us"), 110
LIMIT = 2_000_000
BUCKETS = ["0.005", "0.01", "0.025", "0.05", "0.1", "0.25", "0.5", "1", "2.5", "5", "10", "30", "+Inf"]
VALUES = {
    "status_class": ["1xx", "2xx", "3xx", "4xx", "5xx"],
    "cache_status": ["HIT", "MISS", "BYPASS", "EXPIRED", "STALE", "UPDATING", "REVALIDATED", "NONE"],
    "class": [f"class-{i}" for i in range(16)],
    "reason": [f"reason-{i}" for i in range(8)],
    "le": BUCKETS,
    "edge": ["edge-1"],
    "rcode": ["NOERROR", "NXDOMAIN", "SERVFAIL", "REFUSED", "NOTIMP", "FORMERR"],
    "outcome": ["answered", "response_limit", "rate_limited", "dropped"],
    "component_id": [f"component_{i}" for i in range(30)],
    "intentional": ["true", "false"],
    "service": [f"service-{i}" for i in range(25)],
    "level": ["debug", "info", "notice", "warning", "error", "critical"],
    "mode": ["idle", "iowait", "irq", "nice", "softirq", "steal", "system", "user"],
    "mountpoint": ["/"],
    "fstype": ["ext4"],
    "file": ["/var/lib/node_exporter/cdnfoundry_packet_filter.prom"],
    "server": ["pdns-auth"],
    "lmdb": ["zones", "shard-1"],
    "syncer_instance": ["primary"],
}
EXPORTER = r'''
import gzip, http.server, itertools, json, sys
spec = json.load(open("/card/spec.json"))
lines = []
for metric, labels in spec["families"].items():
    for combination in itertools.product(*(spec["values"][label] for label in labels)):
        body = ",".join(f'{k}="{v}"' for k, v in zip(labels, combination))
        lines.append(f"{metric}{{{body}}} 1" if body else f"{metric} 1")
# What a region keeps to itself: per domain, per CPU and per device series.
lines += [f'cdnf_domain_requests_total{{domain="d{i}.example.com"}} 1' for i in range(200)]
lines += [f'node_cpu_seconds_total{{cpu="{c}",mode="{m}"}} 1' for c in range(16) for m in spec["values"]["mode"]]
lines += [f'node_disk_reads_completed_total{{device="sd{i}"}} 1' for i in range(8)]
payload = gzip.compress(("\n".join(lines) + "\n").encode())

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(payload)

print(len(lines), flush=True)
http.server.ThreadingHTTPServer(("0.0.0.0", 9100), Handler).serve_forever()
'''
containers: list[str] = []


def docker(*arguments: str, check: bool = True) -> str:
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=600)
    if check and result.returncode:
        raise RuntimeError(f"docker {' '.join(arguments[:3])}: {result.stderr.strip()}")
    return result.stdout


def run(name: str, *arguments: str) -> None:
    containers.append(f"{RUN}-{name}")
    docker("run", "-d", "--name", f"{RUN}-{name}", "--network", RUN, "--network-alias", name, *arguments)


def query(host: str, expression: str) -> float:
    out = docker("exec", f"{RUN}-{host}", "wget", "-qO-", f"http://127.0.0.1:9090/api/v1/query?query={quote(expression)}", check=False)
    result = json.loads(out)["data"]["result"] if out else []
    return float(result[0]["value"][1]) if result else 0


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix=RUN))
    work.chmod(0o755)
    try:
        families = {}
        for metric, (labels, _) in cluster.FEDERATED.items():
            if metric != "up":
                families[metric] = [label for label in labels if label != "device"]
        (work / "spec.json").write_text(json.dumps({"families": families, "values": VALUES}))
        (work / "exporter.py").write_text(EXPORTER)
        documents = cluster.rule_documents(ROOT / "docker/prometheus")
        (work / "regional.yml").write_text(cluster.dump(documents["regional/rules.yml"]))
        (work / "central.yml").write_text(cluster.dump(documents["central/federation-rules.yml"]))
        for region in REGIONS:
            targets = [{"targets": ["exporter:9100"], "labels": {"node": f"{region}-{i}", "role": "edge", "region": region, "location": region,
                                                                  "pop": f"{region}-{i}", "instance": f"{region}-{i}:9100"}} for i in range(HOSTS_PER_REGION)]
            (work / f"{region}.yml").write_text(json.dumps({"global": {"scrape_interval": "15s", "evaluation_interval": "15s"}, "rule_files": ["/card/regional.yml"],
                                                           "scrape_configs": [{"job_name": "node", "static_configs": targets}]}))
        jobs = [{"job_name": f"federate-{region}", "honor_labels": True, "metrics_path": "/federate", "params": {"match[]": ['{__name__=~"fed:.*"}']},
                 "scrape_interval": "15s", "scrape_timeout": "10s",
                 "static_configs": [{"targets": [f"{region}:9090"], "labels": {"federated": region, "replica": replica}} for replica in ("a", "b")],
                 "relabel_configs": [{"target_label": "job", "replacement": "federate"}, {"source_labels": ["replica"], "target_label": "instance"}]} for region in REGIONS]
        (work / "central-config.yml").write_text(json.dumps({"global": {"scrape_interval": "15s", "evaluation_interval": "15s"}, "rule_files": ["/card/central.yml"],
                                                            "scrape_configs": jobs}))
        for path in work.iterdir():
            path.chmod(0o644)
        docker("network", "create", "--internal", RUN)
        mount = ["-v", f"{work}:/card:ro"]
        run("exporter", "--memory", "512m", *mount, PYTHON, "python", "/card/exporter.py")
        for region in REGIONS:
            run(region, "--memory", "2g", *mount, IMAGE, f"--config.file=/card/{region}.yml", "--storage.tsdb.path=/prometheus")
        run("central", "--memory", "2g", *mount, IMAGE, "--config.file=/card/central-config.yml", "--storage.tsdb.path=/prometheus")
        hosts = len(REGIONS) * HOSTS_PER_REGION
        deadline = time.monotonic() + 420
        while query("central", 'count(up{federated!=""})') < hosts:
            if time.monotonic() > deadline:
                raise AssertionError("The central Prometheus did not receive every host")
            time.sleep(5)
        time.sleep(45)  # two more scrapes and evaluations, so every series is in the head
        raw = query(REGIONS[0], 'count({job="node",__name__!~"fed:.*|ALERTS.*|up|scrape_.*"})') / HOSTS_PER_REGION
        federated = query(REGIONS[0], 'count({__name__=~"fed:.*"})') / HOSTS_PER_REGION
        head = query("central", "prometheus_tsdb_head_series") or query("central", 'count({__name__!=""})')
        leaked = query("central", 'count({domain!=""} or {cpu!=""} or {device!=""})')
        print(f"hosts={hosts} synthetic_series_per_host={raw:.0f} federated_series_per_host={federated:.0f} central_active_series={head:.0f} limit={LIMIT}")
        assert leaked == 0, f"{leaked} series with a domain, CPU or device label reached the centre"
        assert 0 < head < LIMIT, f"central active series {head}"
        print("passed")
        return 0
    finally:
        for name in containers:
            docker("rm", "-f", "-v", name, check=False)
        docker("network", "rm", RUN, check=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
