"""The Compose policy check refuses what it says, and the reference page names the same root services."""
from __future__ import annotations

import importlib.util
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("check_compose_policy", ROOT / "scripts/ci/check_compose_policy.py")
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)

GOOD = {"healthcheck": {"test": ["CMD", "true"]}, "security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"], "mem_limit": 1, "pids_limit": 64,
        "read_only": True, "restart": "unless-stopped"}


def problems(name: str = "pdns-auth", **change: object) -> list[str]:
    return [line for line in policy.check({"services": {name: {**GOOD, **change}}}) if line.startswith(f"{name}:")]


class ComposePolicyTest(unittest.TestCase):
    def test_a_service_needs_limits_and_a_read_only_root(self) -> None:
        self.assertEqual([], problems())
        self.assertEqual(["pdns-auth: no process limit"], problems(pids_limit=None))
        self.assertEqual(["pdns-auth: no process limit"], problems(pids_limit=-1))
        self.assertEqual([], problems(pids_limit=None, deploy={"resources": {"limits": {"pids": 64}}}))
        self.assertEqual(["pdns-auth: no memory limit"], problems(mem_limit=None))
        self.assertEqual(["pdns-auth: writable root file system without a reason"], problems(read_only=False))

    def test_root_capabilities_need_a_reason(self) -> None:
        self.assertEqual(["pdns-auth: root capabilities without a reason"], problems(cap_add=["SETUID"]))
        self.assertEqual([], problems(cap_add=["NET_BIND_SERVICE"]))
        self.assertEqual([], problems("redis", cap_add=["SETUID"]))

    def test_the_reference_page_lists_the_same_root_services(self) -> None:
        page = (ROOT / "docs/reference/services-and-ports.md").read_text()
        table = page.split("| Service | Why it starts as root |", 1)[1].split("\n\n", 1)[0].replace("`cell-01` to `cell-08`", " ".join(f"`cell-{n:02d}`" for n in range(1, 9)))
        listed = {name for row in table.splitlines()[2:] for name in re.findall(r"`([a-z0-9-]+)`", row.split("|")[1])}
        self.assertEqual(set(policy.ROOT), listed)


if __name__ == "__main__":
    unittest.main()
