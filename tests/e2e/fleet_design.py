#!/usr/bin/env python3
"""Choose a design, install its first stage, and continue after the install stopped and Fleet was restarted.

The real Fleet CLI, engine, vault, design operations and install order run unchanged, and every step is a new process over the
same vault file, which is what a restart of Fleet is. The hosts are simulated: SSH, the release manifest, the DNS check and the
bootstrap of a host are replaced, so no container, host or network is used. This qualifies the design and its progress; it
cannot qualify the install of a real host, which `deploy` and `node add` do and which this design does not change.

Run: python3 tests/e2e/fleet_design.py
Needs no hosts, no Docker and no network. Exit code 0 only when every check passed.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import engine as engine_module  # noqa: E402
from cdnfoundry_fleet.actions import Outcome  # noqa: E402
from cdnfoundry_fleet.cli import main as fleet_cli  # noqa: E402
from cdnfoundry_fleet.ssh import Result  # noqa: E402
from cdnfoundry_fleet.vault import Vault  # noqa: E402

RELEASE = {"release": "v2.0.0", "images": {"app": "sha256:" + "1" * 64}, "roles": {}}


class SimulatedHosts:
    def run(self, target: Any, command: str, **_: Any) -> Result:
        return Result(0, "", "")

    def ensure_fleet_key(self) -> str:
        return "ssh-ed25519 AAAA cdnfoundry-fleet"

    def pin_host_key(self, target: Any) -> str:
        return "SHA256:simulated"


def install(vault_path: Path, output: Path, stop_after: int) -> int:
    """One Fleet process that installs what is pending. With `stop_after` the install of the host after that many fails."""
    done: list[str] = []

    def bootstrap(self: Any, name: str, **_: Any) -> Outcome:
        if stop_after and len(done) == stop_after:
            return Outcome(False, [], failed=f"{name}:activate", detail="simulated failure")
        self.mark_installed(name)
        done.append(name)
        return Outcome(True, [name])

    engine_module.FleetEngine.bootstrap = bootstrap
    engine_module.FleetEngine.release_manifest = lambda self, which="current": RELEASE if which == "current" else None
    engine_module.FleetEngine.check_dns = lambda self: {r["name"]: (True, "ok") for group in self.dns_names() for r in group}
    engine_module.FleetEngine.test_connection = lambda self, name: None
    with Vault(vault_path, os.environ["CDNF_FLEET_PASSPHRASE"]).session() as work:
        engine = engine_module.FleetEngine(work, ROOT, output, transport=SimulatedHosts(), say=lambda _m: None)
        outcome = engine.deploy({name: ("DE", "EU") for name in engine.pending_nodes()})
    print(json.dumps({"installed": done}))
    return 0 if outcome is None else 3


def cli(vault: Path, *args: str) -> tuple[int, str]:
    run = subprocess.run([sys.executable, "-m", "cdnfoundry_fleet", *args, "--vault", str(vault)], capture_output=True, text=True,
                         timeout=300, env={**os.environ, "PYTHONPATH": str(ROOT / "scripts")}, cwd=ROOT)
    return run.returncode, run.stdout + run.stderr


def status(vault: Path) -> dict[str, Any]:
    code, text = cli(vault, "topology", "status", "--json")
    if code:
        raise SystemExit(text)
    return json.loads(text[text.index("{"):])


def main() -> int:
    if sys.argv[1:2] == ["--install"]:
        return install(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]))
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'} {name}" + (f": {detail}" if detail and not ok else ""))

    os.environ["CDNF_FLEET_PASSPHRASE"] = secrets.token_urlsafe(18)
    with tempfile.TemporaryDirectory(prefix="cdnf-design-e2e-") as tmp:
        vault, output = Path(tmp) / "fleet.db", Path(tmp) / "bundles"
        with open(os.devnull, "w") as quiet:
            stdout, sys.stdout = sys.stdout, quiet
            try:
                fleet_cli(["init", "--vault", str(vault), "--non-interactive", "--operator-domain", "ops.example.test",
                           "--platform-domain", "cdn.example.test", "--release", "v2.0.0"])
            finally:
                sys.stdout = stdout
        code, text = cli(vault, "topology", "choose", "--design", "regional-ha", "--regions", "eu:frankfurt,amsterdam")
        check("a design is chosen", code == 0, text)
        found = status(vault)
        first = [p for p in found["places"] if p["stage"] == found["current_stage"] and p["need"] == "needed"]
        check("the first stage has places and all are free", bool(first) and all(p["state"] == "free" for p in first), str(first))
        names = []
        for number, place in enumerate(first, start=1):
            name = place["id"]
            code, text = cli(vault, "topology", "assign", "--place", place["id"], "--node", name, "--public-ipv4", f"203.0.113.{number + 10}",
                             "--location", place["location"] or "frankfurt", "--region", place["region"] or "eu")
            check(f"a server is placed in {place['id']}", code == 0, text)
            names.append(name)
        found = status(vault)
        check("the places are assigned and nothing is installed", {p["state"] for p in found["places"] if p["node"]} == {"assigned"})

        code, text = cli(vault, "ssh-defaults")
        check("each new server gets the default SSH login, the step the guide gives before the first install", code == 0, text)

        stop = [sys.executable, str(Path(__file__).resolve()), "--install", str(vault), str(output)]
        stopped = subprocess.run([*stop, "1"], capture_output=True, text=True, timeout=300)
        check("the install stops after one host", stopped.returncode == 3, stopped.stdout + stopped.stderr)
        found = status(vault)
        held = sorted(p["state"] for p in found["places"] if p["node"])
        check("after a restart the design shows one host in service and the rest assigned", held == ["assigned"] * (len(names) - 1) + ["in-service"] and found["current_stage"] == first[0]["stage"], str(held))
        again = subprocess.run([*stop, "0"], capture_output=True, text=True, timeout=300)
        check("the next run installs the rest", again.returncode == 0, again.stdout + again.stderr)
        found = status(vault)
        states = {p["id"]: p["state"] for p in found["places"] if p["node"]}
        check("every placed server is in service", set(states.values()) == {"in-service"}, str(states))
        check("the design moves to the next stage", found["current_stage"] != first[0]["stage"], str(found["current_stage"]))
        code, text = cli(vault, "topology", "status")
        check("status says which places are still missing", code == 0 and "Still missing:" in text, text)
    failed = [name for name, ok, _ in checks if not ok]
    print(f"{len(checks) - len(failed)} of {len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
