from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdnfoundry_fleet import release_trust as trust  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402
from release_fixtures import FakeCosign, FakeGitHub, ci_manifest, git, signed_repo  # noqa: E402


@pytest.fixture()
def repo(tmp_path: Path):
    repo = signed_repo(tmp_path)
    repo.notes("v9.12.40")
    repo.commit("release v9.12.40")
    return repo


def verify(repo, tag: str, github: FakeGitHub, cosign: FakeCosign | None = None, **options):
    git(repo.path, "checkout", "-q", tag)
    return trust.verify_published(repo.path, tag, repo.path / "security/allowed_signers", get=github, run=cosign or FakeCosign(), **options)


def test_stable_versions_are_numeric_and_strict() -> None:
    assert trust.stable_version("v10.0.3") > trust.stable_version("v9.12.40")
    assert trust.stable_version("v2.7.0") == (2, 7, 0)
    for tag in ("v2.7.0-rc.1", "2.7.0", "v1.02.3", "v2.7", "vX.Y.Z", "v2.7.0.1"):
        assert trust.stable_version(tag) is None


def test_an_owner_signed_release_with_ci_evidence_verifies(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    commit = git(repo.path, "rev-parse", "HEAD")
    github, cosign = FakeGitHub(), FakeCosign("refs/tags/v9.12.40")
    github.publish("v9.12.40", ci_manifest("v9.12.40", commit))
    published = verify(repo, "v9.12.40", github, cosign)
    assert published.verified and published.signer == "release-owner" and published.kind == "release"
    assert published.env_images["CDNF_CORE_IMAGE"] == "ghcr.io/cdnfoundry/cdnfoundry-core@sha256:" + "a" * 64
    assert len(published.env_images) == 7
    command = cosign.calls[0]
    assert command[command.index("--certificate-identity") + 1] == f"https://github.com/{trust.REPOSITORY}/.github/workflows/ci.yml@refs/tags/v9.12.40"
    assert command[command.index("--certificate-oidc-issuer") + 1] == trust.OIDC_ISSUER
    assert command[0] == "cosign" and command[1] == "verify-blob"


def test_a_first_release_with_a_nonzero_patch_and_large_numbers_verifies(tmp_path: Path) -> None:
    repo = signed_repo(tmp_path)
    repo.notes("v10.0.3")
    commit = repo.commit("first release")
    repo.tag("v10.0.3", key=repo.owner)
    github = FakeGitHub()
    github.publish("v10.0.3", ci_manifest("v10.0.3", commit))
    assert verify(repo, "v10.0.3", github).verified


def test_the_ci_identity_must_be_the_tag_being_verified(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    with pytest.raises(ValidationError, match="CI signature .* does not verify"):
        verify(repo, "v9.12.40", github, FakeCosign("refs/heads/main"))


def test_a_manifest_from_another_commit_is_refused_and_never_overridable(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", "b" * 40))
    with pytest.raises(ValidationError, match="not from the tagged commit"):
        verify(repo, "v9.12.40", github, accept_unverified="testing")


def test_a_manifest_for_another_release_or_with_foreign_images_is_refused(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    commit = git(repo.path, "rev-parse", "HEAD")
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.39", commit))
    with pytest.raises(ValidationError, match="describes v9.12.39"):
        verify(repo, "v9.12.40", github)
    foreign = ci_manifest("v9.12.40", commit)
    foreign["images"][0]["image"] = "ghcr.io/attacker/cdnfoundry-core@sha256:" + "a" * 64
    github.publish("v9.12.40", foreign)
    with pytest.raises(ValidationError, match="not a pinned project image"):
        verify(repo, "v9.12.40", github)
    short = ci_manifest("v9.12.40", commit)
    short["images"] = short["images"][:-1]
    github.publish("v9.12.40", short)
    with pytest.raises(ValidationError, match="lacks the images of mmdb-updater"):
        verify(repo, "v9.12.40", github)
    tagged = ci_manifest("v9.12.40", commit)
    tagged["images"][0]["image"] = "ghcr.io/cdnfoundry/cdnfoundry-core:latest"
    github.publish("v9.12.40", tagged)
    with pytest.raises(ValidationError, match="not a pinned project image"):
        verify(repo, "v9.12.40", github)


def test_an_unpublished_image_digest_is_refused(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    with pytest.raises(ValidationError, match="is not published"):
        verify(repo, "v9.12.40", github, exists=lambda image: "edge-agent" not in image)


def test_a_missing_bundle_names_what_is_missing_and_the_override_is_explicit(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")), bundle=False)
    with pytest.raises(trust.MissingProof) as missing:
        verify(repo, "v9.12.40", github)
    assert missing.value.missing == ["the release-manifest.sigstore.json release asset"]
    assert "--accept-unverified-release" in str(missing.value)
    accepted = verify(repo, "v9.12.40", github, accept_unverified="old release, checked by hand")
    assert not accepted.verified and accepted.missing == missing.value.missing
    assert accepted.env_images["CDNF_WEB_IMAGE"].endswith("a" * 64)


def _pin(monkeypatch: pytest.MonkeyPatch, content: bytes) -> None:
    monkeypatch.setitem(trust.COSIGN_BUILDS, ("linux", "amd64"), ("cosign-linux-amd64", hashlib.sha256(content).hexdigest()))


def test_cosign_is_downloaded_once_checked_by_hash_and_needs_no_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pin(monkeypatch, b"pinned cosign")
    downloads: list[str] = []

    def download(url: str, target: Path) -> None:
        downloads.append(url)
        target.write_bytes(b"pinned cosign")

    first = trust.cosign_binary("v9.12.40", system="Linux", machine="x86_64", folder=tmp_path, download=download)
    assert downloads == [f"https://github.com/sigstore/cosign/releases/download/{trust.COSIGN_VERSION}/cosign-linux-amd64"]
    assert first.read_bytes() == b"pinned cosign" and first.stat().st_mode & 0o111
    assert trust.cosign_binary("v9.12.40", system="Linux", machine="x86_64", folder=tmp_path, download=download) == first
    assert len(downloads) == 1
    first.write_bytes(b"tampered")
    trust.cosign_binary("v9.12.40", system="Linux", machine="x86_64", folder=tmp_path, download=download)
    assert len(downloads) == 2 and first.read_bytes() == b"pinned cosign"


def test_a_cosign_download_that_does_not_match_its_hash_is_never_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pin(monkeypatch, b"pinned cosign")
    with pytest.raises(trust.VerifierUnavailable, match="does not match its pinned SHA-256"):
        trust.cosign_binary("v9.12.40", system="Linux", machine="x86_64", folder=tmp_path, download=lambda _url, target: target.write_bytes(b"other"))
    assert list(tmp_path.iterdir()) == []


def test_a_verifier_that_cannot_run_is_not_overridable_and_does_not_blame_the_release(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    git(repo.path, "checkout", "-q", "v9.12.40")

    def offline(_url: str, _target: Path) -> None:
        raise OSError("network is unreachable")

    monkeypatch.setattr(trust, "cosign_download", offline)
    monkeypatch.setattr(trust, "cache_dir", lambda: tmp_path)
    monkeypatch.setattr(trust.platform, "system", lambda: "Linux")
    monkeypatch.setattr(trust.platform, "machine", lambda: "x86_64")
    for override in (None, "offline"):
        with pytest.raises(trust.VerifierUnavailable) as unavailable:
            trust.verify_published(repo.path, "v9.12.40", repo.path / "security/allowed_signers", get=github, accept_unverified=override)
        assert not isinstance(unavailable.value, trust.MissingProof)
        assert "network is unreachable" in str(unavailable.value) and "published before verified releases" not in str(unavailable.value)


def test_an_unsupported_machine_is_named(tmp_path: Path) -> None:
    with pytest.raises(trust.VerifierUnavailable, match="no build for linux on s390x"):
        trust.cosign_binary("v9.12.40", system="Linux", machine="s390x", folder=tmp_path)


def test_cosign_that_cannot_start_is_not_reported_as_a_bad_signature(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))

    def broken(command: list[str], **_options) -> subprocess.CompletedProcess:
        raise PermissionError(13, "Permission denied", command[0])

    with pytest.raises(trust.VerifierUnavailable, match="cosign could not run"):
        verify(repo, "v9.12.40", github, cosign=broken)


def test_cosign_checks_against_the_shipped_trusted_root_and_never_fetches_it(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    cosign = FakeCosign()
    verify(repo, "v9.12.40", github, cosign=cosign)
    command = cosign.calls[0]
    assert command[command.index("--trusted-root") + 1] == str(trust.TRUSTED_ROOT)
    assert hashlib.sha256(trust.TRUSTED_ROOT.read_bytes()).hexdigest() == trust.TRUSTED_ROOT_SHA256
    root = json.loads(trust.TRUSTED_ROOT.read_text())
    assert root["mediaType"].startswith("application/vnd.dev.sigstore.trustedroot+json") and root["certificateAuthorities"] and root["tlogs"]


def test_an_altered_trusted_root_stops_the_check_without_blaming_the_release(repo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    altered = tmp_path / "sigstore_trusted_root.json"
    altered.write_text("{}")
    monkeypatch.setattr(trust, "TRUSTED_ROOT", altered)
    with pytest.raises(trust.VerifierUnavailable, match="missing or altered"):
        verify(repo, "v9.12.40", github)


def test_a_blocked_sigstore_download_is_not_reported_as_a_bad_signature(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))

    def blocked(command: list[str], **_options) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, 1, "", "create TUF client failed to load metadata: tuf refresh failed: "
                                           "failed to download https://example.test/13.root.json, http status code: 403")

    with pytest.raises(trust.VerifierUnavailable, match="could not load its trust material"):
        verify(repo, "v9.12.40", github, cosign=blocked)


def test_an_unsigned_or_lightweight_tag_is_reported_as_missing_a_signature(repo) -> None:
    repo.tag("v9.12.40")
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    with pytest.raises(trust.MissingProof, match="a signed annotated tag"):
        verify(repo, "v9.12.40", github)
    git(repo.path, "checkout", "-q", "main")
    git(repo.path, "tag", "-d", "v9.12.40")
    repo.tag("v9.12.40", annotated=False)
    with pytest.raises(trust.MissingProof, match="a signed annotated tag"):
        verify(repo, "v9.12.40", github)


def test_a_release_published_before_this_change_falls_back_only_with_the_override(repo) -> None:
    repo.tag("v9.12.40")
    github = FakeGitHub()
    looked_up: list[tuple[str, str]] = []

    def registry(name: str, tag: str) -> str:
        looked_up.append((name, tag))
        return "sha256:" + "c" * 64

    with pytest.raises(trust.MissingProof) as missing:
        verify(repo, "v9.12.40", github, registry=registry)
    assert missing.value.missing == ["a signed annotated tag", "a published GitHub release"]
    assert not looked_up
    accepted = verify(repo, "v9.12.40", github, accept_unverified="installed before verified releases", registry=registry)
    assert not accepted.verified and len(looked_up) == 8 and accepted.env_images["CDNF_CORE_IMAGE"].endswith("c" * 64)


def test_a_release_without_the_optional_lightning_stream_image_still_verifies_and_cannot_use_it(repo) -> None:
    repo.tag("v9.12.40")

    def registry(name: str, tag: str) -> str:
        if name == "lightning-stream":
            raise ValidationError(f"The image {name}:{tag} is not published")
        return "sha256:" + "c" * 64

    accepted = verify(repo, "v9.12.40", FakeGitHub(), accept_unverified="installed before verified releases", registry=registry)
    assert "CDNF_LIGHTNING_STREAM_IMAGE" not in accepted.env_images and "CDNF_CORE_IMAGE" in accepted.env_images

    def broken(name: str, tag: str) -> str:
        if name == "core":
            raise ValidationError(f"The image {name}:{tag} is not published")
        return "sha256:" + "c" * 64

    with pytest.raises(ValidationError, match="not published"):
        verify(repo, "v9.12.40", FakeGitHub(), accept_unverified="installed before verified releases", registry=broken)


def test_a_signature_from_a_key_that_is_not_allowed_is_refused(repo) -> None:
    repo.tag("v9.12.40", key=repo.stranger)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    with pytest.raises(ValidationError, match="not from an allowed release signer"):
        verify(repo, "v9.12.40", github, accept_unverified="no override for a wrong signer")


def test_the_project_signer_may_sign_only_security_patches(repo) -> None:
    repo.tag("v9.12.40", key=repo.project)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    with pytest.raises(ValidationError, match="is a release, which security-patches may not sign"):
        verify(repo, "v9.12.40", github)

    repo.notes("v9.12.41", base="v9.12.40")
    commit = repo.commit("security patch")
    repo.tag("v9.12.41", key=repo.project)
    github.publish("v9.12.41", ci_manifest("v9.12.41", commit))
    patch = verify(repo, "v9.12.41", github)
    assert patch.kind == "security-patch" and patch.signer == "security-patches" and patch.base == "v9.12.40"
    assert patch.fixes[0]["id"] == "GHSA-aaaa-bbbb-cccc"


def test_a_patch_record_must_name_an_earlier_release_of_the_same_series(repo) -> None:
    for base in ("v9.11.40", "v9.12.41", "v8.12.40", "main"):
        repo.notes("v9.12.41", base=base)
        repo.commit(f"bad base {base}")
        repo.tag("v9.12.41", key=repo.project)
        github = FakeGitHub()
        github.publish("v9.12.41", ci_manifest("v9.12.41", git(repo.path, "rev-parse", "HEAD")))
        with pytest.raises(ValidationError, match="earlier release of the same series"):
            verify(repo, "v9.12.41", github)
        git(repo.path, "checkout", "-q", "main")
        git(repo.path, "tag", "-d", "v9.12.41")


def test_draft_and_prerelease_releases_are_not_published_releases(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    commit = git(repo.path, "rev-parse", "HEAD")
    for flags in ({"draft": True}, {"prerelease": True}):
        github = FakeGitHub()
        github.publish("v9.12.40", ci_manifest("v9.12.40", commit), **flags)
        with pytest.raises(ValidationError, match="draft or a prerelease"):
            verify(repo, "v9.12.40", github, accept_unverified="never for a draft")


def test_the_checkout_must_be_on_the_tag(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    repo.commit("later work")
    with pytest.raises(ValidationError, match="not on v9.12.40"):
        trust.verify_published(repo.path, "v9.12.40", repo.path / "security/allowed_signers", get=FakeGitHub(), run=FakeCosign())
    with pytest.raises(ValidationError, match="not a stable release tag"):
        trust.verify_published(repo.path, "v9.12.40-rc.1", None, get=FakeGitHub(), run=FakeCosign())


def test_a_missing_manifest_asset_and_missing_source_commit_are_named(repo) -> None:
    repo.tag("v9.12.40", key=repo.owner)
    commit = git(repo.path, "rev-parse", "HEAD")
    github = FakeGitHub()
    github.publish("v9.12.40", None)
    with pytest.raises(trust.MissingProof) as missing:
        verify(repo, "v9.12.40", github)
    assert missing.value.missing == ["the release-manifest.json release asset", "the release-manifest.sigstore.json release asset"]
    old = ci_manifest("v9.12.40", commit)
    del old["source_commit"]
    github.publish("v9.12.40", old)
    with pytest.raises(trust.MissingProof, match="the source commit"):
        verify(repo, "v9.12.40", github)


def test_a_redirect_to_a_host_that_is_not_github_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.request

    class Answer(io.BytesIO):
        def geturl(self) -> str:
            return "https://evil.example.test/asset"

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: Answer(b"{}"))
    with pytest.raises(ValidationError, match="not GitHub"):
        trust.github_get("https://api.github.com/repos/CDNFoundry/CDNFoundry/releases/tags/v1.0.0")


def test_the_shipped_allowed_signers_file_parses_and_names_only_known_principals() -> None:
    root = Path(__file__).resolve().parents[2]
    lines = [line for line in (root / trust.SIGNERS_PATH).read_text().splitlines() if line and not line.startswith("#")]
    assert lines, "the owner key must be listed"
    for line in lines:
        principal, options, kind, _key = line.split(" ", 3)
        assert principal in trust.PRINCIPAL_KINDS and options == 'namespaces="git"' and kind == "ssh-ed25519"


def test_the_fleet_cosign_build_is_the_release_ci_signs_with() -> None:
    root = Path(__file__).resolve().parents[2]
    assert f"gcr.io/projectsigstore/cosign:{trust.COSIGN_VERSION}@sha256:" in (root / ".github/workflows/ci.yml").read_text()
    assert {system for system, _ in trust.COSIGN_BUILDS} == {"linux", "darwin", "windows"}


def test_engine_pins_the_signers_of_a_verified_release_and_adopts_a_rotation_only_through_a_signed_tag(repo, tmp_path: Path) -> None:
    from cdnfoundry_fleet.engine import FleetEngine

    repo.tag("v9.12.40", key=repo.owner)
    github = FakeGitHub()
    github.publish("v9.12.40", ci_manifest("v9.12.40", git(repo.path, "rev-parse", "HEAD")))
    engine = FleetEngine(tmp_path / "state", repo.path, tmp_path / "out", transport=object(), say=lambda _m: None)
    engine.release_verifier = lambda root, tag, signers, **kw: trust.verify_published(root, tag, signers, get=github, run=FakeCosign(), **kw)
    git(repo.path, "checkout", "-q", "v9.12.40")
    assert engine.verify_published("v9.12.40").verified
    pinned = engine.work / "releases" / "allowed_signers"
    assert pinned.read_text() == repo.signers()

    # A checkout that swaps in its own signers file does not change what Fleet trusts.
    git(repo.path, "checkout", "-q", "main")
    repo.write("security/allowed_signers", f'release-owner namespaces="git" {" ".join(repo.stranger.with_suffix(".pub").read_text().split()[:2])}\n')
    repo.notes("v9.12.41")
    repo.commit("hostile signers")
    repo.tag("v9.12.41", key=repo.stranger)
    github.publish("v9.12.41", ci_manifest("v9.12.41", git(repo.path, "rev-parse", "HEAD")))
    git(repo.path, "checkout", "-q", "v9.12.41")
    with pytest.raises(ValidationError, match="not from an allowed release signer"):
        engine.verify_published("v9.12.41")
    assert pinned.read_text() == repo.signers()

    # A rotation signed by a key Fleet already trusts is adopted.
    git(repo.path, "checkout", "-q", "main")
    repo.write("security/allowed_signers", repo.signers(project=False))
    repo.notes("v9.12.42")
    repo.commit("drop the project signer")
    repo.tag("v9.12.42", key=repo.owner)
    github.publish("v9.12.42", ci_manifest("v9.12.42", git(repo.path, "rev-parse", "HEAD")))
    git(repo.path, "checkout", "-q", "v9.12.42")
    assert engine.verify_published("v9.12.42").verified
    assert pinned.read_text() == repo.signers(project=False)


def test_engine_records_an_override_in_its_events(repo, tmp_path: Path) -> None:
    from cdnfoundry_fleet.engine import FleetEngine

    repo.tag("v9.12.40")
    engine = FleetEngine(tmp_path / "state", repo.path, tmp_path / "out", transport=object(), say=lambda _m: None)
    engine.release_verifier = lambda root, tag, signers, **kw: trust.verify_published(
        root, tag, signers, get=FakeGitHub(), run=FakeCosign(), registry=lambda _n, _t: "sha256:" + "d" * 64, **kw)
    git(repo.path, "checkout", "-q", "v9.12.40")
    engine.verify_published("v9.12.40", accept_unverified="installed before verified releases")
    assert engine.events[-1]["kind"] == "unverified-release" and engine.events[-1]["reason"] == "installed before verified releases"
    assert not (engine.work / "releases" / "allowed_signers").exists()
    assert json.dumps(engine.events)
