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

# (dashboard uid, panel title): why no rollup answers it.
RECORDED = {
    ("cdnf-origin-health", "Failover events (1h)"): "origin transition is not in any rollup",
    ("cdnf-origin-health", "Failover events"): "origin transition is not in any rollup",
    ("cdnf-dns-abuse", "Top client networks"): "client networks are not in any rollup",
    ("cdnf-l7-flood", "Top client networks"): "client networks are not in any rollup",
    ("cdnf-l7-flood", "Top user agents"): "user agents are not in any rollup",
    ("cdnf-l7-flood", "Top paths"): "paths are not in any rollup",
    ("cdnf-security-overview", "Client-side reports"): "client reports are not in any rollup",
    ("cdnf-security-overview", "Firewall rules that matched"): "counts rule matches including the managed WAF; the rule rollup excludes it",
    ("cdnf-telemetry-integrity", "Ingest delay"): "freshness of the newest raw event",
    ("cdnf-telemetry-pipeline", "Slowest PoP delay"): "freshness of the newest raw event per PoP",
    ("cdnf-telemetry-pipeline", "Ingest delay by PoP"): "freshness of the newest raw event per PoP",
    ("cdnf-waf", "Processing time p95"): "WAF processing time is not in any rollup",
    ("cdnf-waf", "WAF processing time"): "WAF processing time is not in any rollup",
    ("cdnf-waf", "Top rules"): "managed WAF rule ids are not in any rollup",
    ("cdnf-waf", "Top rules by domain"): "managed WAF rule ids are not in any rollup",
    ("cdnf-waf", "Requests for the selected rule"): "a list of requests for one rule",
    ("cdnf-waf", "Upload scanning"): "upload verdicts are not in any rollup",
    ("cdnf-request-trace", "Edge log"): "lookup of one request by id",
    ("cdnf-request-trace", "Edge time"): "lookup of one request by id",
    ("cdnf-request-trace", "Origin time"): "lookup of one request by id",
    ("cdnf-request-trace", "Status"): "lookup of one request by id",
    ("cdnf-request-trace", "Cache"): "lookup of one request by id",
    ("cdnf-query-samples", "Who triggered a WAF rule"): "client networks are not in any rollup",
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
