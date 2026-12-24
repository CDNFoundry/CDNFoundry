"""The control plane reads ClickHouse with a read-only account: every table it asks for has to be granted to it."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class AnalyticsGrantTests(unittest.TestCase):
    def test_every_table_the_control_plane_reads_is_granted_to_its_account(self) -> None:
        users = (ROOT / "docker/clickhouse/users.d/telemetry.xml").read_text(encoding="utf-8")
        reader = re.findall(r"<cdnf_reader>(.*?)</cdnf_reader>", users, re.S)[-1]
        granted = set(re.findall(r"GRANT SELECT ON cdnf\.(\w+)", reader))
        read = set()
        for source in (ROOT / "core/app").rglob("*.php"):
            read |= set(re.findall(r"\b(?:FROM|JOIN) cdnf\.(\w+)", source.read_text(encoding="utf-8")))
        self.assertIn("edge_events", read)
        self.assertEqual(set(), read - granted)

    def test_everything_the_control_plane_writes_or_drops_is_granted_to_its_writer(self) -> None:
        users = (ROOT / "docker/clickhouse/users.d/telemetry.xml").read_text(encoding="utf-8")
        writer = re.search(r"<cdnf_zones>(.*?)</cdnf_zones>", users, re.S).group(1)
        inserted = set()
        for source in (ROOT / "core/app").rglob("*.php"):
            inserted |= set(re.findall(r"INSERT INTO (?:cdnf\.)?([a-z_0-9]+)", source.read_text(encoding="utf-8")))
        inserted &= set(re.findall(r"cdnf\.([a-z_0-9]+)", (ROOT / "docker/clickhouse/init.sql").read_text(encoding="utf-8")))
        self.assertIn("served_zones", inserted)
        self.assertEqual(set(), inserted - set(re.findall(r"GRANT INSERT ON cdnf\.(\w+)", writer)))
        budget = (ROOT / "core/app/Support/TelemetryDiskBudget.php").read_text(encoding="utf-8")
        tiers = re.search(r"const TIERS = \[(.*?)\];", budget, re.S).group(1)
        dropped = set(re.findall(r"'([a-z_0-9]+)'(?!\s*=>)", tiers))
        self.assertIn("rule_matches_hourly", dropped)
        self.assertEqual(set(), dropped - set(re.findall(r"GRANT ALTER DELETE ON cdnf\.(\w+)", writer)))


if __name__ == "__main__":
    unittest.main()
