from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdnfoundry_fleet import patch_policy as policy  # noqa: E402
from release_fixtures import git, signed_repo  # noqa: E402

A, B, C = "sha256:" + "a" * 64, "sha256:" + "b" * 64, "sha256:" + "c" * 64


def composer(packages: dict[str, tuple[str, dict[str, str]]], content_hash: str = "abc") -> str:
    return json.dumps({"content-hash": content_hash, "packages": [
        {"name": name, "version": version, "require": requires} for name, (version, requires) in sorted(packages.items())],
        "packages-dev": [], "plugin-api-version": "2.6.0"}, indent=4)


def npm(packages: dict[str, tuple[str, dict[str, str], bool]]) -> str:
    return json.dumps({"name": "core", "lockfileVersion": 3, "requires": True, "packages": {
        "": {"dependencies": {"axios": "^1.0.0"}},
        **{f"node_modules/{name}": {"version": version, "dependencies": deps, **({"dev": True} if dev else {})}
           for name, (version, deps, dev) in packages.items()}}}, indent=2)


GO_MOD = """module example.test/edge-agent

go 1.26

require (
\tgolang.org/x/net {net}
\tgithub.com/example/direct v1.0.0
\tgolang.org/x/text {text} // indirect
)
"""

COMPOSE = """services:
  database:
    image: postgres:18.6-alpine3.24@{digest}
    restart: unless-stopped
  web:
    image: ${{CDNF_WEB_IMAGE:?set it}}
"""

DOCKERFILE = """FROM golang:1.26.12-alpine@{go} AS build
RUN go build ./...
FROM alpine:3.24@{alpine}
COPY --from=build /out /usr/local/bin/agent
"""

INDEX = """# Release notes

| Release | Date | Summary |
| --- | --- | --- |
{rows}| [v9.12.40](v9.12.40.md) | 2026-12-01 | Base. |
"""


@pytest.fixture()
def repo(tmp_path: Path):
    repo = signed_repo(tmp_path)
    repo.write("core/composer.lock", composer({"vendor/library": ("1.0.0", {"vendor/helper": "^1.0"}), "vendor/helper": ("1.0.0", {}),
                                               "vendor/other": ("2.0.0", {})}))
    repo.write("core/package-lock.json", npm({"axios": ("1.0.0", {"follow-redirects": "^1.0"}, False), "follow-redirects": ("1.0.0", {}, False),
                                               "vite": ("7.0.0", {}, True), "lodash": ("4.0.0", {}, False)}))
    repo.write("edge-agent/go.mod", GO_MOD.format(net="v0.30.0", text="v0.20.0"))
    repo.write("edge-agent/go.sum", "golang.org/x/net v0.30.0 h1:net30=\ngolang.org/x/text v0.20.0 h1:text20=\ngithub.com/example/direct v1.0.0 h1:direct=\n")
    repo.write("compose.prod.yml", COMPOSE.format(digest=A))
    repo.write("edge-agent/Dockerfile", DOCKERFILE.format(go=A, alpine=A))
    repo.write("core/app/Kernel.php", "<?php\n")
    repo.write("docs/operations/releases/index.md", INDEX.format(rows=""))
    repo.notes("v9.12.40")
    repo.commit("base")
    repo.tag("v9.12.40")
    return repo


def patch(repo, fixes, **files: str) -> policy.PatchReport:
    repo.notes("v9.12.41", base="v9.12.40", fixes=fixes)
    repo.write("docs/operations/releases/index.md", INDEX.format(rows="| [v9.12.41](v9.12.41.md) | 2026-12-14 | Security patch. |\n"))
    for path, text in files.items():
        repo.write(path.replace("__", "/").replace("_dot_", ".").replace("_dash_", "-"), text)
    head = repo.commit("candidate")
    return policy.check(repo.path, "v9.12.40", head, "v9.12.41")


def fix(ecosystem: str, package: str) -> dict[str, str]:
    return {"id": "GHSA-1111-2222-3333", "ecosystem": ecosystem, "package": package, "from": "1", "to": "2"}


def test_a_named_composer_package_and_the_dependency_it_moves_are_accepted(repo) -> None:
    report = patch(repo, [fix("composer", "vendor/library")], core__composer_dot_lock=composer(
        {"vendor/library": ("1.0.1", {"vendor/helper": "^1.0"}), "vendor/helper": ("1.0.2", {}), "vendor/other": ("2.0.0", {})}))
    assert report.ok, report.violations
    assert report.moved["core/composer.lock"] == {"vendor/library": ("1.0.0", "1.0.1"), "vendor/helper": ("1.0.0", "1.0.2")}


