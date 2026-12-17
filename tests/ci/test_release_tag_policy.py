from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
sys.path.insert(0, str(ROOT / "tests" / "fleet"))

import release_tag_policy as policy  # noqa: E402
from release_fixtures import git, signed_repo  # noqa: E402


@pytest.fixture()
def repo(tmp_path: Path):
    repo = signed_repo(tmp_path)
    repo.notes("v1.12.40")
    repo.commit("release v1.12.40")
    repo.tag("v1.12.40", key=repo.owner)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(repo.path, "remote", "add", "origin", str(origin))
    git(repo.path, "push", "-q", "origin", "main", "--tags")
    git(repo.path, "push", "-q", "origin", "v1.12.40^{commit}:refs/heads/autopatch/1.12")
    git(repo.path, "fetch", "-q", "origin")
    return repo


def security_patch(repo, tag: str, base: str, key) -> None:
    git(repo.path, "checkout", "-q", "-B", "patching", "origin/autopatch/1.12")
    repo.notes(tag, base=base)
    repo.commit(f"security patch {tag}")
    git(repo.path, "push", "-q", "origin", "HEAD:refs/heads/autopatch/1.12")
    git(repo.path, "fetch", "-q", "origin")
    repo.tag(tag, key=key)


def test_a_normal_release_from_main_signed_by_the_owner_is_accepted(repo) -> None:
    assert policy.check(repo.path, "v1.12.40") == "release"
    git(repo.path, "checkout", "-q", "main")
    repo.notes("v10.0.0")
    repo.commit("first release of a new major")
    git(repo.path, "push", "-q", "origin", "main")
    git(repo.path, "fetch", "-q", "origin")
    repo.tag("v10.0.0", key=repo.owner)
    assert policy.check(repo.path, "v10.0.0") == "release"


def test_from_2_9_a_normal_release_takes_a_new_minor_because_patch_numbers_belong_to_security_patches(repo) -> None:
    git(repo.path, "checkout", "-q", "main")
    for tag in ("v2.8.5", "v2.9.0", "v2.9.3"):
        repo.notes(tag)
        repo.commit(f"release {tag}")
        git(repo.path, "push", "-q", "origin", "main")
        git(repo.path, "fetch", "-q", "origin")
        repo.tag(tag, key=repo.owner)
        if tag == "v2.9.3":
            with pytest.raises(policy.PolicyError, match="the next one is v2.10.0"):
                policy.check(repo.path, tag)
        else:
            assert policy.check(repo.path, tag) == "release"


def test_a_security_patch_on_its_branch_signed_by_the_project_signer_is_accepted(repo) -> None:
    security_patch(repo, "v1.12.41", "v1.12.40", repo.project)
    assert policy.check(repo.path, "v1.12.41") == "security-patch"


def test_a_security_patch_released_from_the_old_security_branch_name_stays_valid(repo) -> None:
    git(repo.path, "push", "-q", "origin", "v1.12.40^{commit}:refs/heads/security/1.12")
    git(repo.path, "checkout", "-q", "-B", "patching", "v1.12.40")
    repo.notes("v1.12.41", base="v1.12.40")
    repo.commit("security patch v1.12.41 before the rename")
    git(repo.path, "push", "-q", "origin", "HEAD:refs/heads/security/1.12")
    git(repo.path, "fetch", "-q", "origin")
    repo.tag("v1.12.41", key=repo.project)
    assert policy.check(repo.path, "v1.12.41") == "security-patch"
    with pytest.raises(policy.PolicyError, match="on neither main nor origin/autopatch/1.12"):
        policy.check(repo.path, "v1.12.41", legacy_prefix=None)


def test_a_main_tag_that_collides_with_a_security_release_is_refused_with_the_next_free_version(repo) -> None:
    security_patch(repo, "v1.12.41", "v1.12.40", repo.project)
    git(repo.path, "checkout", "-q", "main")
    repo.notes("v1.12.41")
    repo.commit("owner release that reuses the number")
    git(repo.path, "push", "-q", "origin", "main")
    git(repo.path, "fetch", "-q", "origin")
    git(repo.path, "tag", "-d", "v1.12.41")
    git(repo.path, "tag", "v1.12.43")  # a later patch already exists in the series
    repo.tag("v1.12.41", key=repo.owner)
    with pytest.raises(policy.PolicyError, match=r"not greater than v1\.12\.43.*next free version is v1\.12\.44"):
        policy.check(repo.path, "v1.12.41")


def test_a_lower_tag_in_another_series_does_not_matter(repo) -> None:
    git(repo.path, "tag", "v9.11.99")
    git(repo.path, "tag", "v8.99.99")
    assert policy.check(repo.path, "v1.12.40") == "release"


def test_the_project_signer_cannot_release_from_main(repo) -> None:
    git(repo.path, "checkout", "-q", "main")
    repo.notes("v9.13.0")
    repo.commit("release")
    git(repo.path, "push", "-q", "origin", "main")
    git(repo.path, "fetch", "-q", "origin")
    repo.tag("v9.13.0", key=repo.project)
    with pytest.raises(policy.PolicyError, match="security-patches may not sign"):
        policy.check(repo.path, "v9.13.0")


def test_a_tag_on_neither_main_nor_the_security_branch_is_refused(repo) -> None:
    git(repo.path, "checkout", "-q", "-b", "side")
    repo.notes("v1.12.41", base="v1.12.40")
    repo.commit("unreviewed")
    repo.tag("v1.12.41", key=repo.project)
    with pytest.raises(policy.PolicyError, match="on neither main nor origin/autopatch/1.12"):
        policy.check(repo.path, "v1.12.41")


def test_a_security_branch_tag_without_a_patch_record_or_signature_is_refused(repo) -> None:
    git(repo.path, "checkout", "-q", "-B", "patching", "origin/autopatch/1.12")
    repo.notes("v1.12.41")
    repo.commit("not a patch")
    git(repo.path, "push", "-q", "origin", "HEAD:refs/heads/autopatch/1.12")
    git(repo.path, "fetch", "-q", "origin")
    repo.tag("v1.12.41", key=repo.project)
    with pytest.raises(policy.PolicyError, match="record no security patch"):
        policy.check(repo.path, "v1.12.41")
    security_patch(repo, "v1.12.42", "v1.12.40", None)
    with pytest.raises(policy.PolicyError, match="not a signed annotated tag"):
        policy.check(repo.path, "v1.12.42")


def test_signers_come_from_the_default_branch_not_the_tag(repo) -> None:
    git(repo.path, "checkout", "-q", "-B", "patching", "origin/autopatch/1.12")
    repo.write("security/allowed_signers", f'security-patches namespaces="git" {" ".join(repo.stranger.with_suffix(".pub").read_text().split()[:2])}\n')
    repo.notes("v1.12.41", base="v1.12.40")
    repo.commit("hostile signers")
    git(repo.path, "push", "-q", "origin", "HEAD:refs/heads/autopatch/1.12")
    git(repo.path, "fetch", "-q", "origin")
    repo.tag("v1.12.41", key=repo.stranger)
    with pytest.raises(policy.PolicyError, match="not from an allowed release signer"):
        policy.check(repo.path, "v1.12.41")


def test_prerelease_tags_are_left_to_the_existing_rules(repo) -> None:
    assert policy.check(repo.path, "v1.12.41-rc.1") == "prerelease"
    assert policy.main(["v1.12.40", "--repo", str(repo.path)]) == 0
