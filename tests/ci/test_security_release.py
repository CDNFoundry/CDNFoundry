from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_security_patches import TODAY, World, git, release, repo, run_plan, sp, world  # noqa: E402,F401


def candidate_on_branch(repo, world, tmp_path: Path) -> str:
    """Plan, prepare, and push a candidate to autopatch/9.12 as the publishing job does. Returns the branch head."""
    world.advisory("OSV", "npm", "axios", "GHSA-dddd-eeee-ffff", "CRITICAL", ["1.7.4"])
    document = run_plan(repo, world, tmp_path)
    detection = sp.Detection(document["fixes"], [], [], document["sources"])
    built = sp.prepare(repo.path, "v9.12.40", "v9.12.41", detection, sp.LockfileOnly(), TODAY)
    commit = sp.branch_commit(repo.path, document, built.commit)
    git(repo.path, "push", "-q", "origin", f"{commit}:refs/heads/autopatch/9.12")
    git(repo.path, "fetch", "-q", "origin")
    return commit


def decide(repo, world, tmp_path: Path, sha: str, scans: Path | None = None) -> dict:
    return sp.publish_decision(repo.path, world.world(tmp_path), sha=sha, branch="autopatch/9.12", signers_file=repo.path / "security/allowed_signers", scans=scans)


def test_a_qualified_branch_head_is_tagged_with_the_next_free_version(repo, world, tmp_path: Path) -> None:
    sha = candidate_on_branch(repo, world, tmp_path)
    decision = decide(repo, world, tmp_path, sha)
    assert decision["action"] == "tag" and decision["tag"] == "v9.12.41" and decision["base"] == "v9.12.40"
    # The branch starts at the release tag: the candidate is its only change.
    assert git(repo.path, "rev-parse", f"{sha}^") == git(repo.path, "rev-parse", "v9.12.40^{commit}")


def test_an_unqualified_commit_is_not_tagged(repo, world, tmp_path: Path) -> None:
    sha = candidate_on_branch(repo, world, tmp_path)
    world.data["ci_failed"] = [sha]
    assert decide(repo, world, tmp_path, sha)["action"] == "stop"


def test_a_commit_that_is_not_the_branch_head_is_not_tagged(repo, world, tmp_path: Path) -> None:
    sha = candidate_on_branch(repo, world, tmp_path)
    git(repo.path, "checkout", "-q", "-B", "later", sha)
    repo.commit("a later empty commit")
    git(repo.path, "push", "-q", "origin", "HEAD:refs/heads/autopatch/9.12")
    git(repo.path, "fetch", "-q", "origin")
    decision = decide(repo, world, tmp_path, sha)
    assert decision["action"] == "stop" and "not the head" in decision["reason"]


def test_a_forbidden_change_after_qualification_is_refused(repo, world, tmp_path: Path) -> None:
    sha = candidate_on_branch(repo, world, tmp_path)
    git(repo.path, "checkout", "-q", "-B", "later", sha)
    repo.write("core/app/Backdoor.php", "<?php\n")
    head = repo.commit("sneak in code")
    git(repo.path, "push", "-q", "origin", "HEAD:refs/heads/autopatch/9.12")
    git(repo.path, "fetch", "-q", "origin")
    decision = decide(repo, world, tmp_path, head)
    assert decision["action"] == "blocked" and "core/app/Backdoor.php may not change" in decision["reason"]


def test_a_moved_base_stops_and_leaves_it_to_the_next_daily_run(repo, world, tmp_path: Path) -> None:
    sha = candidate_on_branch(repo, world, tmp_path)
    git(repo.path, "checkout", "-q", "main")
    release(repo, "v9.13.0")
    world.publish(repo, "v9.13.0")
    decision = decide(repo, world, tmp_path, sha)
    assert decision["action"] == "stop" and "now v9.13.0" in decision["reason"]


def test_an_existing_tag_at_another_commit_is_a_collision(repo, world, tmp_path: Path) -> None:
    sha = candidate_on_branch(repo, world, tmp_path)
    repo.tag("v9.12.41", key=repo.project, ref="v9.12.40")
    decision = decide(repo, world, tmp_path, sha)
    assert decision["action"] == "blocked" and "already exists at" in decision["reason"]


def test_an_existing_valid_tag_at_this_commit_resumes(repo, world, tmp_path: Path) -> None:
    sha = candidate_on_branch(repo, world, tmp_path)
    repo.tag("v9.12.41", key=repo.project, ref=sha)
    decision = decide(repo, world, tmp_path, sha)
    assert decision["action"] == "resume" and "security-patches" in decision["reason"]
    git(repo.path, "tag", "-d", "v9.12.41")
    repo.tag("v9.12.41", ref=sha)
    assert decide(repo, world, tmp_path, sha)["action"] == "blocked"


