from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
sys.path.insert(0, str(ROOT / "tests" / "fleet"))

import dependency_audit  # noqa: E402
import security_patches as sp  # noqa: E402
from release_fixtures import COMPONENTS, git, signed_repo  # noqa: E402

TODAY = dt.date(2026, 12, 14)
A, B = "sha256:" + "a" * 64, "sha256:" + "b" * 64
COMPOSER = {"content-hash": "x", "packages": [{"name": "vendor/library", "version": "1.4.0", "require": {"vendor/helper": "^1"}},
                                              {"name": "vendor/helper", "version": "1.0.0"}], "packages-dev": [{"name": "dev/tool", "version": "3.0.0"}]}
NPM = {"name": "core", "lockfileVersion": 3, "packages": {"": {}, "node_modules/axios": {"version": "1.7.0"}, "node_modules/vite": {"version": "7.0.0", "dev": True}}}
GO_MOD = "module example.test/agent\n\ngo 1.26\n\nrequire golang.org/x/net v0.30.0\n"
COMPOSE = f"services:\n  database:\n    image: postgres:18.6-alpine3.24@{A}\n"


class World:
    """A fixture world assembled in the test, written to JSON for the CLI."""

    def __init__(self) -> None:
        self.data = {"releases": {}, "assets": {}, "tags": {}, "advisories": {"GitHub Advisory Database": [], "OSV": [], "Packagist": []}, "scans": {},
                     "registry_tags": {}, "registry_digests": {}, "unreachable": [], "unpublished_images": [], "bad_bundles": []}

    def publish(self, repo, tag: str, *, bundle: bool = True, draft: bool = False, prerelease: bool = False) -> None:
        commit = git(repo.path, "rev-parse", f"refs/tags/{tag}^{{commit}}")
        manifest = {"schema_version": 1, "release_version": tag, "source_commit": commit,
                    "images": [{"component": c, "image": f"ghcr.io/cdnfoundry/cdnfoundry-{c}@{A}"} for c in COMPONENTS]}
        assets = [{"name": "release-manifest.json", "url": f"https://api.github.com/assets/{tag}/m"}]
        self.data["assets"][f"https://api.github.com/assets/{tag}/m"] = manifest
        if bundle:
            assets.append({"name": "release-manifest.sigstore.json", "url": f"https://api.github.com/assets/{tag}/b"})
            self.data["assets"][f"https://api.github.com/assets/{tag}/b"] = {}
        self.data["releases"][tag] = {"tag_name": tag, "draft": draft, "prerelease": prerelease, "assets": assets}

    def advisory(self, source: str, ecosystem: str, package: str, ident: str, severity: str, fixed: list[str], aliases: list[str] | None = None) -> None:
        self.data["advisories"][source].append({"id": ident, "ecosystem": ecosystem, "package": package, "severity": severity, "fixed": fixed,
                                                "url": f"https://example.test/{ident}", "aliases": aliases or []})

    def world(self, tmp: Path) -> sp.FixtureWorld:
        path = tmp / "world.json"
        path.write_text(json.dumps(self.data))
        return sp.FixtureWorld(path)


def release(repo, tag: str, key=None) -> None:
    repo.write("core/composer.lock", json.dumps(COMPOSER, indent=4))
    repo.write("core/package-lock.json", json.dumps(NPM, indent=2))
    repo.write("edge-agent/go.mod", GO_MOD)
    repo.write("edge-agent/go.sum", "golang.org/x/net v0.30.0 h1:x=\ngolang.org/x/net v0.30.0/go.mod h1:y=\n")
    repo.write(sp.COMPOSE, COMPOSE)
    repo.write("compose.dev.yml", COMPOSE)
    repo.write("tests/e2e/database_check.py", f'IMAGE = "postgres:18.6-alpine3.24@{A}"\n')
    repo.notes(tag)
    repo.commit(f"release {tag}")
    repo.tag(tag, key=key or repo.owner)


@pytest.fixture()
def repo(tmp_path: Path):
    repo = signed_repo(tmp_path)
    release(repo, "v9.11.5")
    release(repo, "v9.12.40")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(repo.path, "remote", "add", "origin", str(origin))
    git(repo.path, "push", "-q", "origin", "main", "--tags")
    git(repo.path, "push", "-q", "origin", "v9.11.5^{commit}:refs/heads/autopatch/9.11")
    git(repo.path, "fetch", "-q", "origin")
    return repo


@pytest.fixture()
def world(repo) -> World:
    world = World()
    world.publish(repo, "v9.11.5")
    world.publish(repo, "v9.12.40")
    return world


def run_plan(repo, world: World, tmp: Path, **options) -> dict:
    return sp.plan(repo.path, world.world(tmp), minimum=options.get("minimum", "HIGH"), today=TODAY, signers_file=repo.path / "security/allowed_signers",
                   exceptions_text=options.get("exceptions"))