def test_broad_composer_churn_and_a_changed_composer_json_are_refused(repo) -> None:
    report = patch(repo, [fix("composer", "vendor/library")], core__composer_dot_lock=composer(
        {"vendor/library": ("1.0.1", {"vendor/helper": "^1.0"}), "vendor/helper": ("1.0.0", {}), "vendor/other": ("2.1.0", {})}, content_hash="changed"))
    assert any("vendor/other moved" in v for v in report.violations)
    assert any("composer.json changed" in v for v in report.violations)


def test_a_lockfile_moved_for_no_named_package_is_refused(repo) -> None:
    report = patch(repo, [fix("npm", "axios")], core__composer_dot_lock=composer(
        {"vendor/library": ("1.0.0", {"vendor/helper": "^1.0"}), "vendor/helper": ("1.0.1", {}), "vendor/other": ("2.0.0", {})}))
    assert any("no recorded advisory names a package of this file" in v for v in report.violations)


def test_npm_moves_only_shipped_named_packages(repo) -> None:
    report = patch(repo, [fix("npm", "axios")], **{"core__package-lock_dot_json": npm(
        {"axios": ("1.0.1", {"follow-redirects": "^1.0"}, False), "follow-redirects": ("1.0.1", {}, False), "vite": ("7.0.0", {}, True), "lodash": ("4.0.0", {}, False)})})
    assert report.ok, report.violations
    git(repo.path, "reset", "-q", "--hard", "v9.12.40")
    report = patch(repo, [fix("npm", "vite")], **{"core__package-lock_dot_json": npm(
        {"axios": ("1.0.0", {"follow-redirects": "^1.0"}, False), "follow-redirects": ("1.0.0", {}, False), "vite": ("7.0.1", {}, True), "lodash": ("4.0.1", {}, False)})})
    assert any("vite is a development dependency" in v for v in report.violations)
    assert any("lodash moved" in v for v in report.violations)


def test_go_moves_the_named_module_and_indirect_modules_only(repo) -> None:
    report = patch(repo, [fix("go", "golang.org/x/net")],
                   edge_dash_agent__go_dot_mod=GO_MOD.format(net="v0.33.0", text="v0.21.0"),
                   edge_dash_agent__go_dot_sum="golang.org/x/net v0.33.0 h1:net33=\ngolang.org/x/text v0.21.0 h1:text21=\ngithub.com/example/direct v1.0.0 h1:direct=\n")
    assert report.ok, report.violations
    git(repo.path, "reset", "-q", "--hard", "v9.12.40")
    report = patch(repo, [fix("go", "golang.org/x/net")],
                   edge_dash_agent__go_dot_mod=GO_MOD.format(net="v0.33.0", text="v0.20.0").replace("direct v1.0.0", "direct v1.1.0"),
                   edge_dash_agent__go_dot_sum="golang.org/x/net v0.33.0 h1:net33=\ngolang.org/x/text v0.20.0 h1:text20=\ngithub.com/example/direct v1.0.0 h1:direct=\n"
                                              "github.com/example/sneaky v1.0.0 h1:x=\n")
    assert any("direct requirement that no recorded advisory names" in v for v in report.violations)
    assert any("sneaky changed" in v for v in report.violations)


def test_go_directive_changes_are_refused(repo) -> None:
    report = patch(repo, [fix("go", "golang.org/x/net")], edge_dash_agent__go_dot_mod=GO_MOD.format(net="v0.33.0", text="v0.20.0").replace("go 1.26", "go 1.27"))
    assert any("more than its require lines" in v for v in report.violations)


def test_image_patch_and_digest_moves_within_the_tag_line_are_accepted(repo) -> None:
    report = patch(repo, [fix("image", "postgres"), fix("image", "golang"), fix("image", "alpine")],
                   compose_dot_prod_dot_yml=COMPOSE.format(digest=B).replace("18.6-alpine3.24", "18.7-alpine3.24"),
                   edge_dash_agent__Dockerfile=DOCKERFILE.format(go=B, alpine=C).replace("1.26.12", "1.26.13"))
    assert report.ok, report.violations
    assert len(report.images) == 3


