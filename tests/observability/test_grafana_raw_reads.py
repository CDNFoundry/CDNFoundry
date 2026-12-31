#!/usr/bin/env python3
"""Grafana panels read rollups. A panel that reads raw request or DNS events must be recorded here with the reason.

A chart over a range longer than an hour reads the hourly or per-minute aggregates. Raw events (`cdnf.edge_events`,
`cdnf.dns_events`) are kept 7 days and are read across domains only where no rollup holds the answer, and then only inside
a window the query itself caps. A new raw read fails this test until it is added below with its reason and its cap; a
recorded panel that no longer reads raw events fails it too, so the record shrinks as panels move to rollups.
"""

from __future__ import annotations

import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
DASHBOARDS = ROOT / "docker" / "grafana" / "dashboards"
RAW = re.compile(r"cdnf\.(edge_events|dns_events)\b")
# A raw read states its own cap: a fixed look-back, or a lookup by one request id.
SPAN = re.compile(r"([1-9]|1\d|2[0-4])h")
CAPPED = re.compile(r"INTERVAL [1-7] (DAY|HOUR)|request_id = ")

# (dashboard uid, panel title): why no rollup answers it with equal numbers. A panel moves only when a rollup gives the same
# figures: the same rows counted, the same columns, and no coarser time than the panel shows. refused_hourly holds refused
# requests only, so a panel that counts every request by client network cannot use it.
TRANSITION = "no rollup has the origin transition; the traffic rollups hold the origin role that served, not the change of role"
NETWORKS = "no rollup of all requests or queries has client addresses (refused_hourly holds refused requests only)"
FRESHNESS = "the age in seconds of the newest event; the 1-minute rollup knows the minute only"
WAF_TIME = "percentile over every inspected request, including those measured as 0; the latency rollup leaves the 0 samples out, is hourly, and merges an approximate digest"
RULE_IDS = "no rollup has the managed WAF rule id"
ONE_REQUEST = "lookup of one request by id"
RECORDED = {
    ("cdnf-origin-health", "Failover events (1h)"): TRANSITION,
    ("cdnf-origin-health", "Failover events"): TRANSITION,
    ("cdnf-dns-abuse", "Top client networks"): NETWORKS,
    ("cdnf-l7-flood", "Top client networks"): NETWORKS,
    ("cdnf-l7-flood", "Top user agents"): "no rollup has user agents",
    ("cdnf-l7-flood", "Top paths"): "no rollup has paths",
    ("cdnf-security-overview", "Client-side reports"): "no rollup has client reports",
    ("cdnf-security-overview", "Firewall rules that matched"): "the rule rollup leaves out the managed WAF, which this panel lists, and is hourly where the panel is a rolling 7 days to the second",
    ("cdnf-telemetry-integrity", "Ingest delay"): FRESHNESS,
    ("cdnf-telemetry-pipeline", "Slowest PoP delay"): FRESHNESS,
    ("cdnf-telemetry-pipeline", "Ingest delay by PoP"): FRESHNESS,
    ("cdnf-waf", "Processing time p95"): WAF_TIME,
    ("cdnf-waf", "WAF processing time"): WAF_TIME,
    ("cdnf-waf", "Top rules"): RULE_IDS,
    ("cdnf-waf", "Top rules by domain"): RULE_IDS,
    ("cdnf-waf", "Requests for the selected rule"): "a list of single requests with their path and request id",
    ("cdnf-waf", "Upload scanning"): "no rollup has upload verdicts",
    ("cdnf-request-trace", "Edge log"): ONE_REQUEST,
    ("cdnf-request-trace", "Edge time"): ONE_REQUEST,
    ("cdnf-request-trace", "Origin time"): ONE_REQUEST,
    ("cdnf-request-trace", "Status"): ONE_REQUEST,
    ("cdnf-request-trace", "Cache"): ONE_REQUEST,
    ("cdnf-query-samples", "Who triggered a WAF rule"): "no rollup has both the managed WAF rule id and client addresses",
}


def raw_readers() -> dict[tuple[str, str], list[tuple[str, str]]]:
    found: dict[tuple[str, str], list[tuple[str, str]]] = {}

    def walk(panels: list[dict]):
        for panel in panels:
            yield from walk(panel["panels"]) if "panels" in panel else [panel]

    for path in sorted(DASHBOARDS.rglob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        for panel in walk(document.get("panels", [])):
            for target in panel.get("targets", []):
                sql = target.get("rawSql") or target.get("query") or ""
                if RAW.search(sql):
                    found.setdefault((document["uid"], panel.get("title", "")), []).append((sql, str(panel.get("timeFrom", ""))))
    return found


class GrafanaRawReadsTest(unittest.TestCase):
    def test_every_raw_read_is_recorded(self) -> None:
        unrecorded = sorted(set(raw_readers()) - set(RECORDED))
        self.assertEqual([], unrecorded, "these panels read raw events across domains; use a rollup or record the reason")

    def test_the_record_lists_only_panels_that_still_read_raw_events(self) -> None:
        stale = sorted(set(RECORDED) - set(raw_readers()))
        self.assertEqual([], stale, "these panels moved to a rollup; remove them from the record")

    def test_every_raw_read_states_its_own_window(self) -> None:
        # A panel can also fix its own span (timeFrom), which the dashboard range then cannot widen.
        unbounded = [key for key, queries in raw_readers().items() if not all(CAPPED.search(sql) or SPAN.fullmatch(span) for sql, span in queries)]
        self.assertEqual([], sorted(unbounded), "a raw read needs a look-back of at most 7 days, a fixed panel span of at most a day, or a single request id")


if __name__ == "__main__":
    unittest.main()
