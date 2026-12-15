from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from test_web import add_node, get, post, served, wait_job  # noqa: E402,F401

from cdnfoundry_fleet import patches as sp  # noqa: E402
from cdnfoundry_fleet.engine import ControlActions, FleetEngine  # noqa: E402

RUNNING = {"release": "v2.0.0", "env_images": {"CDNF_CORE_IMAGE": "ghcr.io/cdnfoundry/cdnfoundry-core@sha256:" + "a" * 64,
                                               "CDNF_WEB_IMAGE": "ghcr.io/cdnfoundry/cdnfoundry-web@sha256:" + "b" * 64}}
FIX = {"id": "GHSA-aaaa-bbbb-cccc", "ecosystem": "composer", "package": "vendor/library", "from": "1.0.0", "to": "1.0.1", "severity": "HIGH",
       "url": "https://github.com/advisories/GHSA-aaaa-bbbb-cccc"}
CHECKS = {"signed": (True, ""), "built": (True, ""), "content": (True, ""), "database": (True, ""), "config": (True, "")}


def verified(**more) -> sp.PatchCheck:
    images = {**RUNNING["env_images"], "CDNF_CORE_IMAGE": "ghcr.io/cdnfoundry/cdnfoundry-core@sha256:" + "c" * 64}
    return sp.PatchCheck("v2.0.0", patch="v2.0.1", chain=["v2.0.1"], fixes=[FIX], checks=dict(CHECKS), env_images=images,
                         status={"run_at": "2026-12-14T03:00:00Z", "result": "published"}, **more)


