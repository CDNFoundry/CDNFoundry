from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_security_patches import COMPOSER, TODAY, World, git, release, repo, run_plan, sp, world  # noqa: E402,F401

A, B, C = "sha256:" + "a" * 64, "sha256:" + "b" * 64, "sha256:" + "c" * 64


def publish_patch(repo, world, tmp_path: Path, *, image: bool = False) -> None:
    """Publish v9.12.41 from autopatch/9.12 as the workflows would, then return to a dev branch cut from main."""
    if image:
        world.data["scans"][f"postgres:18.6-alpine3.24@{A}"] = [{"id": "CVE-2026-9", "package": "libpq", "fixed": "18.7", "severity": "HIGH", "url": "u", "class": "os-pkgs"}]
        world.data["registry_tags"]["library/postgres"] = ["18.7-alpine3.24"]
        world.data["registry_digests"]["library/postgres:18.7-alpine3.24"] = B
    else:
        world.advisory("OSV", "composer", "vendor/library", "GHSA-aaaa-bbbb-cccc", "HIGH", ["1.4.2"])
    document = run_plan(repo, world, tmp_path)
    built = sp.prepare(repo.path, "v9.12.40", "v9.12.41", sp.Detection(document["fixes"], [], [], {}), sp.LockfileOnly(), TODAY)
    sha = sp.branch_commit(repo.path, document, built.commit)
    repo.tag("v9.12.41", key=repo.project, ref=sha)
    git(repo.path, "checkout", "-q", "-B", "dev", "main")
    repo.write("core/app/Feature.php", "<?php // dev moved on\n")
    repo.commit("dev work")


def lock_with(version: str) -> str:
    data = json.loads(json.dumps(COMPOSER))
    data["packages"][0]["version"] = version
    return json.dumps(data, indent=4)


def test_dev_on_an_older_version_gets_the_update_regenerated_with_the_release_notes(repo, world, tmp_path: Path) -> None:
    publish_patch(repo, world, tmp_path)
    result = sp.forward(repo.path, "v9.12.41", "dev", sp.LockfileOnly())
    assert result.needed and not result.draft
    assert result.items == [{"id": "GHSA-aaaa-bbbb-cccc", "package": "vendor/library", "state": "applied", "evidence": "vendor/library 1.4.0 -> 1.4.2"}]
    assert sp.forward_paths_ok(repo.path, "dev", result.commit) == []
    assert sp.show(repo.path, result.commit, "docs/operations/releases/v9.12.41.md") == sp.show(repo.path, "v9.12.41", "docs/operations/releases/v9.12.41.md")
    assert json.loads(sp.show(repo.path, result.commit, "core/composer.lock"))["packages"][0]["version"] == "1.4.2"
    assert sp.show(repo.path, result.commit, "core/app/Feature.php")  # built on dev, not on the security branch
    assert "applied" in result.description() and "/releases/tag/v9.12.41" in result.description()


def test_dev_that_already_has_the_fix_or_a_newer_one_needs_only_the_release_notes(repo, world, tmp_path: Path) -> None:
    publish_patch(repo, world, tmp_path)
    for version in ("1.4.2", "1.5.0"):
        repo.write("core/composer.lock", lock_with(version))
        repo.commit(f"dev on {version}")
        result = sp.forward(repo.path, "v9.12.41", "dev", sp.LockfileOnly())
        assert result.items[0]["state"] == "already present on dev" and result.items[0]["evidence"] == f"vendor/library {version}"
        assert result.needed and git(repo.path, "diff", "--name-only", "dev", result.commit).split() == ["docs/operations/releases/v9.12.41.md"]


def test_dev_with_every_fix_and_the_notes_needs_no_pull_request(repo, world, tmp_path: Path) -> None:
    publish_patch(repo, world, tmp_path)
    repo.write("core/composer.lock", lock_with("1.4.2"))
    repo.write("docs/operations/releases/v9.12.41.md", sp.show(repo.path, "v9.12.41", "docs/operations/releases/v9.12.41.md"))
    repo.commit("dev already forwarded")
    result = sp.forward(repo.path, "v9.12.41", "dev", sp.LockfileOnly())
    assert not result.needed and result.items[0]["state"] == "already present on dev"


