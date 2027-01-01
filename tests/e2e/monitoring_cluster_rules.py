"""Every alert that reads a host metric fires in both monitoring layouts, proven with promtool.

Four runs over the same situations:
  single            the repository's rule files over the raw series of one Prometheus.
  central-direct    the central files of the cluster layout over hosts the centre scrapes itself.
  regional          the regional rule file over the raw series of a region's hosts.
  central-federated the central files over what the centre reads from a region's pair. Global alerts must fire there, and
                    the per host alerts must not, because the region already raised them.
Alerts that read only the control plane are not listed: their expressions and their scrape are the same in both layouts,
which tests/fleet/test_monitoring_cluster.py checks.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import monitoring_cluster as cluster  # noqa: E402

IMAGE = "prom/prometheus:v3.13.7@sha256:51c6c8c4b7866c76507995b1a16559e32ea8e96a75f77aba60d681ff40a973b9"
SOURCE = ROOT / "docker/prometheus"
CENTRAL_JOBS = {"cdnfoundry-control", "federate", "prometheus", "alertmanager", "loki", "loki-member"}

EDGE = 'pop="pop-a",edge="e1",node="edge-1",region="eu",instance="edge-1:9100"'
HOST = 'node="edge-1",region="eu",role="edge",instance="edge-1:9100"'
COLLECTOR = 'job="operational-log-collector",node="edge-1",region="eu",instance="edge-1:9598"'
VECTOR = 'job="vector",node="edge-1",region="eu",instance="edge-1:9598"'
DNS = 'node="dns-1",region="eu",instance="dns-1:8083"'
FULL = 134217728 + 1000


def requests(status: str, per_minute: int, minutes: int = 40, cache: str = "MISS") -> tuple[str, str]:
    return f'cdnf_edge_requests_total{{{EDGE},status_class="{status}",cache_status="{cache}"}}', f"0+{per_minute}x{minutes}"


# name -> (input series, {alert: minute at which it must be firing})
SCENARIOS: dict[str, tuple[list[tuple[str, str]], dict[str, int]]] = {
    "host clock": ([(f"node_timex_sync_status{{{HOST}}}", "0x10"), (f"node_timex_offset_seconds{{{HOST}}}", "6x10")],
                   {"HostClockUnsynchronized": 5, "HostClockDrift": 5}),
    "scrapes down": ([(f'up{{job="dnsdist",{DNS}}}', "0x10"), (f'up{{job="loki",instance="log:3100"}}', "0x10"), (f"up{{{VECTOR}}}", "0x10"),
                      (f"up{{{COLLECTOR}}}", "0x10"), (f'up{{job="node",role="control",node="control-1",instance="control-1:9100"}}', "0x10"),
                      ('up{job="cdnfoundry-control",instance="web:8080"}', "0x10")],
                     {"DNSDistUnavailable": 5, "LokiUnavailable": 5, "TelemetryCollectorUnavailable": 5, "OperationalLogCollectorUnavailable": 5,
                      "ControlNodeUnreachable": 5, "ControlPlaneMetricsUnavailable": 5}),
    "dns backend": ([(f'dnsdist_server_status{{job="dnsdist",server="pdns-auth",{DNS}}}', "0x10")], {"DNSDistBackendUnavailable": 5}),
    "stream lag": ([('lightningstream_syncer_snapshots_generated_last_unix_seconds{job="dns-lightning",role="dns-primary",lmdb="zones",node="control-1",instance="control-1:8500"}', "1000x20"),
                    ('lightningstream_receiver_snapshots_last_received_seconds{job="dns-lightning",role="dns",lmdb="zones",syncer_instance="primary",node="dns-1",region="eu",instance="dns-1:8500"}', "100x20")],
                   {"DNSLightningStreamLag": 10}),
    "log delivery": ([(f'vector_component_discarded_events_total{{{COLLECTOR},component_id="loki",intentional="false"}}', "0+5x20"),
                      (f'vector_component_errors_total{{{COLLECTOR},component_id="loki"}}', "0+5x20"),
                      (f'vector_component_errors_total{{{COLLECTOR},component_id="loki_obs-1"}}', "0+5x20"),
                      (f'vector_buffer_size_bytes{{{COLLECTOR},component_id="loki"}}', "990x20"),
                      (f'vector_buffer_max_size_bytes{{{COLLECTOR},component_id="loki"}}', f"{FULL}x20")],
                     {"OperationalLogsDropped": 10, "OperationalLogDeliveryFailures": 10, "LokiCopyDeliveryFailing": 10, "OperationalLogBufferNearLimit": 10,
                      "TelemetryEventsDropped": 10, "TelemetryDeliveryFailures": 10}),
    "telemetry buffers": ([(f'vector_buffer_size_bytes{{{VECTOR},component_id="clickhouse_http"}}', "999x20"),
                           (f'vector_buffer_max_size_bytes{{{VECTOR},component_id="clickhouse_http"}}', f"{FULL}x20"),
                           (f"cdnf_telemetry_udp_receive_drops{{{HOST}}}", "0+1x20")],
                          {"TelemetryBufferNearLimit": 10, "TelemetryBufferFull": 10, "TelemetryLogLinesLost": 10}),
    "rejected events": ([(f'vector_component_discarded_events_total{{{VECTOR},component_id="safe_http",intentional="false"}}', "0+50x20")], {"TelemetryEventsRejected": 18}),
    "log host disk": ([(f'node_filesystem_avail_bytes{{job="node",mountpoint="/",fstype="ext4",{HOST}}}', "5x20"),
                       (f'node_filesystem_size_bytes{{job="node",mountpoint="/",fstype="ext4",{HOST}}}', "100x20")],
                      {"LokiHostFilesystemPressure": 15, "LokiHostFilesystemCritical": 15}),
    "error log spike": ([(f'cdnfoundry_operational_log_events{{{VECTOR},service="core",level="error"}}', "0+100x20")], {"OperationalErrorLogSpike": 10}),
    "silent service": ([(f'cdnfoundry_operational_log_events{{{VECTOR},service="edge-agent",level="info"}}', "0+10x40 400x60")], {"OperationalCriticalServiceSilent": 90}),
    "5xx": ([requests("2xx", 60), requests("5xx", 30), (f"cdnf_edge_origin_failures_total{{{EDGE}}}", "0+30x40"),
             (f"cdnf_edge_origin_duration_seconds_count{{{EDGE}}}", "0+90x40")],
            {"EdgeGlobal5xxRatioHigh": 20, "EdgePop5xxRatioHigh": 20, "EdgeOriginFailureRatioHigh": 20}),
    "cache collapse": ([(f'cdnf_edge_requests_total{{{EDGE},status_class="2xx",cache_status="HIT"}}', "0+90x1440 129600+10x60"),
                        (f'cdnf_edge_requests_total{{{EDGE},status_class="2xx",cache_status="MISS"}}', "0+10x1440 14400+90x60")], {"EdgeCacheHitCollapse": 1490}),
    "egress jump": ([(f"cdnf_edge_bytes_sent_total{{{EDGE}}}", "0+60000000x10080 604800000000+600000000x60")], {"EdgeEgressAnomaly": 10120}),
    "silent pop": ([('cdnf_edge_requests_total{pop="pop-a",edge="e1",node="edge-1",region="eu",instance="edge-1:9100",status_class="2xx",cache_status="MISS"}', "0+600x40 24000x40"),
                    ('cdnf_edge_requests_total{pop="pop-b",edge="e2",node="edge-2",region="eu",instance="edge-2:9100",status_class="2xx",cache_status="MISS"}', "0+600x80")],
                   {"PopTrafficDropped": 60}),
    "probe": ([('probe_success{job="blackbox-http",node="edge-1",region="eu",pop="pop-a",ip_version="4",instance="192.0.2.10"}', "0x420")],
              {"EdgeProbeFailing": 10, "SLOBurnEdgeAvailabilityFast": 70, "SLOBurnEdgeAvailabilitySlow": 400}),
    "waf spike": ([(f'cdnf_edge_security_events_total{{{EDGE},class="waf"}}', "0x100 0+600x30"),
                   (f'cdnf_edge_security_events_total{{{EDGE},class="cache_abuse_detected"}}', "0x100 0+600x30")], {"WafBlockSpike": 112, "CacheAbuseDetectedSpike": 112}),
    "request flood": ([(f'cdnf_edge_requests_total{{{EDGE},status_class="2xx",cache_status="MISS"}}', "0+600x100 60000+60000x20")], {"RequestFloodOnEdge": 107}),
    "domain request limit": ([(f'cdnf_edge_security_events_total{{{EDGE},class="domain_rate_exceeded"}}', "0+600x20")], {"DomainRequestLimitReached": 12}),
    "tls version share": ([(f'cdnf_edge_tls_requests_total{{{EDGE},version="TLSv1.3"}}', "0+5400x1440 7776000+600x120"),
                           (f'cdnf_edge_tls_requests_total{{{EDGE},version="TLSv1.2"}}', "0+600x1440 864000+5400x120")], {"TlsVersionShareChanged": 1515}),
    "packet filter": ([(f"cdnf_packet_filter_attached{{{HOST}}}", "0x20")], {"PacketFilterNotAttached": 15}),
    "dns flood": ([(f'cdnf_dns_queries_total{{{DNS},rcode="NXDOMAIN",outcome="answered"}}', "0+6000x20"),
                   (f'cdnf_dns_queries_total{{{DNS},rcode="REFUSED",outcome="response_limit"}}', "0+3000x20")], {"DnsNxdomainFlood": 15, "DnsResponseLimitSpike": 15}),
    "tls failures": ([(f'cdnf_edge_tls_failures_total{{{EDGE},reason="handshake"}}', "0+600x20")], {"TlsHandshakeFailureSpike": 15}),
    "burn 5xx": ([requests("2xx", 60, 420), requests("5xx", 30, 420)], {"SLOBurnEdge5xxFast": 70, "SLOBurnEdge5xxSlow": 400}),
    "burn latency": ([(f'cdnf_edge_request_duration_seconds_bucket{{{EDGE},le="0.5"}}', "0+1x420"), (f"cdnf_edge_request_duration_seconds_count{{{EDGE}}}", "0+100x420")],
                     {"SLOBurnEdgeLatencyFast": 70, "SLOBurnEdgeLatencySlow": 400}),
    "burn dns": ([(f'cdnf_dns_queries_total{{{DNS},rcode="SERVFAIL",outcome="answered"}}', "0+60x420"),
                  (f'cdnf_dns_queries_total{{{DNS},rcode="NOERROR",outcome="answered"}}', "0+600x420")], {"SLOBurnDnsAnswerFast": 70, "SLOBurnDnsAnswerSlow": 400}),
    "burn telemetry": ([(f'vector_component_discarded_events_total{{{VECTOR},component_id="clickhouse_http",intentional="false"}}', "0+60x420"),
                        (f'vector_component_sent_events_total{{{VECTOR},component_id="clickhouse_http"}}', "0+600x420")],
                       {"SLOBurnTelemetryDeliveryFast": 70, "SLOBurnTelemetryDeliverySlow": 400}),
    "burn propagation": ([('cdnfoundry_purge_pending_oldest_seconds{job="cdnfoundry-control"}', "1000x420"), ('cdnfoundry_config_pending_oldest_seconds{job="cdnfoundry-control"}', "1000x420")],
                         {"SLOBurnPurgePropagationFast": 70, "SLOBurnPurgePropagationSlow": 400, "SLOBurnConfigPropagationFast": 70, "SLOBurnConfigPropagationSlow": 400}),
    "cluster members": ([('up{job="alertmanager",instance="am-1:9093"}', "1x20"), ('up{job="alertmanager",instance="am-2:9093"}', "1x20"),
                         ('alertmanager_cluster_members{job="alertmanager",instance="am-1:9093"}', "1x20"), ('alertmanager_cluster_members{job="alertmanager",instance="am-2:9093"}', "2x20"),
                         ('up{job="prometheus",instance="hub-eu:9090"}', "0x20"), ('up{job="federate",federated="eu",instance="hub-eu:9090"}', "0x20")],
                        {"AlertmanagerClusterSplit": 15, "MonitoringMemberDown": 15, "RegionalMetricsMissing": 15}),
}
LONG_MINUTES = 1000
# These exist only in the cluster layout.
CLUSTER_ONLY = {"AlertmanagerClusterSplit", "MonitoringMemberDown", "RegionalMetricsMissing", "LokiCopyDeliveryFailing"}


def federated(series: str) -> list[str]:
    """What a region's two members hand the centre for one raw series, or the series itself when the centre scrapes it."""
    name, _, rest = series.partition("{")
    labels = dict(re.findall(r'(\w+)="([^"]*)"', rest))
    if name not in cluster.FEDERATED or labels.get("job") in CENTRAL_JOBS or labels.get("role") == "control" or labels.get("node") == "control-1":
        return [series]
    keep = {*cluster.TARGET_LABELS, *cluster.FEDERATED[name][0]}
    body = ",".join(f'{k}="{v}"' for k, v in labels.items() if k in keep)
    return [f'fed:{name}{{{body}{"," if body else ""}federated="eu",replica="{replica}"}}' for replica in ("a", "b")]