def test_image_fixes_must_be_gone_from_the_ci_image_scans(repo, world, tmp_path: Path) -> None:
    A, B = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    old = f"postgres:18.6-alpine3.24@{A}"
    world.data["scans"][old] = [{"id": "CVE-2026-9", "package": "libpq", "fixed": "18.7", "severity": "HIGH", "url": "u", "class": "os-pkgs"}]
    world.data["registry_tags"]["library/postgres"] = ["18.7-alpine3.24"]
    world.data["registry_digests"]["library/postgres:18.7-alpine3.24"] = B
    document = run_plan(repo, world, tmp_path)
    built = sp.prepare(repo.path, "v9.12.40", "v9.12.41", sp.Detection(document["fixes"], [], [], {}), sp.LockfileOnly(), TODAY)
    sha = sp.branch_commit(repo.path, document, built.commit)
    git(repo.path, "push", "-q", "origin", f"{sha}:refs/heads/autopatch/9.12")
    git(repo.path, "fetch", "-q", "origin")
    assert decide(repo, world, tmp_path, sha)["action"] == "stop"  # no scans to prove it
    scans = tmp_path / "scans"
    scans.mkdir()
    (scans / "core.json").write_text(json.dumps({"Results": [{"Vulnerabilities": [{"VulnerabilityID": "CVE-2026-9"}]}]}))
    assert "still in the image scan" in decide(repo, world, tmp_path, sha, scans)["reason"]
    (scans / "core.json").write_text(json.dumps({"Results": []}))
    assert decide(repo, world, tmp_path, sha, scans)["action"] == "tag"


def test_advancing_keeps_the_branch_history_and_takes_the_new_release_tree(repo, world, tmp_path: Path) -> None:
    git(repo.path, "push", "-q", "origin", "v9.12.40^{commit}:refs/heads/autopatch/9.12")
    git(repo.path, "fetch", "-q", "origin")
    old_head = git(repo.path, "rev-parse", "origin/autopatch/9.12")
    git(repo.path, "checkout", "-q", "main")
    release(repo, "v9.12.42")
    world.publish(repo, "v9.12.42")
    git(repo.path, "push", "-q", "origin", "main", "--tags")
    document = run_plan(repo, world, tmp_path)
    assert document["enrollment"]["action"] == "advance"
    commit = sp.branch_commit(repo.path, document, None)
    assert sp.ancestor(repo.path, old_head, commit)
    assert git(repo.path, "rev-parse", f"{commit}^{{tree}}") == git(repo.path, "rev-parse", "v9.12.42^{tree}")


def test_a_blocked_series_is_never_pushed(repo, world, tmp_path: Path) -> None:
    document = run_plan(repo, world, tmp_path)
    document["enrollment"] = {**document["enrollment"], "action": "blocked", "detail": "conflict"}
    with pytest.raises(sp.Blocked, match="conflict"):
        sp.branch_commit(repo.path, document, None)


def test_confirmation_requires_verified_tag_release_assets_and_images(repo, world, tmp_path: Path) -> None:
    sha = candidate_on_branch(repo, world, tmp_path)
    repo.tag("v9.12.41", key=repo.project, ref=sha)
    world.publish(repo, "v9.12.41")
    confirmed = sp.confirm_published(repo.path, world.world(tmp_path), "v9.12.41")
    assert confirmed["published"] and confirmed["fixes"] == ["GHSA-dddd-eeee-ffff"]
    world.data["tags"]["v9.12.41"] = ["tag", False, "unsigned"]
    world.publish(repo, "v9.12.41", bundle=False)
    problems = sp.confirm_published(repo.path, world.world(tmp_path), "v9.12.41")["problems"]
    assert problems == ["GitHub does not show v9.12.41 as Verified (unsigned)", "the release lacks release-manifest.sigstore.json"]
    assert sp.confirm_published(repo.path, world.world(tmp_path), "v9.12.40") == {"tag": "v9.12.40", "security_patch": False}


def test_an_enrollment_only_push_has_nothing_to_tag(repo, world, tmp_path: Path) -> None:
    git(repo.path, "push", "-q", "origin", "v9.12.40^{commit}:refs/heads/autopatch/9.12")
    git(repo.path, "checkout", "-q", "main")
    release(repo, "v9.12.42")
    world.publish(repo, "v9.12.42")
    commit = sp.branch_commit(repo.path, run_plan(repo, world, tmp_path), None)
    git(repo.path, "push", "-q", "origin", f"{commit}:refs/heads/autopatch/9.12")
    git(repo.path, "fetch", "-q", "origin")
    decision = decide(repo, world, tmp_path, commit)
    assert decision["action"] == "stop" and "nothing new to tag" in decision["reason"]


def test_a_new_series_branch_at_its_release_has_nothing_to_tag(repo, world, tmp_path: Path) -> None:
    # The release tree carries an earlier series' patch notes; they are history, not a candidate for this branch.
    git(repo.path, "checkout", "-q", "main")
    repo.notes("v9.11.6", base="v9.11.5")
    release(repo, "v9.13.0")
    world.publish(repo, "v9.13.0")
    git(repo.path, "push", "-q", "origin", "main", "--tags")
    git(repo.path, "push", "-q", "origin", "v9.13.0^{commit}:refs/heads/autopatch/9.13")
    git(repo.path, "fetch", "-q", "origin")
    sha = git(repo.path, "rev-parse", "v9.13.0^{commit}")
    decision = sp.publish_decision(repo.path, world.world(tmp_path), sha=sha, branch="autopatch/9.13", signers_file=repo.path / "security/allowed_signers", scans=None)
    assert decision["action"] == "stop" and "nothing new to tag" in decision["reason"]