@pytest.fixture()
def patched(served, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    web, port = served
    found = {"value": verified()}
    reports: list[dict] = []
    monkeypatch.setattr(FleetEngine, "release_manifest", lambda self, name="current": RUNNING if name == "current" else None)
    monkeypatch.setattr(FleetEngine, "patch_check", lambda self, fetch=True: found["value"])
    monkeypatch.setattr(ControlActions, "report_patch", lambda self, outcome: reports.append(outcome))
    runs: list[list[str]] = []
    real = sp.Schedule
    monkeypatch.setattr(sp, "Schedule", lambda: _schedule(real, tmp_path, runs))
    return web, port, found, reports, runs


def settled(web, port: int, location: str) -> str:
    """The job page once the job has also sealed the vault (it reports the result just before it seals)."""
    body = wait_job(port, location)
    for _ in range(100):
        if not web.write_lock.locked():
            return body
        time.sleep(0.05)
    raise AssertionError("the job did not release the lock")


def _schedule(real: type, tmp_path: Path, runs: list[list[str]]) -> sp.Schedule:
    def run(command, **_options):
        runs.append(command)
        return SimpleNamespace(returncode=0, stdout="active\n", stderr="")

    return real(tmp_path / "units", run=run)


def test_patches_live_in_the_one_security_page_and_say_when_no_release_runs(served) -> None:
    _, port = served
    status, body, _ = get(port, "/security")
    assert status == 200 and '<a href="/security" aria-current=page>Security</a>' in body
    assert body.count('href="/security"') == 1 and 'href="/patches"' not in body
    assert body.index("<h2>Security patch</h2>") < body.index("<h2>Automatic security patches</h2>") < body.index("<h2>Known vulnerabilities</h2>")
    assert "No release is running yet" in body and "Needs attention" not in body


def test_the_old_patches_address_moves_to_the_security_page(served) -> None:
    _, port = served
    status, _, response = get(port, "/patches?msg=x")
    assert status == 301 and response.getheader("Location") == "/security?msg=x"


def test_a_verified_patch_shows_its_fixes_and_checks_then_installs_after_the_plan(patched, monkeypatch: pytest.MonkeyPatch) -> None:
    web, port, _found, reports, _runs = patched
    body = get(port, "/security")[1]
    assert "has not checked for a security patch" in body
    _, _, r = post(port, "/patches/check", {"csrf": web.csrf})
    assert "v2.0.1 passed every check" in settled(web, port, r.getheader("Location"))
    body = get(port, "/security")[1]
    assert '<a href="https://github.com/advisories/GHSA-aaaa-bbbb-cccc" rel="noreferrer">GHSA-aaaa-bbbb-cccc</a>' in body
    for label in ("Signed by the project", "Built by CDNFoundry CI", "No database change", "No configuration change"):
        assert f'<span class="state ok">{label}</span>' in body
    assert "Show the plan for v2.0.1" in body and "Needs attention" not in body

    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    status, plan, _ = post(port, "/patches/plan", {"csrf": web.csrf, "patch": "v2.0.1"})
    assert status == 200 and "CDNF_CORE_IMAGE: <code>cdnfoundry-core@aaaaaaaaaaaa</code> to <code>cdnfoundry-core@cccccccccccc</code>" in plan
    assert "CDNF_WEB_IMAGE" not in plan and "<li>pop-1</li>" in plan and "Install v2.0.1" in plan

    installed: list[str] = []

    def install(engine, found, *, log):
        installed.append(found.patch)
        return {"release": found.patch, "result": "installed", "detail": f"Installed {found.patch}", "fixes": ["GHSA-aaaa-bbbb-cccc"]}

    monkeypatch.setattr(sp, "install", install)
    _, _, r = post(port, "/patches/install", {"csrf": web.csrf, "patch": "v2.0.1"})
    assert "Installed v2.0.1" in settled(web, port, r.getheader("Location")) and installed == ["v2.0.1"]
    assert reports[-1]["result"] == "installed" and reports[-1]["mode"] == "manual"
    assert '<span class="state ok">Installed</span>' in get(port, "/security")[1]
    assert "security-patch" in [h["kind"] for h in web.vault.history()]


def test_a_refused_patch_has_no_install_button_and_is_named_with_its_reason(patched) -> None:
    web, port, found, _reports, _runs = patched
    found["value"] = verified(refused="v2.0.1 changes more than a security patch may: core/app/Backdoor.php may not change")
    found["value"].checks["content"] = (False, "core/app/Backdoor.php may not change")
    settled(web, port, post(port, "/patches/check", {"csrf": web.csrf})[2].getheader("Location"))
    body = get(port, "/security")[1]
    assert "Needs attention" in body and "Fleet refused v2.0.1" in body and "Show the plan" not in body
    status, text, _ = post(port, "/patches/plan", {"csrf": web.csrf, "patch": "v2.0.1"})
    assert status == 400 and "check for a security patch again" in text


def test_stale_feed_newer_release_and_blocked_series_are_warnings_never_trust(patched) -> None:
    web, port, found, _reports, _runs = patched
    found["value"] = verified(stale=True, newer_release="v2.1.0", superseded=True, blocked="v2.0.2 lacks fixes released from security/2.0")
    settled(web, port, post(port, "/patches/check", {"csrf": web.csrf})[2].getheader("Location"))
    body = get(port, "/security")[1]
    assert "has not run since 2026-12-14T03:00:00Z" in body and "v2.1.0 is out" in body and "blocked: v2.0.2 lacks" in body
    assert "Show the plan for v2.0.1" in body


def test_a_failed_install_reports_the_rollback(patched, monkeypatch: pytest.MonkeyPatch) -> None:
    web, port, _found, reports, _runs = patched
    settled(web, port, post(port, "/patches/check", {"csrf": web.csrf})[2].getheader("Location"))
    monkeypatch.setattr(sp, "install", lambda engine, found, *, log: {"release": "v2.0.1", "result": "rolled-back", "detail": "edge-1:gate failed: health gate failed", "rolled_back": ["edge-1"]})
    body = settled(web, port, post(port, "/patches/install", {"csrf": web.csrf, "patch": "v2.0.1"})[2].getheader("Location"))
    assert "health gate failed" in body and "Rolled back: edge-1" in body and reports[-1]["result"] == "rolled-back"
    assert '<span class="state bad">Rolled back</span>' in get(port, "/security")[1]


def test_turning_automatic_patches_on_and_off(patched, tmp_path: Path) -> None:
    web, port, _found, _reports, runs = patched
    secret = tmp_path / "passphrase"
    secret.write_text("x")
    secret.chmod(0o644)
    status, body, _ = post(port, "/patches/auto/on", {"csrf": web.csrf, "window": "02:00-04:00", "passphrase_file": str(secret)})
    assert status == 400 and "chmod 600" in body
    secret.chmod(0o600)
    status, _, r = post(port, "/patches/auto/on", {"csrf": web.csrf, "window": "02:00-04:00", "passphrase_file": str(secret)})
    assert status == 303 and "Automatic+security+patches+are+on" in r.getheader("Location")
    assert ["systemctl", "--user", "enable", "--now", "cdnfoundry-fleet-patches.timer"] in runs
    service = (tmp_path / "units" / "cdnfoundry-fleet-patches.service").read_text()
    assert f"--vault {web.vault.path.resolve()}" in service and "patches auto run" in service
    body = get(port, "/security")[1]
    assert '<span class="state ok">On</span>' in body and "02:00-04:00" in body and "Turn off" in body
    post(port, "/patches/auto/off", {"csrf": web.csrf})
    assert "Turn on automatic security patches" in get(port, "/security")[1]


def test_a_paused_schedule_offers_resume(patched) -> None:
    web, port, _found, _reports, _runs = patched
    with web.vault.session() as work:
        sp.save_config(work, {"auto": True, "window": "02:00-04:00", "paused": "v2.0.1 at 2026-12-14T02:30:00Z: health gate failed"})
    body = get(port, "/security")[1]
    assert "paused after a failed install" in body and '<span class="state bad">Paused</span>' in body and ">Resume<" in body
    post(port, "/patches/auto/resume", {"csrf": web.csrf})
    assert "paused after a failed install" not in get(port, "/security")[1]


def test_automatic_patches_are_unavailable_with_an_operator_pinned_key(patched) -> None:
    web, port, _found, _reports, _runs = patched
    with web.vault.session() as work:
        (work / "releases").mkdir(parents=True, exist_ok=True)
        (work / "releases" / "trusted.pub").write_text("operator key")
    body = get(port, "/security")[1]
    assert "pinned your own release key" in body and "Turn on automatic security patches" not in body


def test_an_action_waits_while_the_cli_or_the_timer_holds_the_fleet_lock(patched) -> None:
    web, port, _found, _reports, _runs = patched
    with sp.fleet_lock(web.vault.path):
        status, body, _ = post(port, "/patches/check", {"csrf": web.csrf})
    assert status == 400 and "Another Fleet action is running" in body
    assert not web.write_lock.locked()