def test_a_no_fix_day_patches_nothing_and_says_so(repo, world, tmp_path: Path) -> None:
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "no-fix" and document["candidate"] is None
    assert document["latest_release"]["tag"] == "v9.12.40" and document["security_branch"] == "autopatch/9.12"
    assert document["enrollment"]["action"] == "create" and document["superseded"] == ["autopatch/9.11"]
    assert document["sources"] == {"GitHub Advisory Database": "answered", "OSV": "answered", "Packagist": "answered", "Trivy": "answered"}
    assert sp.validate_status(sp.status_document(document)) == []


def test_a_qualifying_fix_is_combined_into_one_candidate_that_passes_the_content_rule(repo, world, tmp_path: Path) -> None:
    world.advisory("GitHub Advisory Database", "composer", "vendor/library", "GHSA-aaaa-bbbb-cccc", "HIGH", ["1.4.2"], ["CVE-2026-1"])
    world.advisory("OSV", "composer", "vendor/library", "CVE-2026-1", "HIGH", ["1.4.1", "1.4.2", "2.0.0"], ["GHSA-aaaa-bbbb-cccc"])
    world.advisory("OSV", "npm", "axios", "GHSA-dddd-eeee-ffff", "CRITICAL", ["1.7.4"])
    world.advisory("OSV", "npm", "axios", "GHSA-low0-low0-low0", "LOW", ["1.8.0"])
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "fix-available"
    fixes = {f["package"]: f for f in document["fixes"]}
    assert set(fixes) == {"vendor/library", "axios"}
    assert fixes["vendor/library"]["to"] == "1.4.2" and fixes["vendor/library"]["id"] == "GHSA-aaaa-bbbb-cccc"
    assert "GitHub Advisory Database" in fixes["vendor/library"]["source"] and "OSV" in fixes["vendor/library"]["source"]
    assert document["candidate"] == {"base": "v9.12.40", "tag": "v9.12.41"}
    detection = sp.Detection(document["fixes"], document["blocked"], document["excepted"], document["sources"])
    built = sp.prepare(repo.path, "v9.12.40", "v9.12.41", detection, sp.LockfileOnly(), TODAY)
    assert built.report["ok"], built.report["violations"]
    assert "No database migration, no configuration change." in built.notes and "GHSA-dddd-eeee-ffff" in built.notes
    assert "base: v9.12.40" in built.notes
    assert git(repo.path, "worktree", "list").count("\n") == 0  # the scratch worktree is gone


def test_only_the_latest_series_is_patched_and_numbers_compare_as_numbers(repo, world, tmp_path: Path) -> None:
    git(repo.path, "checkout", "-q", "main")
    release(repo, "v10.0.3")
    world.publish(repo, "v10.0.3")
    world.advisory("OSV", "npm", "axios", "GHSA-dddd-eeee-ffff", "HIGH", ["1.7.4"])
    document = run_plan(repo, world, tmp_path)
    assert document["latest_release"]["tag"] == "v10.0.3" and document["candidate"]["tag"] == "v10.0.4"
    assert document["superseded"] == ["autopatch/9.11"]


@pytest.mark.parametrize("problem", ["unverified", "lightweight", "draft", "prerelease", "no-bundle", "no-release", "bad-bundle", "unpublished"])
def test_a_highest_tag_that_fails_a_check_blocks_and_never_falls_back(repo, world, tmp_path: Path, problem: str) -> None:
    if problem == "unverified":
        world.data["tags"]["v9.12.40"] = ["tag", False, "unknown_key"]
    elif problem == "lightweight":
        world.data["tags"]["v9.12.40"] = ["commit", False, "lightweight tag"]
    elif problem in ("draft", "prerelease"):
        world.publish(repo, "v9.12.40", **{problem: True})
    elif problem == "no-bundle":
        world.publish(repo, "v9.12.40", bundle=False)
    elif problem == "no-release":
        del world.data["releases"]["v9.12.40"]
    elif problem == "bad-bundle":
        world.data["bad_bundles"].append("v9.12.40")
    else:
        world.data["unpublished_images"].append(f"ghcr.io/cdnfoundry/cdnfoundry-core@{A}")
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "blocked" and document["latest_release"] is None
    assert "v9.12.40" in document["blocked"][0]["reason"]
    assert sp.validate_status(sp.status_document(document)) == []


def test_an_unsigned_highest_tag_blocks(repo, world, tmp_path: Path) -> None:
    git(repo.path, "checkout", "-q", "main")
    release(repo, "v9.12.41", key=repo.stranger)
    world.publish(repo, "v9.12.41")
    assert "not from an allowed release signer" in run_plan(repo, world, tmp_path)["blocked"][0]["reason"]


def test_an_unreachable_source_is_never_a_no_fix_day(repo, world, tmp_path: Path) -> None:
    world.data["unreachable"].append("OSV")
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "not-fully-checked" and document["sources"]["OSV"].startswith("unavailable")


