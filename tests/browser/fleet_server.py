#!/usr/bin/env python3
"""Serves the local fleet web for the browser suite: a disposable vault with seeded nodes, on 127.0.0.1 only.

Nothing here touches a real fleet. Every node points at a closed local port, so a check fails fast and realistically.
"""
from __future__ import annotations

import os
import json
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import actions, patches  # noqa: E402
from cdnfoundry_fleet.cli import main  # noqa: E402
from cdnfoundry_fleet.progress import plan_steps  # noqa: E402
from cdnfoundry_fleet.ssh import Target, save_target, SshTransport, Result  # noqa: E402
from cdnfoundry_fleet.state import FleetState  # noqa: E402
from cdnfoundry_fleet.vault import Vault  # noqa: E402
from cdnfoundry_fleet import web_map, web_topology  # noqa: E402
from cdnfoundry_fleet.web import FleetWeb, esc, make_server, table  # noqa: E402

PORT = int(os.environ.get("CDNF_FLEET_BROWSER_PORT", "18765"))
# name, role, IPv4, IPv6, region, location, provider. Both DNS nodes sit in one location, so the Topology page shows a finding.
NODES = [
    ("control-1", "control", "203.0.113.10", None, "eu", "frankfurt", "example-cloud"),
    ("dns-1", "dns", "203.0.113.20", "2001:db8::20", "eu", "frankfurt", "example-cloud"),
    ("dns-2", "dns", "203.0.113.21", None, "eu", "frankfurt", "example-cloud"),
    ("pop-singapore-a", "edge", "203.0.113.30", None, "as", "singapore", "example-hosting"),
    ("pop-frankfurt-with-a-very-long-point-of-presence-name", "edge", "203.0.113.31", "2001:db8::31", "eu", "frankfurt", "example-cloud"),
    ("monitoring-1", "monitoring", "203.0.113.40", None, "eu", "frankfurt", "example-cloud"),
]

BACKUPS = [{'status':'succeeded','snapshot_id':'a'*64,'size_bytes':1253702,'created_at':'2026-11-21 16:41:38'},
           {'status':'failed','snapshot_id':None,'size_bytes':None,'created_at':'2026-11-20 16:41:38'}]


class FixtureTransport(SshTransport):
    def run(self, target, command, **kwargs):
        if '->limit(25)' in command and 'table("backups")' in command:
            return Result(0, json.dumps(BACKUPS), '')
        return super().run(target, command, **kwargs)


IMAGE = "ghcr.io/cdnfoundry/cdnfoundry-{}@sha256:{}"
PATCH_RUNNING = {"release": "v2.0.0", "env_images": {"CDNF_CORE_IMAGE": IMAGE.format("core", "a" * 64), "CDNF_WEB_IMAGE": IMAGE.format("web", "b" * 64)}}
PATCH = patches.PatchCheck(
    "v2.0.0", patch="v2.0.2", chain=["v2.0.1", "v2.0.2"],
    fixes=[{"id": "GHSA-aaaa-bbbb-cccc", "ecosystem": "composer", "package": "guzzlehttp/psr7", "from": "2.7.0", "to": "2.7.1", "severity": "HIGH",
            "url": "https://github.com/advisories/GHSA-aaaa-bbbb-cccc"},
           {"id": "CVE-2026-00000", "ecosystem": "image", "package": "docker.io/library/postgres:17.6-alpine3.22",
            "from": "docker.io/library/postgres@sha256:" + "d" * 64, "to": "docker.io/library/postgres@sha256:" + "e" * 64, "severity": "CRITICAL", "url": ""},
           {"id": "GO-2026-0000", "ecosystem": "go", "package": "golang.org/x/net", "from": "0.38.0", "to": "0.38.1", "severity": "MODERATE",
            "url": "https://osv.dev/vulnerability/GO-2026-0000"}],
    checks={key: (True, "") for key in ("signed", "built", "content", "database", "config")},
    env_images={**PATCH_RUNNING["env_images"], "CDNF_CORE_IMAGE": IMAGE.format("core", "c" * 64)},
    status={"run_at": "2026-12-14T03:23:00Z", "result": "published"})