def test_a_conflicting_dev_produces_a_draft_that_names_the_conflict(repo, world, tmp_path: Path) -> None:
    publish_patch(repo, world, tmp_path, image=True)
    repo.write(sp.COMPOSE, f"services:\n  database:\n    image: postgres:19.0-alpine3.24@{C}\n")
    repo.commit("dev moved to postgres 19")
    result = sp.forward(repo.path, "v9.12.41", "dev", sp.LockfileOnly())
    assert result.draft and result.items[0]["state"] == "conflict" and "cannot move" in result.items[0]["evidence"]
    assert "This is a draft" in result.description()


def test_dev_on_the_old_image_moves_to_the_patched_one(repo, world, tmp_path: Path) -> None:
    publish_patch(repo, world, tmp_path, image=True)
    result = sp.forward(repo.path, "v9.12.41", "dev", sp.LockfileOnly())
    assert not result.draft and f"postgres:18.7-alpine3.24@{B}" in sp.show(repo.path, result.commit, sp.COMPOSE)
    assert f"postgres:18.7-alpine3.24@{B}" in sp.show(repo.path, result.commit, "compose.dev.yml")
    assert sp.forward_paths_ok(repo.path, "dev", result.commit) == []


def test_dev_on_the_old_digest_of_the_same_tag_moves_to_the_patched_digest(repo, world, tmp_path: Path) -> None:
    fix = {"id": "CVE-2026-9", "ecosystem": "image", "package": "postgres", "from": f"postgres:18.6-alpine3.24@{A}", "to": f"postgres:18.6-alpine3.24@{B}"}
    present, evidence = sp.fix_present(repo.path, "HEAD", fix)
    assert not present and evidence == f"postgres:18.6-alpine3.24@{A}"
    repo.write(sp.COMPOSE, f"services:\n  database:\n    image: postgres:18.6-alpine3.24@{C}\n")
    repo.commit("dev on a later digest")
    assert sp.fix_present(repo.path, "HEAD", fix)[0]


def test_a_retry_builds_the_same_change_for_the_same_pull_request_branch(repo, world, tmp_path: Path) -> None:
    publish_patch(repo, world, tmp_path)
    first = sp.forward(repo.path, "v9.12.41", "dev", sp.LockfileOnly())
    second = sp.forward(repo.path, "v9.12.41", "dev", sp.LockfileOnly())
    assert git(repo.path, "rev-parse", f"{first.commit}^{{tree}}") == git(repo.path, "rev-parse", f"{second.commit}^{{tree}}")
    assert first.description() == second.description()
    tagged = git(repo.path, "for-each-ref", "refs/tags/v9.12.41", "--format=%(taggerdate:unix)")
    day = sp.dt.datetime.fromtimestamp(int(tagged), tz=sp.dt.timezone.utc).strftime("%Y%m%d")
    assert sp.forward_branch(repo.path, "v9.12.41") == f"autopatch/forward/v9.12.41-{day}"


def test_the_merge_check_refuses_anything_beyond_lockfiles_images_and_notes(repo, world, tmp_path: Path) -> None:
    publish_patch(repo, world, tmp_path)
    result = sp.forward(repo.path, "v9.12.41", "dev", sp.LockfileOnly())
    git(repo.path, "checkout", "-q", "-B", "tampered", result.commit)
    repo.write(".github/workflows/x.yml", "on: push\n")
    head = repo.commit("tamper")
    assert sp.forward_paths_ok(repo.path, "dev", head) == [".github/workflows/x.yml may not change in a forward"]
    assert sp.main(["forward-check", "--repo", str(repo.path), "--base", "dev", "--head", head, "--out", str(tmp_path / "o")]) == 1