def test_an_advisory_the_ci_audit_refuses_joins_a_patch_but_starts_none(repo, world, tmp_path: Path) -> None:
    # Below the minimum severity, and only Packagist knows them: `composer audit` still fails the qualification run.
    world.advisory("Packagist", "composer", "vendor/library", "GHSA-medium", "medium", ["1.4.2"])
    world.advisory("Packagist", "composer", "dev/tool", "PKSA-dev", "LOW", ["3.0.1"])
    world.advisory("GitHub Advisory Database", "npm", "axios", "GHSA-moderate", "moderate", ["1.7.5"])
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "no-fix" and document["candidate"] is None and document["fixes"] == []

    world.advisory("OSV", "go", "golang.org/x/net", "GO-2026-1", "HIGH", ["0.31.0"])
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "fix-available"
    assert {(f["id"], f["to"]) for f in document["fixes"]} == {("GO-2026-1", "0.31.0"), ("GHSA-medium", "1.4.2"), ("PKSA-dev", "3.0.1"), ("GHSA-moderate", "1.7.5")}
    detection = sp.Detection(document["fixes"], document["blocked"], document["excepted"], document["sources"])
    built = sp.prepare(repo.path, "v9.12.40", "v9.12.41", detection, sp.LockfileOnly(), TODAY)
    assert built.report["ok"], built.report["violations"]
    assert sp.fix_present(repo.path, built.commit, next(f for f in document["fixes"] if f["id"] == "PKSA-dev"))[0]


@pytest.mark.parametrize("fixed", [[], ["2.0.0"]])
def test_an_advisory_without_an_installable_fix_holds_no_patch_back(repo, world, tmp_path: Path, fixed: list[str]) -> None:
    world.advisory("OSV", "go", "golang.org/x/net", "GO-2026-1", "HIGH", ["0.31.0"])
    world.advisory("Packagist", "composer", "vendor/library", "PKSA-open", "LOW", fixed)
    world.advisory("Packagist", "composer", "vendor/helper", "PKSA-high", "HIGH", fixed)
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "fix-available" and document["candidate"] == {"base": "v9.12.40", "tag": "v9.12.41"}
    assert [f["id"] for f in document["fixes"]] == ["GO-2026-1"]
    # The High finding is still in the feed as blocked; the one below the minimum is CI's to warn about.
    assert [b["id"] for b in document["blocked"]] == ["PKSA-high"]
    assert sp.validate_status(sp.status_document(document)) == []


@pytest.mark.parametrize("silent", ["GitHub Advisory Database", "OSV", "Packagist", "Trivy"])
def test_no_candidate_is_pushed_while_a_source_is_silent(repo, world, tmp_path: Path, silent: str) -> None:
    source = "Packagist" if silent == "OSV" else "OSV"
    world.advisory(source, "go", "golang.org/x/net", "GO-2026-1", "HIGH", ["0.31.0"])
    world.data["unreachable"].append(silent)
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "not-fully-checked" and document["candidate"] is None
    assert sp.validate_status(sp.status_document(document)) == []


def test_the_plan_knows_what_the_audits_of_ci_refuse() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    for target in ("composer", "npm", "docs"):
        assert f"scripts/ci/dependency_audit.py {target}\n" in workflow
    assert "composer audit" not in workflow and "npm audit" not in workflow
    assert " ".join(dependency_audit.AUDITS["composer"].command) == "composer audit --locked --no-interaction --format=json"
    assert " ".join(dependency_audit.AUDITS["npm"].command) == "npm audit --omit=dev --audit-level=moderate --json"
    assert " ".join(dependency_audit.AUDITS["docs"].command) == "npm audit --audit-level=high --json"
    assert sp.CI_AUDITS["composer"] == ("Packagist", "UNKNOWN") and dependency_audit.AUDITS["composer"].level == ""
    assert sp.CI_AUDITS["npm"] == ("GitHub Advisory Database", sp.sources.severity_word(dependency_audit.AUDITS["npm"].level))


@pytest.mark.parametrize(("constraint", "version", "expected"), [
    (">=2.6.0,<2.11.1", "2.10.11", True), (">=2.6.0,<2.11.1", "v2.11.1", False), (">=1.0,<1.2.3|>=2.0.0,<2.0.4", "2.0.3", True),
    ("<=3.1.0", "3.1.0", True), ("<=3.1.0", "3.1.1", False), (">=1.0 <1.5 || 2.0.0", "2.0.0", True), ("*", "1.0.0", True), ("", "1.0.0", False),
])
def test_packagist_ranges_name_the_affected_versions(constraint: str, version: str, expected: bool) -> None:
    assert sp.sources.affects(constraint, version) is expected