# A fleet with every role for the map scenes: a stale edge, a failed hub, one host being rolled out, and one cell over its bound.
MAP_NODES = [
    ("fx-control", "control", "eu", "frankfurt"), ("fx-standby", "control", "eu", "amsterdam"), ("fx-dns-a", "dns", "eu", "frankfurt"), ("fx-dns-edge", "dns-edge", "as", "singapore"),
    ("fx-hub-eu", "hub", "eu", "frankfurt"), ("fx-hub-as", "hub", "as", "singapore"), ("fx-store", "object-store", "eu", "frankfurt"), ("fx-usage", "usage", "eu", "frankfurt"),
    ("fx-monitoring", "monitoring", "eu", "frankfurt"), ("fx-edge-as-1", "edge", "as", "singapore"), ("fx-edge-as-2", "edge", "as", "singapore"),
    *[(f"fx-edge-eu-{i}", "edge", "eu", "frankfurt") for i in range(1, 9)],
]
MAP_STALE, MAP_FAILED, MAP_BUSY = "fx-edge-as-2", "fx-hub-as", "fx-edge-eu-2"
MAP_HARDWARE = {"cpu_cores": 8, "mem_total_mb": 16384, "disks": [{"label": "system", "total_gb": 160.0}]}

# The private network links of a fleet with every kind of path and every state a check can find.
LONG_NODE = "fx-pop-frankfurt-with-a-very-long-point-of-presence-name"
LINKS = {
    "fx-control|fx-standby": {"path": "private", "addresses": {"fx-control": "10.20.0.1", "fx-standby": "10.20.0.2"}},
    f"fx-control|{LONG_NODE}": {"path": "tunnel", "addresses": {"fx-control": "10.213.0.1", LONG_NODE: "10.213.0.3"}},
    "fx-control|fx-edge-as-1": {"path": "tunnel", "addresses": {"fx-control": "fd4e:c3f1:9a20::1", "fx-edge-as-1": "fd4e:c3f1:9a20::4"}},
    "fx-control|fx-usage": {"path": "entered", "addresses": {"fx-control": "10.20.0.1", "fx-usage": "10.20.0.9"}},
}
LINKS_CHECKED = {"enabled": True, "checked_at": "2026-12-14 03:23", "links": [
    {"nodes": ["fx-control", "fx-standby"], **LINKS["fx-control|fx-standby"], "handshake": None, "problem": ""},
    {"nodes": ["fx-control", LONG_NODE], **LINKS[f"fx-control|{LONG_NODE}"], "handshake": 42, "problem": ""},
    {"nodes": ["fx-control", "fx-edge-as-1"], **LINKS["fx-control|fx-edge-as-1"], "handshake": None, "problem": "no recent handshake: check UDP between the public addresses"},
]}

# How long each kind of upgrade step takes in the documentation scene, in seconds.
STEP_SECONDS = {"prepull": 41.2, "provision": 7.4, "upload": 2.1, "validate": 16.8, "drain": 338.4, "activate": 33.5, "gate": 12.9, "undrain": 11.6}
UPGRADE_RELEASE = "v2.1.0"


