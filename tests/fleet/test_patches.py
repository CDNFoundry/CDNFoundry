from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdnfoundry_fleet import patches, release_trust as trust  # noqa: E402
from cdnfoundry_fleet.actions import Outcome  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402
from release_fixtures import FakeCosign, FakeGitHub, ci_manifest, git, signed_repo  # noqa: E402

NOW = dt.datetime(2026, 12, 14, 3, 0, tzinfo=dt.timezone.utc)
LOCK = '{"content-hash": "x", "packages": [{"name": "vendor/library", "version": "VERSION"}]}'
STATUS = {"schema_version": 1, "run_at": "2026-12-14T02:30:00Z", "result": "published", "latest_release": {"tag": "v9.12.41"},
          "security_branch": "security/9.12", "fixes": [], "blocked": [], "excepted": [], "sources": {}, "superseded": [], "latest_patch": {"tag": "v9.12.41"}}


@pytest.fixture()
def repo(tmp_path: Path):
    repo = signed_repo(tmp_path)
    repo.write("core/composer.lock", LOCK.replace("VERSION", "1.0.0"))
    repo.notes("v9.12.40")
    repo.commit("release")
    repo.tag("v9.12.40", key=repo.owner)
    git(repo.path, "checkout", "-q", "-b", "security/9.12")
    repo.write("core/composer.lock", LOCK.replace("VERSION", "1.0.1"))
    repo.notes("v9.12.41", base="v9.12.40", fixes=[{"id": "GHSA-aaaa-bbbb-cccc", "ecosystem": "composer", "package": "vendor/library", "from": "1.0.0", "to": "1.0.1"}])
    repo.commit("security patch")
    repo.tag("v9.12.41", key=repo.project)
    git(repo.path, "checkout", "-q", "v9.12.40")
    repo.github = FakeGitHub()
    for tag in ("v9.12.40", "v9.12.41"):
        repo.github.publish(tag, ci_manifest(tag, git(repo.path, "rev-parse", f"{tag}^{{commit}}")))
    return repo


def verifier(repo):
    return lambda root, tag, signers, **kw: trust.verify_published(root, tag, signers, get=repo.github, run=FakeCosign(), **kw)


def find(repo, status=None) -> patches.PatchCheck:
    return patches.check(repo.path, "v9.12.40", verify=verifier(repo), signers=repo.path / "security/allowed_signers",
                         status=STATUS if status is None else status, now=NOW, fetch=False)


def test_a_verified_patch_of_the_running_release_is_installable(repo) -> None:
    found = find(repo)
    assert found.installable and found.patch == "v9.12.41" and found.chain == ["v9.12.41"]
    assert [f["id"] for f in found.fixes] == ["GHSA-aaaa-bbbb-cccc"]
    assert {k: ok for k, (ok, _d) in found.checks.items()} == {"signed": True, "built": True, "content": True, "database": True, "config": True}
    assert not found.stale and not found.superseded


def test_no_patch_is_reported_plainly(repo) -> None:
    found = patches.check(repo.path, "v9.12.41", verify=verifier(repo), signers=repo.path / "security/allowed_signers", status=STATUS, now=NOW, fetch=False)
    assert found.patch is None and not found.installable


def test_a_patch_signed_by_a_key_that_is_not_allowed_is_refused(repo) -> None:
    git(repo.path, "tag", "-d", "v9.12.41")
    repo.tag("v9.12.41", key=repo.stranger, ref="security/9.12")
    found = find(repo)
    assert not found.installable and "not from an allowed release signer" in found.refused


def test_a_patch_that_changes_code_is_refused_by_fleets_own_checker(repo) -> None:
    git(repo.path, "checkout", "-q", "security/9.12")
    repo.write("core/app/Backdoor.php", "<?php\n")
    repo.notes("v9.12.42", base="v9.12.41", fixes=[{"id": "GHSA-x", "ecosystem": "composer", "package": "vendor/library", "from": "1.0.1", "to": "1.0.1"}])
    commit = repo.commit("not a patch")
    repo.tag("v9.12.42", key=repo.project)
    repo.github.publish("v9.12.42", ci_manifest("v9.12.42", commit))
    found = find(repo)
    assert found.patch == "v9.12.42" and found.chain == ["v9.12.41", "v9.12.42"]
    assert not found.installable and "core/app/Backdoor.php may not change" in found.refused


def test_a_newer_normal_release_is_reported_and_never_treated_as_a_patch(repo) -> None:
    git(repo.path, "checkout", "-q", "-b", "main-later", "v9.12.40")
    repo.notes("v9.13.0")
    repo.commit("normal release")
    repo.tag("v9.13.0", key=repo.owner)
    status = {**STATUS, "latest_release": {"tag": "v9.13.0"}}
    found = find(repo, status)
    assert found.newer_release == "v9.13.0" and found.superseded and found.patch == "v9.12.41"