def test_packagist_advisories_carry_the_github_id_and_skip_versions_they_do_not_affect(monkeypatch) -> None:
    entry = {"advisoryId": "PKSA-1", "cve": None, "affectedVersions": ">=2.6.0,<2.11.1", "severity": "medium", "link": "https://example.test/a",
             "sources": [{"name": "GitHub", "remoteId": "GHSA-aaaa"}]}
    releases = {"packages": {"vendor/library": [{"version": v} for v in ("v3.0.0", "2.11.1", "2.11.1-RC1", "2.10.11")]}, "minified": "composer/2.0"}
    monkeypatch.setattr(sp.sources, "request", lambda url, **_k: (json.dumps(
        releases if "/p2/" in url else {"advisories": {"vendor/library": [entry]}}).encode(), {}))
    found = sp.sources.Packagist().advisories("composer", {"vendor/library": "2.10.11"})
    assert [(a.id, a.aliases, a.severity, a.fixed) for a in found] == [("GHSA-aaaa", ["PKSA-1"], "MEDIUM", ["2.11.1", "v3.0.0"])]
    assert sp.sources.Packagist().advisories("composer", {"vendor/library": "2.11.1"}) == []
    monkeypatch.setattr(sp.sources, "request", lambda *_a, **_k: (b'{"advisories": []}', {}))
    assert sp.sources.Packagist().advisories("composer", {"vendor/library": "2.10.11"}) == []


def test_a_newer_composer_changes_only_the_packages_that_moved(repo) -> None:
    before = (ROOT / "core/composer.lock").read_text()
    assert sp.only_moved(before, before) == before  # the format Composer writes is kept byte for byte
    after = json.loads(before)
    after["plugin-api-version"] = "99.0.0"
    for package in after["packages"] + after["packages-dev"]:
        package["published-time"] = "2026-12-01T00:00:00+00:00"
    after["packages"][0]["version"] = "99.9.9"
    result, old = json.loads(sp.only_moved(before, json.dumps(after))), json.loads(before)
    assert result["packages"][0]["version"] == "99.9.9" and "published-time" in result["packages"][0]
    assert result["packages"][1:] == old["packages"][1:] and result["packages-dev"] == old["packages-dev"]
    assert result["plugin-api-version"] == old["plugin-api-version"]


def test_major_only_and_unfixed_findings_are_reported_not_skipped(repo, world, tmp_path: Path) -> None:
    world.advisory("OSV", "composer", "vendor/library", "GHSA-major", "HIGH", ["2.0.1"])
    world.advisory("OSV", "go", "golang.org/x/net", "GO-2026-1", "CRITICAL", [])
    document = run_plan(repo, world, tmp_path)
    reasons = {b["id"]: b["reason"] for b in document["blocked"]}
    assert reasons == {"GHSA-major": "the fix exists only in a new major version", "GO-2026-1": "there is no upstream fix"}
    assert document["result"] == "blocked-fixes" and document["candidate"] is None


def test_a_time_limited_exception_moves_an_unfixed_finding_to_accepted(repo, world, tmp_path: Path) -> None:
    world.advisory("OSV", "go", "golang.org/x/net", "GO-2026-1", "CRITICAL", [])
    exceptions = ("exceptions:\n  - id: GO-2026-1\n    expires: 2027-01-10\n    evidence: The vulnerable function is not linked.\n    approved_by: owner\n"
                  "  - id: GO-OLD\n    expires: 2026-12-01\n    evidence: old\n    approved_by: owner\n"
                  "  - id: GO-FOREVER\n    expires: 2030-01-01\n    evidence: forever\n    approved_by: owner\n")
    document = run_plan(repo, world, tmp_path, exceptions=exceptions)
    assert [e["id"] for e in document["excepted"]] == ["GO-2026-1"] and not document["blocked"]
    assert document["exception_problems"] == ["GO-OLD expired on 2026-12-01", "GO-FOREVER runs past the 90-day limit"]


def test_an_image_moves_within_its_tag_line_when_the_newer_image_fixes_it(repo, world, tmp_path: Path) -> None:
    old, new = f"postgres:18.6-alpine3.24@{A}", f"postgres:18.7-alpine3.24@{B}"
    world.data["scans"][old] = [{"id": "CVE-2026-9", "package": "libpq", "fixed": "18.7", "severity": "HIGH", "url": "https://example.test/c", "class": "os-pkgs"}]
    world.data["registry_tags"]["library/postgres"] = ["18.6-alpine3.24", "18.7-alpine3.24", "19.0-alpine3.24", "18.7-alpine3.25"]
    world.data["registry_digests"]["library/postgres:18.7-alpine3.24"] = B
    document = run_plan(repo, world, tmp_path)
    assert document["fixes"] == [{"id": "CVE-2026-9", "ecosystem": "image", "severity": "HIGH", "source": "Trivy", "url": "https://example.test/c",
                                  "package": "postgres", "from": old, "to": new}]
    detection = sp.Detection(document["fixes"], [], [], document["sources"])
    built = sp.prepare(repo.path, "v9.12.40", "v9.12.41", detection, sp.LockfileOnly(), TODAY)
    assert built.report["ok"], built.report["violations"]
    # The development stack and the e2e scripts move with production, so the branch passes its own image parity check.
    assert new in sp.show(repo.path, built.commit, "compose.dev.yml")
    assert new in sp.show(repo.path, built.commit, "tests/e2e/database_check.py")


