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


if __name__ == "__main__":
    unittest.main()