def test_an_old_or_unreadable_status_feed_is_flagged_stale(repo) -> None:
    assert find(repo, {**STATUS, "run_at": "2026-12-10T00:00:00Z"}).stale
    assert find(repo, {"unavailable": "The status feed cannot be read"}).stale
    blocked = find(repo, {**STATUS, "result": "blocked", "blocked": [{"reason": "v9.12.42 lacks fixes released from security/9.12"}]})
    assert blocked.blocked.startswith("v9.12.42 lacks")


def test_the_status_feed_is_read_from_the_api_and_checked() -> None:
    assert patches.read_status(lambda url, accept: json.dumps(STATUS).encode())["result"] == "published"
    assert "malformed" in patches.read_status(lambda url, accept: json.dumps({**STATUS, "result": "great"}).encode())["unavailable"]

    def missing(url: str, accept: str) -> bytes:
        raise FileNotFoundError(url)

    assert "does not exist yet" in patches.read_status(missing)["unavailable"]
    assert patches.STATUS_URL.startswith("https://api.github.com/") and "ref=autopatch/status" in patches.STATUS_URL


class FakeEngine:
    def __init__(self, repo, work: Path, *, healthy: bool = True, outcome: Outcome | None = None) -> None:
        self.repo_root, self.work, self.events = repo.path, work, []
        self._healthy, self.outcome, self.upgraded = healthy, outcome or Outcome(True, ["control-1:gate"]), []

    def probe_nodes(self):
        return {"control-1": {"ok": True, "inventory": {"containers": []}}, "edge-1": {"ok": True, "inventory": {"containers": []}} if self._healthy else {"ok": False, "error": "timed out"}}

    def automatic_release(self, tag):
        head = git(self.repo_root, "describe", "--tags", "--exact-match")
        assert head == tag, "Fleet signs the release only after checking out its tag"
        return {"manifest": {"release": tag}}

    def upgrade(self, document, log):
        self.upgraded.append(document["manifest"]["release"])
        return self.outcome


def test_install_checks_out_the_patch_and_upgrades(repo, tmp_path: Path) -> None:
    engine = FakeEngine(repo, tmp_path)
    outcome = patches.install(engine, find(repo), log=lambda _m: None)
    assert outcome["result"] == "installed" and engine.upgraded == ["v9.12.41"]
    assert git(repo.path, "describe", "--tags", "--exact-match") == "v9.12.41"


def test_install_refuses_an_unhealthy_fleet_or_a_dirty_checkout(repo, tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="Not every host is healthy: edge-1 offline"):
        patches.install(FakeEngine(repo, tmp_path, healthy=False), find(repo), log=lambda _m: None)
    (repo.path / "VERSION").write_text("changed\n")
    with pytest.raises(ValidationError, match="local changes"):
        patches.install(FakeEngine(repo, tmp_path), find(repo), log=lambda _m: None)


def test_a_failed_canary_rolls_back_and_returns_to_the_previous_tag(repo, tmp_path: Path) -> None:
    engine = FakeEngine(repo, tmp_path, outcome=Outcome(False, [], failed="edge-1:gate", detail="health gate failed", rolled_back=["edge-1"]))
    outcome = patches.install(engine, find(repo), log=lambda _m: None)
    assert outcome["result"] == "rolled-back" and outcome["rolled_back"] == ["edge-1"]
    assert git(repo.path, "describe", "--tags", "--exact-match") == "v9.12.40"
    assert engine.events[-1]["result"] == "rolled-back"


def auto(repo, work: Path, *, now=None, engine=None, found=None):
    engine = engine or FakeEngine(repo, work)
    return patches.auto_run(engine, now=now or dt.datetime(2026, 12, 14, 2, 30), find=lambda: found or find(repo), log=lambda _m: None), engine


def turn_on(work: Path, window: str = "02:00-04:00") -> None:
    secret = work / "passphrase"
    secret.write_text("correct horse battery staple\n")
    secret.chmod(0o600)
    schedule = patches.Schedule(work / "units", run=lambda *a, **k: SimpleNamespace(returncode=0, stdout="active\n", stderr=""))
    patches.turn_on(work, window, secret, schedule, lambda w: {"x.timer": "t"}, lambda w: "cron")


def test_unattended_mode_is_off_by_default(repo, tmp_path: Path) -> None:
    outcome, engine = auto(repo, tmp_path)
    assert outcome["result"] == "skipped" and not engine.upgraded