def test_an_image_finding_with_no_newer_image_in_line_is_blocked(repo, world, tmp_path: Path) -> None:
    world.data["scans"][f"postgres:18.6-alpine3.24@{A}"] = [{"id": "CVE-2026-9", "package": "libpq", "fixed": "18.7", "severity": "HIGH", "url": "u", "class": "os-pkgs"}]
    document = run_plan(repo, world, tmp_path)
    assert document["blocked"][0]["reason"] == "no image in the same tag line fixes it"


def test_missed_events_are_recovered_and_the_branch_advances_only_when_patches_are_carried(repo, world, tmp_path: Path) -> None:
    # The branch exists from an earlier patch: v9.12.41 fixed vendor/library on autopatch/9.12.
    git(repo.path, "push", "-q", "origin", "v9.12.40^{commit}:refs/heads/autopatch/9.12")
    git(repo.path, "checkout", "-q", "-B", "patching", "v9.12.40")
    fixed = json.loads(json.dumps(COMPOSER))
    fixed["packages"][0]["version"] = "1.4.2"
    repo.write("core/composer.lock", json.dumps(fixed, indent=4))
    repo.notes("v9.12.41", base="v9.12.40", fixes=[{"id": "GHSA-x", "ecosystem": "composer", "package": "vendor/library", "from": "1.4.0", "to": "1.4.2"}])
    repo.commit("security patch")
    repo.tag("v9.12.41", key=repo.project)
    git(repo.path, "push", "-q", "origin", "HEAD:refs/heads/autopatch/9.12", "--tags")
    git(repo.path, "fetch", "-q", "origin")
    world.publish(repo, "v9.12.41")
    assert run_plan(repo, world, tmp_path)["enrollment"]["action"] == "none"

    # A normal release from main that lacks the fix blocks the series with the conflict explained.
    git(repo.path, "checkout", "-q", "main")
    release(repo, "v9.12.42")
    world.publish(repo, "v9.12.42")
    document = run_plan(repo, world, tmp_path)
    assert document["result"] == "blocked" and "v9.12.41 fixed GHSA-x in vendor/library (1.4.2), but v9.12.42 has vendor/library 1.4.0" in document["blocked"][0]["reason"]

    # The next normal release carries it (dev received the fix), so the branch advances.
    repo.write("core/composer.lock", json.dumps(fixed, indent=4))
    repo.notes("v9.12.43")
    repo.commit("release v9.12.43")
    repo.tag("v9.12.43", key=repo.owner)
    world.publish(repo, "v9.12.43")
    document = run_plan(repo, world, tmp_path)
    assert document["enrollment"]["action"] == "advance" and document["result"] == "no-fix"


def test_status_schema_rejects_malformed_documents() -> None:
    good = sp.status_document({"schema_version": 1, "run_at": "2026-12-14T03:00:00Z", "result": "no-fix", "latest_release": {"tag": "v1.2.3"},
                               "security_branch": "autopatch/1.2", "fixes": [], "blocked": [], "excepted": [], "sources": {}, "superseded": []},
                              latest_patch={"tag": "v1.2.3"})
    assert sp.validate_status(good) == []
    for key, value in (("schema_version", 2), ("run_at", "yesterday"), ("result", "fine"), ("latest_release", {"tag": "main"}), ("fixes", "none"),
                       ("latest_patch", {"tag": "v1.2"})):
        assert sp.validate_status({**good, key: value})


def test_the_cli_dry_run_writes_plan_candidate_and_status_and_pushes_nothing(repo, world, tmp_path: Path) -> None:
    world.advisory("OSV", "npm", "axios", "GHSA-dddd-eeee-ffff", "CRITICAL", ["1.7.4"])
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(world.data))
    out = tmp_path / "out"
    refs_before = git(repo.path, "ls-remote", "origin")
    common = ["--repo", str(repo.path), "--fixture", str(fixture), "--out", str(out), "--today", "2026-12-14"]
    assert sp.main(["plan", *common, "--signers", str(repo.path / "security/allowed_signers"), "--exceptions", str(tmp_path / "none.yaml")]) == 0
    assert sp.main(["prepare", *common, "--lockfile-only-fixture"]) == 0
    assert sp.main(["status", *common]) == 0
    assert json.loads((out / "candidate.json").read_text())["report"]["ok"]
    assert (out / "candidate.bundle").stat().st_size > 0
    assert json.loads((out / "status.json").read_text())["result"] == "fix-available"
    assert git(repo.path, "ls-remote", "origin") == refs_before


def test_the_shipped_exception_file_parses_and_holds_no_stale_entry() -> None:
    active, problems = sp.load_exceptions((ROOT / sp.EXCEPTIONS_PATH).read_text(), dt.date.today())
    assert problems == [] and all(entry["evidence"] for entry in active.values())