class FixtureWeb(FleetWeb):
    """The real fleet web, plus one fixture-only page that starts a rolling upgrade for the documentation screenshot.

    The steps come from the real upgrade planner for the seeded hosts. The action runs no SSH command: it marks the
    first hosts done, leaves the next step running, and holds the action open so the live view can be captured.
    """

    fixture_running: dict | None = None

    def page(self, path: str, query: dict[str, list[str]]) -> tuple[int, str]:
        if path == "/fixture/security-patch":
            # A verified patch of a running release, as a check would leave it. No check reaches GitHub or the checkout.
            self.fixture_running, self.patch_found = PATCH_RUNNING, PATCH
            return 200, self.layout(path, "Fixture", '<p><a href="/security">Open Security</a></p>')
        if path == "/fixture/design":
            regions = "eu:frankfurt,amsterdam;as:singapore"
            self._sync("topology choose", lambda e: e.design_ops().choose("multi-region", {"regions": regions}), "/design", "Design chosen")
            return 200, self.layout(path, "Fixture", '<p><a href="/design">Open the design</a></p>')
        if path == "/fixture/links":
            return 200, self.layout(path, "Private network links", web_topology.links_section(LINKS, [*LINKS, "fx-control|fx-hub-as"], LINKS_CHECKED, table)
                                    + '<div class="actions">' + self.action_form("/topology/links", "Check the links", inline=True) + "</div>")
        if path == "/fixture/installed":
            # One PoP as an install would leave it, so its page shows the removal and role change plans.
            with self.exclusive(), self.vault.session() as work:
                self._engine(work).mark_installed("pop-singapore-a")
            return 200, self.layout(path, "Fixture", '<p><a href="/nodes/pop-singapore-a">Open the installed PoP</a></p>')
        if path == "/fixture/map":
            return 200, self.layout(path, "Fleet map", self._fixture_map())
        if path != "/fixture/rolling-upgrade":
            return super().page(path, query)
        job = self.run_job("Rolling upgrade", self._staged_upgrade, "upgrade")
        return 200, self.layout(path, "Fixture", f'<p><a href="/jobs/{esc(job.id)}">Open the rolling upgrade</a></p>')

    def _fixture_map(self) -> str:
        now = time.time()
        nodes = {n: {"role": r, "region": region, "location": loc, "pop": n, "enabled": True} for n, r, region, loc in MAP_NODES}
        state = {"global": {"release": "v2.1.0"}, "nodes": nodes, "ha": {"standby": "fx-standby"}, "features": {"monitoring": {"mode": "dedicated", "host": "fx-monitoring"}}}
        live = {n: {"state": "offline" if n == MAP_FAILED else "online", "at": now - (900 if n == MAP_STALE else 4)} for n in nodes}
        model = web_map.build(state, live=live, results={}, hardware={n: MAP_HARDWARE for n in nodes}, installed=set(nodes), busy={MAP_BUSY}, now=now, interval=60)
        return web_map.render(model)

    def _patches_page(self, current):
        return super()._patches_page(current or self.fixture_running)

    def _staged_upgrade(self, engine) -> None:
        state = engine.state()
        roles = {node["role"] for node in state["nodes"].values()}
        target = {"release": UPGRADE_RELEASE, "irreversible_migration": False, "images": {"core": "sha256:" + "b" * 64}, "configs": {},
                  "roles": {role: {"images": ["core"]} for role in roles}}
        plan = actions.plan_upgrade(state["nodes"], None, target, drain=True)
        tracker = engine.progress
        tracker.plan(plan_steps(plan))
        hosts = list(dict.fromkeys(step.node for step in plan.steps))
        engine.say(f"Preparing {len(hosts)} hosts at the same time: {', '.join(sorted(hosts))}")
        prepulls = [step for step in plan.steps if step.kind == "prepull"]
        rest = [step for step in plan.steps if step.kind != "prepull"]
        finished = prepulls + rest[: len(rest) // 2]
        for step in finished:
            self._finish(tracker, engine, step)
        running = rest[len(rest) // 2]
        tracker.step(running.id, "running")
        engine.say(f"{running.label()}: started")
        threading.Event().wait()

    @staticmethod
    def _finish(tracker, engine, step) -> None:
        tracker.step(step.id, "running")
        for item in tracker.steps:
            if item["id"] == step.id:
                item["at"] = time.time() - STEP_SECONDS[step.kind]
        tracker.step(step.id, "ok")
        engine.say(f"{step.label()}: ok")


def main_() -> None:
    passphrase = secrets.token_urlsafe(18)
    os.environ["CDNF_FLEET_PASSPHRASE"] = passphrase
    work = Path(tempfile.mkdtemp(prefix="cdnf-fleet-browser-"))
    vault_path = work / "fleet.db"
    main(["init", "--vault", str(vault_path), "--non-interactive", "--operator-domain", "ops.example.test",
          "--platform-domain", "cdn.example.test", "--release", "v2.0.0"])
    vault = Vault(vault_path, passphrase)
    with vault.session() as session:
        store = FleetState(session)
        state = store.load()
        for name, role, ipv4, ipv6, region, location, provider in NODES:
            state = store.add_node(state, {"name": name, "role": role, "public_ipv4": ipv4, "public_ipv6": ipv6, "region": region, "location": location, "provider": provider})
            save_target(session, Target(name, "127.0.0.1", 1, "root"))
    vault.record("setup", '{"operator": "fixture", "title": "Seed the browser fixture"}')
    server = make_server(FixtureWeb(vault, ROOT, work / "bundles", transport_factory=FixtureTransport), "127.0.0.1", PORT)
    print(f"fleet web fixture on http://127.0.0.1:{PORT}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main_()