def document(rule_files: list[str], alerts: set[str], convert: bool, silent: set[str], long: bool) -> dict:
    tests = []
    for name, (inputs, expected) in SCENARIOS.items():
        if (max(expected.values()) > LONG_MINUTES) != long:
            continue
        checks = []
        for alert, minute in expected.items():
            if alert not in alerts and alert not in silent:
                continue
            checks.append({"expr": f'(count(ALERTS{{alertname="{alert}",alertstate="firing"}}) > bool 0) or vector(0)', "eval_time": f"{minute}m",
                           "exp_samples": [{"labels": "{}", "value": 1 if alert in alerts else 0}]})
        if not checks:
            continue
        series = [{"series": s, "values": values} for raw, values in inputs for s in (federated(raw) if convert else [raw])]
        tests.append({"interval": "1m", "name": name, "input_series": series, "promql_expr_test": checks})
    # The situations that compare with a day or a week ago are evaluated every five minutes, which keeps the run short.
    return {"rule_files": rule_files, "evaluation_interval": "5m" if long else "1m", "tests": tests}


def main() -> int:
    covered = {alert for _, expected in SCENARIOS.values() for alert in expected}
    documents = cluster.rule_documents(SOURCE)
    central = [key for key in documents if key.startswith("central/")]
    # The recordings the centre rebuilds come first, as their evaluation feeds the rules.
    central.sort(key=lambda key: key != "central/federation-rules.yml")
    needed = set()
    recorded = {r["record"] for d in documents.values() for g in d["groups"] for r in g["rules"] if "record" in r and r["record"].startswith(("slo:", "cdnf:"))}
    for key in central:
        for group in documents[key]["groups"]:
            for rule in group["rules"]:
                words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_:]*", rule["expr"]))
                if "alert" in rule and (rule["alert"] in cluster.HOST_ALERTS or words & (set(cluster.FEDERATED) | recorded)):
                    needed.add(rule["alert"])
    if missing := sorted(needed - covered):
        print(f"No situation raises: {', '.join(missing)}")
        return 1

    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        work.chmod(0o755)
        for key, content in documents.items():
            for group in content["groups"]:
                group.pop("interval", None)  # the test's evaluation interval applies
            (work / key).parent.mkdir(exist_ok=True)
            (work / key).write_text(cluster.dump(content), encoding="utf-8")
        originals = sorted(p.name for p in SOURCE.glob("*.yml") if p.name in cluster.CENTRAL_RULE_FILES)
        (work / "single").mkdir()
        for name in originals:
            original = yaml.safe_load((SOURCE / name).read_text(encoding="utf-8"))
            for group in original["groups"]:
                group.pop("interval", None)
            (work / "single" / name).write_text(cluster.dump(original), encoding="utf-8")
        hosts = cluster.HOST_ALERTS
        layouts = {
            "single": ([f"single/{n}" for n in originals], covered - CLUSTER_ONLY, False, set()),
            "central-direct": (central, covered, False, set()),
            "regional": (["regional/rules.yml"], covered & hosts, False, set()),
            # A per host alert of a region is raised there only; the centre must stay silent about it.
            "central-federated": (central, covered - hosts, True, covered & hosts),
        }
        runs = {f"{name}{'-long' if long else ''}": document(*arguments, long) for name, arguments in layouts.items() for long in (False, True)}
        runs = {name: content for name, content in runs.items() if content["tests"]}
        failed = 0
        for name, content in runs.items():
            (work / f"{name}.test.yml").write_text(yaml.safe_dump(content, sort_keys=False, width=1000), encoding="utf-8")
            for path in work.rglob("*"):
                path.chmod(0o755 if path.is_dir() else 0o644)
            result = subprocess.run(["docker", "run", "--rm", "--network", "none", "--name", f"monitoring-rules-{os.getpid()}", "--entrypoint", "/bin/promtool",
                                     "-v", f"{work}:/rules:ro", "-w", "/rules", IMAGE, "test", "rules", f"{name}.test.yml"], capture_output=True, text=True, timeout=600)
            count = sum(len(t["promql_expr_test"]) for t in content["tests"])
            print(f"{name}: {count} checks, {'passed' if result.returncode == 0 else 'FAILED'}", flush=True)
            if result.returncode:
                failed = 1
                print((result.stdout + result.stderr)[-6000:])
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