def test_the_status_feed_carries_the_latest_patch_forward_and_records_a_publication(tmp_path: Path) -> None:
    daily = {"schema_version": 1, "run_at": "2026-12-14T03:00:00Z", "result": "no-fix", "latest_release": {"tag": "v1.2.4"},
             "security_branch": "autopatch/1.2", "fixes": [], "blocked": [], "excepted": [], "sources": {}, "superseded": []}
    previous = sp.status_document(daily, latest_patch={"tag": "v1.2.4", "base": "v1.2.3"})
    assert sp.status_document(daily, previous=previous)["latest_patch"]["tag"] == "v1.2.4"
    assert sp.status_document(daily, previous={"schema_version": 9})["latest_patch"] is None

    (tmp_path / "previous.json").write_text(json.dumps(previous))
    confirmed = {"tag": "v1.2.5", "security_patch": True, "base": "v1.2.4", "published": True, "problems": [], "fixes": ["GHSA-x"],
                 "url": "https://github.com/CDNFoundry/CDNFoundry/releases/tag/v1.2.5"}
    (tmp_path / "confirm.json").write_text(json.dumps(confirmed))
    out = tmp_path / "out"
    args = ["status", "--out", str(out), "--previous", str(tmp_path / "previous.json"), "--confirmed", str(tmp_path / "confirm.json")]
    assert sp.main(args) == 0
    status = json.loads((out / "status.json").read_text())
    assert status["result"] == "published" and status["latest_patch"]["tag"] == "v1.2.5" and status["latest_release"] == {"tag": "v1.2.4"}
    assert sp.validate_status(status) == []

    (tmp_path / "confirm.json").write_text(json.dumps({**confirmed, "published": False, "problems": ["the release lacks release-manifest.json"]}))
    assert sp.main(args) == 0
    failed = json.loads((out / "status.json").read_text())
    assert failed["result"] == "publish-failed" and failed["latest_patch"]["tag"] == "v1.2.4"

    (tmp_path / "confirm.json").write_text(json.dumps({"tag": "v1.3.0", "security_patch": False}))
    (out / "status.json").unlink()
    assert sp.main(args) == 0 and not (out / "status.json").exists()


def test_the_status_commit_holds_only_the_feed_and_builds_on_the_branch(repo, tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "status.json").write_text(json.dumps({"run_at": "2026-12-14T03:00:00Z", "result": "no-fix"}))
    first = sp.status_commit(repo.path, out / "status.json", None)
    second = sp.status_commit(repo.path, out / "status.json", first)
    assert git(repo.path, "ls-tree", "--name-only", second) == "status.json"
    assert git(repo.path, "rev-list", "--count", second) == "2"
    assert git(repo.path, "log", "-1", "--format=%s", second) == "Security patch status 2026-12-14T03:00:00Z: no-fix"


# -- the daily run fixes what it can and passes what it cannot -----------------------------------------------------------

def daily(repo, world: World, tmp_path: Path, managers=None, monkeypatch=None) -> tuple[list[int], dict, Path]:
    """plan, prepare and status as security-patches.yml runs them; returns their exit codes and the status feed."""
    fixture, out = tmp_path / "fixture.json", tmp_path / "out"
    fixture.write_text(json.dumps(world.data))
    common = ["--repo", str(repo.path), "--fixture", str(fixture), "--out", str(out), "--today", "2026-12-14"]
    flags = []
    if managers is None:
        flags = ["--lockfile-only-fixture"]
    else:
        monkeypatch.setattr(sp, "PackageManagers", lambda: managers)
    codes = [sp.main(["plan", *common, "--signers", str(repo.path / "security/allowed_signers"), "--exceptions", str(tmp_path / "none.yaml")]),
             sp.main(["prepare", *common, *flags]), sp.main(["status", *common])]
    return codes, json.loads((out / "status.json").read_text()), out


@pytest.mark.parametrize("severity", ["LOW", "MEDIUM", "HIGH", "CRITICAL"])
@pytest.mark.parametrize("fixed", [[], ["2.0.0"]])
def test_a_day_with_nothing_installable_ends_green_and_keeps_the_finding_visible(repo, world, tmp_path: Path, severity: str, fixed: list[str]) -> None:
    for source in ("GitHub Advisory Database", "OSV", "Packagist"):
        world.advisory(source, "composer", "vendor/library", "GHSA-open", severity, fixed)
    world.data["scans"][f"postgres:18.6-alpine3.24@{A}"] = [{"id": "CVE-2026-9", "package": "libpq", "fixed": "18.7", "severity": severity,
                                                             "url": "u", "class": "os-pkgs"}]
    codes, status, out = daily(repo, world, tmp_path)
    assert codes == [0, 0, 0] and not (out / "candidate.bundle").exists()
    reported = severity in ("HIGH", "CRITICAL")
    assert status["result"] == ("blocked-fixes" if reported else "no-fix")
    assert sorted(b["id"] for b in status["blocked"]) == (["CVE-2026-9", "GHSA-open"] if reported else [])


