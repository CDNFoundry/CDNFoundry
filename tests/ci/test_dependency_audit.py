from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))

import dependency_audit as audit  # noqa: E402
import security_patch_sources as sources  # noqa: E402


class World:
    """A checkout with two locks, the answer of the package manager, and the releases Packagist offers."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.releases, self.exit, self.answer, self.stderr = root, {}, 0, {}, ""
        self.advisories: dict = {}
        for folder in ("core", "docs"):
            (root / folder).mkdir()
            (root / folder / "package-lock.json").write_text(json.dumps({"packages": {"node_modules/axios": {"version": "1.7.0"},
                                                                                     "node_modules/vite": {"version": "6.0.0"}}}))
        (root / "core/composer.json").write_text("{}")
        (root / "core/composer.lock").write_text(json.dumps({"packages": [{"name": "vendor/library", "version": "v4.32.0"}],
                                                             "packages-dev": [{"name": "dev/tool", "version": "3.0.0"}]}))
        monkeypatch.setattr(subprocess, "run", self.run)
        monkeypatch.setattr(sources, "request", self.request)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        monkeypatch.delenv("CDNF_SECURITY_REPORT_ONLY", raising=False)

    def run(self, command, **_options):
        stdout = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return subprocess.CompletedProcess(command, self.exit, stdout, self.stderr)

    def request(self, url: str, **_options):
        if "security-advisories" in url:
            return json.dumps({"advisories": self.advisories}).encode(), {}
        name = url.split("/p2/")[1].removesuffix(".json")
        if name not in self.releases:
            raise sources.SourceUnavailable("repo.packagist.org could not be reached")
        return json.dumps({"packages": {name: [{"version": v} for v in self.releases[name]]}}).encode(), {}

    def composer(self, constraint: str, releases: list[str], severity: str = "high", package: str = "vendor/library") -> None:
        self.exit = 1
        self.releases[package] = releases
        entry = {"advisoryId": "PKSA-1", "affectedVersions": constraint, "severity": severity, "link": "https://example.test/PKSA-1"}
        self.answer = {"advisories": {package: [entry]}, "abandoned": [], "filter": []}

    def npm(self, fix, severity: str = "high") -> None:
        self.exit = 1
        advisory = {"name": "axios", "severity": severity, "title": "t", "url": "https://github.com/advisories/GHSA-aaaa", "range": "<=1.7.0"}
        self.answer = {"vulnerabilities": {"axios": {"name": "axios", "severity": severity, "via": [advisory], "nodes": ["node_modules/axios"],
                                                     "fixAvailable": fix}}, "metadata": {}}

    def check(self, name: str) -> int:
        return audit.main([name], root=self.root)


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


@pytest.mark.parametrize(("constraint", "releases"), [("<4.33.0", ["v4.33.0"]), (">=3.4.0,<=4.32.0", ["v4.32.1", "v4.32.0"])])
def test_an_advisory_with_a_release_in_the_same_major_fails(world: World, capsys, constraint: str, releases: list[str]) -> None:
    world.composer(constraint, releases, severity="low")  # Composer counts every severity.
    assert world.check("composer") == 1
    assert "::error title=Dependency advisory::vendor/library v4.32.0" in capsys.readouterr().out


@pytest.mark.parametrize(("releases", "reason"), [
    (["v4.32.0", "v4.31.0", "v4.33.0-RC1", "dev-main"], "no fixed release yet"),
    (["v4.32.0", "v6.0.0", "v5.16.2"], "fixed only in the new major version 5"),
])
def test_an_advisory_without_an_installable_release_warns_and_passes(world: World, tmp_path: Path, monkeypatch, capsys, releases, reason) -> None:
    world.composer(">=3.4.0,<=5.16.0", releases)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert world.check("composer") == 0
    out = capsys.readouterr().out
    assert "::warning title=Dependency advisory::vendor/library v4.32.0" in out and reason in out and "::error" not in out
    assert f"| vendor/library | v4.32.0 | PKSA-1 | high | https://example.test/PKSA-1 | {reason} |" in summary.read_text()


def test_development_packages_and_ignored_advisories_are_judged_too(world: World) -> None:
    world.composer("<3.0.1", ["3.0.1"], package="dev/tool")
    world.answer["ignored-advisories"], world.answer["advisories"], world.exit = world.answer["advisories"], [], 0
    assert world.check("composer") == 1


@pytest.mark.parametrize(("fix", "code", "reason"), [
    (True, 1, "a fixed release can be installed"),
    ({"name": "axios", "version": "1.8.0", "isSemVerMajor": False}, 1, "a fixed release can be installed"),
    (False, 0, "no fixed release yet"),
    ({"name": "axios", "version": "2.0.0", "isSemVerMajor": True}, 0, "fixed only in the new major version 2.0.0"),
    ({"name": "parent", "version": "9.0.0", "isSemVerMajor": True}, 0, "fixed only in the new major version 9.0.0 of parent"),
])
def test_npm_follows_fix_available(world: World, capsys, fix, code: int, reason: str) -> None:
    world.npm(fix)
    assert world.check("docs") == code
    assert reason in capsys.readouterr().out


@pytest.mark.parametrize(("name", "severity", "code"), [("npm", "low", 0), ("npm", "moderate", 1), ("docs", "moderate", 0), ("docs", "critical", 1)])
def test_npm_counts_from_the_level_of_the_audit(world: World, name: str, severity: str, code: int) -> None:
    world.npm(True, severity)
    world.exit = code  # npm itself exits by the level.
    assert world.check(name) == code


def test_a_dependant_is_reported_through_the_package_that_holds_the_advisory(world: World, capsys) -> None:
    world.npm(False)
    world.answer["vulnerabilities"]["vite"] = {"name": "vite", "severity": "high", "via": ["axios"], "nodes": ["node_modules/vite"], "fixAvailable": False}
    assert world.check("docs") == 0
    assert "vite 6.0.0: through axios (high), no fixed release yet" in capsys.readouterr().out


@pytest.mark.parametrize(("name", "exit_code", "answer"), [
    ("composer", 100, ""),  # Composer when packagist.org is unreachable.
    ("composer", 0, ""),
    ("composer", 0, {"message": "?"}),
    ("composer", 1, {"advisories": [], "abandoned": []}),
    ("composer", 0, {"advisories": [], "abandoned": [], "unreachable-repositories": ["https://repo.example.test"]}),
    ("docs", 1, {"message": "request to the registry failed, reason: connect ECONNREFUSED", "error": {}}),
    ("docs", 1, "npm error audit endpoint returned an error"),
    ("docs", 1, {"vulnerabilities": {}, "metadata": {}}),
    ("npm", 7, {"vulnerabilities": {}, "metadata": {}}),
])
def test_an_audit_that_did_not_answer_is_never_clean(world: World, capsys, name: str, exit_code: int, answer) -> None:
    world.exit, world.answer = exit_code, answer
    assert world.check(name) == 2
    assert "::error title=Dependency audit not made::" in capsys.readouterr().out


def test_an_unreachable_release_list_fails(world: World, capsys) -> None:
    world.composer("<=5.16.0", [])
    del world.releases["vendor/library"]
    assert world.check("composer") == 2
    assert "repo.packagist.org could not be reached" in capsys.readouterr().out


def test_a_missing_package_manager_and_an_unreadable_range_fail(world: World, monkeypatch) -> None:
    world.composer("something new", ["v4.33.0"])
    assert world.check("composer") == 2

    def missing(*_args, **_options):
        raise FileNotFoundError("composer")

    monkeypatch.setattr(subprocess, "run", missing)
    assert world.check("composer") == 2


def test_abandoned_and_filtered_packages_fail_as_before(world: World) -> None:
    world.exit, world.answer = 1, {"advisories": [], "abandoned": {"vendor/library": "vendor/other"}, "filter": []}
    assert world.check("composer") == 1
    (world.root / "core/composer.json").write_text('{"config": {"audit": {"abandoned": "report"}}}')
    world.exit = 0
    assert world.check("composer") == 0
    world.exit, world.answer = 1, {"advisories": [], "abandoned": [], "filter": {"vendor/library": [{}]}}
    assert world.check("composer") == 1


def test_advisory_text_cannot_start_another_workflow_command(world: World, capsys) -> None:
    world.composer("<=4.32.0", ["v4.32.0"])
    world.answer["advisories"]["vendor/library"][0]["link"] = "x\n::stop-commands::t"
    assert world.check("composer") == 0
    assert "\n::stop-commands::" not in capsys.readouterr().out.split("### Dependency audit")[0]


@pytest.mark.parametrize(("releases", "current_fixable"), [(["v4.32.1"], True), (["v5.16.2"], False), ([], False)])
def test_ci_and_the_planner_agree_on_whether_a_range_has_a_fix(world: World, releases: list[str], current_fixable: bool) -> None:
    """Both read releases_without(), also for a range that ends in "<=" and names no fixed version."""
    world.composer("<=4.32.0" if releases != ["v5.16.2"] else "<=5.16.0", releases)
    world.advisories = world.answer["advisories"]
    [advisory] = sources.Packagist().advisories("composer", {"vendor/library": "v4.32.0"})
    assert any(sources.major(v) == "4" for v in advisory.fixed) is current_fixable
    assert world.check("composer") == (1 if current_fixable else 0)


def test_a_security_patch_revision_reports_and_passes_but_an_audit_that_did_not_run_still_fails(world: World, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CDNF_SECURITY_REPORT_ONLY", "1")
    world.npm(True, "critical")
    assert world.check("docs") == 0
    out = capsys.readouterr().out
    assert "::warning title=Dependency advisory::axios" in out and "::error" not in out
    world.exit, world.answer = 1, "npm error audit endpoint returned an error"
    assert world.check("docs") == 2


def test_ci_reports_without_failing_only_on_patch_branches_and_patch_tags() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "CDNF_SECURITY_REPORT_ONLY: >-" in workflow
    assert "startsWith(github.ref, 'refs/heads/autopatch/')" in workflow and "!endsWith(github.ref, '.0')" in workflow