@pytest.mark.parametrize(("old", "new", "reason"), [
    (f"postgres:18.6-alpine3.24@{A}", f"postgres:19.0-alpine3.24@{B}", "only the last version number"),
    (f"postgres:18.6-alpine3.24@{A}", f"postgres:18.7-alpine3.25@{B}", "tag line"),
    (f"postgres:18.6-alpine3.24@{A}", f"evil/postgres:18.6-alpine3.24@{B}", "another repository"),
    (f"postgres:18.6-alpine3.24@{A}", "postgres:18.7-alpine3.24", "not pinned by digest"),
    (f"postgres:18.6-alpine3.24@{A}", f"postgres:18.5-alpine3.24@{B}", "backwards"),
    (f"alpine:3.22@{A}", f"alpine:3.23@{B}", "minor line"),
    (f"php:8.5-fpm-alpine@{A}", f"php:8.6-fpm-alpine@{B}", "minor line"),
    (f"node:26-alpine@{A}", f"node:27-alpine@{B}", "only the last version number"),
    (f"prom/prometheus:v3.13.3@{A}", f"prom/prometheus:v3.14.0@{B}", "only the last version number"),
    (f"prom/prometheus:v3.13.3@{A}", f"prom/prometheus:3.13.7@{B}", "tag line"),
    (f"clickhouse/clickhouse-server:26.8.7.19-alpine@{A}", f"clickhouse/clickhouse-server:26.9.1.1-alpine@{B}", "only the last version number"),
    (f"clickhouse/clickhouse-server:26.8.83.3-alpine@{A}", f"clickhouse/clickhouse-server:26.8.7.19-alpine@{B}", "backwards"),
    (f"openresty/openresty:1.31.1.1-2-alpine@{A}", f"openresty/openresty:1.31.9.1-2-alpine@{B}", "only the last version number"),
])
def test_image_moves_outside_the_tag_line_are_refused(old: str, new: str, reason: str) -> None:
    assert reason in (policy.image_move_allowed(old, new) or "")


def test_digest_only_and_patch_moves_are_allowed() -> None:
    assert policy.image_move_allowed(f"alpine:3.22@{A}", f"alpine:3.22@{B}") is None
    assert policy.image_move_allowed(f"openresty/openresty:1.31.1.1-2-alpine@{A}", f"openresty/openresty:1.31.1.2-2-alpine@{B}") is None
    assert policy.image_move_allowed(f"clickhouse/clickhouse-server:26.8.7.19-alpine@{A}", f"clickhouse/clickhouse-server:26.8.7.20-alpine@{B}") is None
    assert policy.image_move_allowed(f"clickhouse/clickhouse-server:26.8.7.19-alpine@{A}", f"clickhouse/clickhouse-server:26.8.83.3-alpine@{B}") is None
    assert policy.image_move_allowed(f"prom/prometheus:v3.13.3@{A}", f"prom/prometheus:v3.13.7@{B}") is None
    assert policy.image_move_allowed(f"quay.io/coreos/etcd:v3.6.11@{A}", f"quay.io/coreos/etcd:v3.6.18@{B}") is None


def test_an_unnamed_image_or_any_other_compose_change_is_refused(repo) -> None:
    report = patch(repo, [fix("image", "golang")], compose_dot_prod_dot_yml=COMPOSE.format(digest=B).replace("unless-stopped", "always"))
    assert any("not an image reference" in v for v in report.violations)
    assert any("postgres moved, but no recorded advisory names it" in v for v in report.violations)
    assert any("changed more than image references" in v for v in report.violations)


def test_project_image_variables_cannot_be_rewritten(repo) -> None:
    report = patch(repo, [fix("image", "postgres")], compose_dot_prod_dot_yml=COMPOSE.format(digest=A).replace("${CDNF_WEB_IMAGE:?set it}", f"evil/web@{B}"))
    assert any("not an image reference" in v for v in report.violations)


def test_application_code_workflows_and_extra_files_are_refused(repo) -> None:
    report = patch(repo, [fix("composer", "vendor/library")], core__app__Kernel_dot_php="<?php // changed\n",
                   _dot_github__workflows__x_dot_yml="on: push\n", core__database__migrations__x_dot_php="<?php\n")
    text = "\n".join(report.violations)
    assert "core/app/Kernel.php may not change" in text
    assert ".github/workflows/x.yml may not change" in text and "migrations/x.php may not change" in text