@pytest.mark.parametrize("severity", ["HIGH", "CRITICAL"])
def test_an_installable_fix_is_patched_while_other_findings_stay_open(repo, world, tmp_path: Path, severity: str) -> None:
    world.advisory("OSV", "npm", "axios", "GHSA-fix", severity, ["1.7.4"])
    world.advisory("Packagist", "composer", "vendor/library", "PKSA-open", "CRITICAL", [])
    world.advisory("OSV", "go", "golang.org/x/net", "GO-major", "CRITICAL", ["1.0.0"])
    codes, status, out = daily(repo, world, tmp_path)
    assert codes == [0, 0, 0] and (out / "candidate.bundle").stat().st_size > 0
    assert status["result"] == "fix-available" and [f["id"] for f in status["fixes"]] == ["GHSA-fix"]
    assert sorted(b["id"] for b in status["blocked"]) == ["GO-major", "PKSA-open"]


class Managers(sp.LockfileOnly):
    """One package cannot be installed, the rest move."""

    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure

    def composer(self, tree: Path, package: str, version: str) -> None:
        if self.failure:
            raise self.failure
        # Composer can succeed and leave the version where it was.


@pytest.mark.parametrize("failure", [None, sp.NotInstallable("could not be resolved to an installable set")])
def test_a_fix_the_package_manager_cannot_install_is_left_out_and_reported(repo, world, tmp_path: Path, monkeypatch, failure) -> None:
    world.advisory("OSV", "npm", "axios", "GHSA-fix", "HIGH", ["1.7.4"])
    world.advisory("OSV", "composer", "vendor/library", "GHSA-held", "CRITICAL", ["1.4.2"])
    codes, status, out = daily(repo, world, tmp_path, Managers(failure), monkeypatch)
    assert codes == [0, 0, 0] and (out / "candidate.bundle").exists()
    assert [f["id"] for f in status["fixes"]] == ["GHSA-fix"] and [b["id"] for b in status["blocked"]] == ["GHSA-held"]
    candidate = json.loads((out / "candidate.json").read_text())
    assert candidate["report"]["ok"] and list(candidate["report"]["moved"]) == ["core/package-lock.json"]


def test_when_no_fix_installs_there_is_no_candidate_and_the_day_is_green(repo, world, tmp_path: Path, monkeypatch) -> None:
    world.advisory("OSV", "composer", "vendor/library", "GHSA-held", "CRITICAL", ["1.4.2"])
    codes, status, out = daily(repo, world, tmp_path, Managers(), monkeypatch)
    assert codes == [0, 0, 0] and not (out / "candidate.bundle").exists()
    assert status["result"] == "blocked-fixes" and status["fixes"] == [] and [b["id"] for b in status["blocked"]] == ["GHSA-held"]


def test_a_silent_registry_while_preparing_is_not_fully_checked(repo, world, tmp_path: Path, monkeypatch) -> None:
    world.advisory("OSV", "composer", "vendor/library", "GHSA-fix", "HIGH", ["1.4.2"])
    codes, status, out = daily(repo, world, tmp_path, Managers(sp.sources.SourceUnavailable("curl error 7")), monkeypatch)
    assert codes == [0, 0, 0] and not (out / "candidate.bundle").exists()
    assert status["result"] == "not-fully-checked" and status["sources"]["Package registries"].startswith("unavailable")


def test_a_silent_github_while_resolving_the_release_is_not_fully_checked(repo, world, tmp_path: Path) -> None:
    fixtures = world.world(tmp_path)

    def down(_tag: str):
        raise sp.sources.SourceUnavailable("api.github.com answered 502")

    fixtures.release = down
    document = sp.plan(repo.path, fixtures, minimum="HIGH", today=TODAY, signers_file=repo.path / "security/allowed_signers", exceptions_text=None)
    assert document["result"] == "not-fully-checked" and document["candidate"] is None
    assert sp.validate_status(sp.status_document(document)) == []


@pytest.mark.parametrize(("returncode", "output", "raised"), [
    (100, "curl error 7 while downloading", sp.sources.SourceUnavailable),
    (1, "npm error code ENOTFOUND", sp.sources.SourceUnavailable),
    (2, "Your requirements could not be resolved to an installable set of packages.", sp.NotInstallable),
    (1, "npm error code ERESOLVE", sp.NotInstallable),
    (1, "the lockfile is corrupt", sp.Blocked),
])
def test_a_package_manager_failure_is_only_a_red_run_when_it_is_a_real_one(monkeypatch, returncode: int, output: str, raised) -> None:
    monkeypatch.setattr(sp.subprocess, "run", lambda *_a, **_k: sp.subprocess.CompletedProcess([], returncode, "", output))
    with pytest.raises(raised):
        sp.PackageManagers().run(["composer", "update", "vendor/library"], ROOT)