def test_unattended_mode_installs_inside_the_window_only(repo, tmp_path: Path) -> None:
    turn_on(tmp_path)
    closed, engine = auto(repo, tmp_path, now=dt.datetime(2026, 12, 14, 12, 0))
    assert closed["result"] == "window-closed" and not engine.upgraded
    done, engine = auto(repo, tmp_path)
    assert done["result"] == "installed" and engine.upgraded == ["v9.12.41"]
    assert [run["result"] for run in patches.load_config(tmp_path)["runs"]] == ["window-closed", "installed"]


def test_a_window_across_midnight(repo) -> None:
    assert patches.in_window("23:00-01:00", dt.datetime(2026, 12, 14, 0, 30))
    assert not patches.in_window("23:00-01:00", dt.datetime(2026, 12, 14, 1, 30))
    with pytest.raises(ValidationError, match="HH:MM-HH:MM"):
        patches.parse_window("2am")


def test_a_failed_unattended_install_pauses_until_resumed(repo, tmp_path: Path) -> None:
    turn_on(tmp_path)
    failing = FakeEngine(repo, tmp_path, outcome=Outcome(False, [], failed="edge-1:gate", detail="health gate failed", rolled_back=["edge-1"]))
    outcome, _ = auto(repo, tmp_path, engine=failing)
    assert outcome["result"] == "rolled-back" and patches.load_config(tmp_path)["paused"]
    git(repo.path, "checkout", "-q", "v9.12.40")
    again, engine = auto(repo, tmp_path)
    assert again["result"] == "paused" and not engine.upgraded
    patches.resume(tmp_path)
    assert auto(repo, tmp_path)[0]["result"] == "installed"


def test_unattended_mode_never_installs_a_refused_patch_or_a_normal_release(repo, tmp_path: Path) -> None:
    turn_on(tmp_path)
    refused = patches.PatchCheck("v9.12.40", patch="v9.12.41", refused="v9.12.41 changes more than a security patch may")
    outcome, engine = auto(repo, tmp_path, found=refused)
    assert outcome["result"] == "refused" and not engine.upgraded
    normal_only = patches.PatchCheck("v9.12.40", newer_release="v9.13.0")
    outcome, engine = auto(repo, tmp_path, found=normal_only)
    assert outcome["result"] == "no-patch" and "v9.13.0 needs a normal upgrade" in outcome["detail"] and not engine.upgraded


def test_unattended_mode_is_unavailable_when_the_operator_pinned_their_own_key(repo, tmp_path: Path) -> None:
    (tmp_path / "releases").mkdir()
    (tmp_path / "releases" / "trusted.pub").write_text("key")
    with pytest.raises(ValidationError, match="pinned your own release key"):
        turn_on(tmp_path)
    patches.save_config(tmp_path, {"auto": True, "window": "02:00-04:00"})
    assert auto(repo, tmp_path)[0]["result"] == "unavailable"


def test_turning_on_needs_a_private_passphrase_file_and_writes_the_timer(tmp_path: Path) -> None:
    secret = tmp_path / "passphrase"
    secret.write_text("x")
    secret.chmod(0o644)
    schedule = patches.Schedule(tmp_path / "units", run=lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    with pytest.raises(ValidationError, match="chmod 600"):
        patches.turn_on(tmp_path, "02:00-04:00", secret, schedule, lambda w: {}, lambda w: "")
    secret.chmod(0o600)
    units = patches.unit_files(["/opt/repo/scripts/cdnfoundry-fleet"], Path("/home/op/fleet.db"), Path("/opt/repo"), secret, "02:15-04:00")
    assert "OnCalendar=*-*-* 02:15:00" in units[f"{patches.UNIT}.timer"]
    assert "patches auto run --vault /home/op/fleet.db --repo-root /opt/repo --yes" in units[f"{patches.UNIT}.service"]
    assert f"CDNF_FLEET_PASSPHRASE_FILE={secret}" in units[f"{patches.UNIT}.service"]
    assert patches.cron_line(["fleet"], Path("/v"), Path("/r"), secret, "02:15-04:00").startswith("15 2 * * * ")
    message = patches.turn_on(tmp_path, "02:15-04:00", secret, schedule, lambda w: units, lambda w: "")
    assert "on" in message and (tmp_path / "units" / f"{patches.UNIT}.timer").exists()
    assert "off" in patches.turn_off(tmp_path, schedule) and not (tmp_path / "units" / f"{patches.UNIT}.timer").exists()
    assert patches.load_config(tmp_path)["auto"] is False


def test_the_fleet_lock_keeps_a_second_action_out(tmp_path: Path) -> None:
    vault = tmp_path / "fleet.db"
    with patches.fleet_lock(vault):
        with pytest.raises(patches.LockHeld, match="Another Fleet action is running"):
            with patches.fleet_lock(vault):
                pass
    with patches.fleet_lock(vault):
        pass


def test_the_ci_status_check_and_fleet_agree() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ci"))
    import security_patches

    assert security_patches.validate_status(STATUS) == patches.status_problems(STATUS) == []