def test_the_release_notes_and_index_must_match_the_tag(repo) -> None:
    repo.notes("v9.12.41", base="v9.12.39", fixes=[fix("composer", "vendor/library")])
    repo.write("docs/operations/releases/index.md", INDEX.format(rows="| [v9.12.41](v9.12.41.md) | 2026-12-14 | x |\n| [v9.12.42](v9.12.42.md) | x | y |\n"))
    head = repo.commit("candidate")
    report = policy.check(repo.path, "v9.12.40", head, "v9.12.41")
    text = "\n".join(report.violations)
    assert "may only gain the row of v9.12.41" in text and "name v9.12.39 as the base" in text


def test_a_project_image_rebuild_needs_only_the_release_notes(repo) -> None:
    rebuild = {"id": "CVE-2026-9", "ecosystem": "rebuild", "package": "ghcr.io/cdnfoundry/cdnfoundry-core",
               "from": "ghcr.io/cdnfoundry/cdnfoundry-core@sha256:" + "a" * 64, "to": "busybox 1.37.0-r33"}
    report = patch(repo, [rebuild])
    assert report.ok, report.violations
    unknown = patch(repo, [{**rebuild, "ecosystem": "apk"}])
    assert any("known ecosystem" in v for v in unknown.violations)


def test_a_candidate_without_a_patch_record_is_refused(repo) -> None:
    repo.notes("v9.12.41")
    head = repo.commit("not a patch")
    assert policy.check(repo.path, "v9.12.40", head, "v9.12.41").violations == ["docs/operations/releases/v9.12.41.md does not record a security patch"]


def test_the_ci_wrapper_reports_and_exits_nonzero(repo, tmp_path: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ci"))
    import security_patch_policy as wrapper

    patch(repo, [fix("composer", "vendor/library")], core__app__Kernel_dot_php="<?php // changed\n")
    out = tmp_path / "report.json"
    assert wrapper.main(["--repo", str(repo.path), "--base", "v9.12.40", "--head", "HEAD", "--tag", "v9.12.41", "--json", str(out)]) == 1
    assert json.loads(out.read_text())["ok"] is False


DEV_COMPOSE = """services:
  database:
    image: postgres:18.6-alpine3.24@{digest}
    restart: {restart}
"""
E2E = 'IMAGE = "postgres:18.6-alpine3.24@{digest}"\nTIMEOUT = {timeout}\n'


def test_the_development_stack_and_e2e_scripts_follow_the_production_image_move(repo) -> None:
    repo.write("compose.dev.yml", DEV_COMPOSE.format(digest=A, restart="no"))
    repo.write("tests/e2e/dns_check.py", E2E.format(digest=A, timeout=5))
    repo.commit("mirrors")
    git(repo.path, "tag", "-d", "v9.12.40")
    repo.tag("v9.12.40")
    moved = COMPOSE.format(digest=B).replace("18.6-alpine3.24", "18.7-alpine3.24")
    report = patch(repo, [fix("image", "postgres")], compose_dot_prod_dot_yml=moved,
                   compose_dot_dev_dot_yml=DEV_COMPOSE.format(digest=B, restart="no").replace("18.6", "18.7"),
                   tests__e2e__dns_check_dot_py=E2E.format(digest=B, timeout=5).replace("18.6", "18.7"))
    assert report.ok, report.violations


def test_a_mirror_change_beyond_the_production_image_move_is_refused(repo) -> None:
    repo.write("compose.dev.yml", DEV_COMPOSE.format(digest=A, restart="no"))
    repo.write("tests/e2e/dns_check.py", E2E.format(digest=A, timeout=5))
    repo.commit("mirrors")
    git(repo.path, "tag", "-d", "v9.12.40")
    repo.tag("v9.12.40")
    report = patch(repo, [fix("image", "postgres")], compose_dot_prod_dot_yml=COMPOSE.format(digest=A),
                   compose_dot_dev_dot_yml=DEV_COMPOSE.format(digest=B, restart="always"),
                   tests__e2e__dns_check_dot_py=E2E.format(digest=A, timeout=500))
    text = "\n".join(report.violations)
    assert "compose.dev.yml:3 changed more than the image moves" in text
    assert "compose.dev.yml:4 changed more than the image moves" in text
    assert "tests/e2e/dns_check.py:2 changed more than the image moves" in text