def test_a_rebuild_is_claimed_only_when_it_is_the_whole_patch(repo, world, tmp_path: Path) -> None:
    project = f"ghcr.io/cdnfoundry/cdnfoundry-core@{A}"
    world.data["scans"][project] = [{"id": "CVE-OS", "package": "busybox", "fixed": "1.1-r0", "severity": "CRITICAL", "url": "u", "class": "os-pkgs"}]
    assert [f["ecosystem"] for f in run_plan(repo, world, tmp_path)["fixes"]] == ["rebuild"]
    world.advisory("OSV", "npm", "axios", "GHSA-fix", "HIGH", ["1.7.4"])
    document = run_plan(repo, world, tmp_path)
    assert [f["id"] for f in document["fixes"]] == ["GHSA-fix"] and [b["id"] for b in document["blocked"]] == ["CVE-OS"]


def test_every_image_the_release_uses_comes_from_a_registry_the_run_can_read() -> None:
    images = [line.split("image:", 1)[1].strip() for line in (ROOT / sp.COMPOSE).read_text().splitlines() if line.strip().startswith("image:")]
    images += [found.group("image") for path in sp.DOCKERFILES if (ROOT / path).is_file()
               for found in map(sp.patch_policy.FROM_LINE.match, (ROOT / path).read_text().splitlines()) if found]
    pinned = [i for i in images if "@sha256:" in i and "$" not in i]
    registries = {sp.sources.split_image(i)[0] for i in pinned}
    assert registries >= {"quay.io"}
    assert registries - set(sp.sources.Registry.TOKENS) == set()


def test_quay_is_read_with_an_anonymous_token(monkeypatch) -> None:
    calls = []

    def answer(url: str, **options):
        calls.append((url, options.get("headers", {}).get("Authorization")))
        return (b'{"token": "anonymous"}', {}) if "/auth?" in url else (b"", {"docker-content-digest": A})

    monkeypatch.setattr(sp.sources, "request", answer)
    assert sp.sources.Registry().digest(f"quay.io/coreos/etcd:v3.6.11@{B}") == A
    assert calls == [("https://quay.io/v2/auth?service=quay.io&scope=repository:coreos/etcd:pull", None),
                     (f"https://quay.io/v2/coreos/etcd/manifests/{B}", "Bearer anonymous")]


def test_every_page_of_a_long_tag_list_is_read(monkeypatch) -> None:
    first = "https://registry-1.docker.io/v2/library/postgres/tags/list?n=1000"
    pages = {first: (["9.6", "18.6-alpine3.24"], '</v2/library/postgres/tags/list?last=18.6&n=1000>; rel="next"'),
             "https://registry-1.docker.io/v2/library/postgres/tags/list?last=18.6&n=1000": (["18.7-alpine3.24"], "")}

    def answer(url: str, **_options):
        if "auth.docker.io" in url:
            return b'{"token": "anonymous"}', {}
        tags, link = pages[url]
        return json.dumps({"tags": tags}).encode(), {"link": link} if link else {}

    monkeypatch.setattr(sp.sources, "request", answer)
    assert sp.sources.Registry().tags(f"postgres:18.6-alpine3.24@{A}") == ["9.6", "18.6-alpine3.24", "18.7-alpine3.24"]
    pages[first] = (["9.6"], '<https://elsewhere.test/next>; rel="next"')
    with pytest.raises(sp.sources.SourceUnavailable, match="another host"):
        sp.sources.Registry().tags(f"postgres:18.6-alpine3.24@{A}")


@pytest.mark.parametrize(("result", "code"), [("not-fully-checked", 1), ("blocked", 1), ("no-fix", 0), ("fix-available", 0), ("blocked-fixes", 0)])
def test_a_live_run_that_checked_nothing_is_red_after_the_feed_is_published(tmp_path: Path, result: str, code: int) -> None:
    steps = yaml.safe_load((ROOT / ".github/workflows/security-patches.yml").read_text())["jobs"]["status"]["steps"]
    names = [step.get("name") for step in steps]
    assert names[-2:] == ["Push the status feed without force", "Fail the run when the latest release could not be checked"]
    (tmp_path / "security-patches").mkdir()
    (tmp_path / "security-patches/status.json").write_text(json.dumps({"result": result}))
    assert sp.subprocess.run(["bash", "-c", steps[-1]["run"]], cwd=tmp_path, capture_output=True).returncode == code


def test_the_summary_says_why_a_silent_source_holds_every_fix_back(repo, world, tmp_path: Path) -> None:
    world.data["unreachable"].append("OSV")
    document = sp.plan(repo.path, world.world(tmp_path), minimum="HIGH", today=TODAY, signers_file=repo.path / "security/allowed_signers", exceptions_text=None)
    assert "No patch was prepared: a source did not answer" in sp.summary(document)
