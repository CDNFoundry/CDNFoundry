#!/usr/bin/env python3
"""Daily security patches for the latest CDNFoundry release.

Subcommands, each run by `.github/workflows/security-patches.yml` or `security-release.yml` from the default branch:

  plan       resolve the latest release, plan its security branch, detect qualifying fixes; write plan.json
  prepare    build the candidate commit for plan.json in a scratch worktree and check it; write a git bundle
  publish    decide whether a qualified candidate may be tagged (increment of the release workflow)
  forward    build the same fixes on dev and describe the pull request
  status     write status.json for the autopatch/status branch and check its schema

Nothing here pushes, tags, or calls a write API. The workflows do that with their own tokens after these checks pass,
so a run with `--dry-run`, or against `--fixture`, changes no remote state.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdnfoundry_fleet import patch_policy, release_trust as trust  # noqa: E402
import security_patch_sources as sources  # noqa: E402

REPOSITORY = trust.REPOSITORY
STATUS_SCHEMA = 1
EXCEPTIONS_PATH = "security/patch-exceptions.yaml"
EXCEPTION_MAX_DAYS = 90
LOCK_SOURCES = {"composer": "core/composer.lock", "npm": "core/package-lock.json"}
GO_MODULES = ("edge-agent/go.mod", "edge-gateway/go.mod")
DOCKERFILES = ("core/Dockerfile", "docker/mmdb-updater/Dockerfile", "docker/lightning-stream/Dockerfile", "docker/control-db/Dockerfile", "docker/nginx/Dockerfile.production", "docker/openresty/Dockerfile",
               "edge-agent/Dockerfile", "edge-gateway/Dockerfile")
COMPOSE = "compose.prod.yml"


class Blocked(Exception):
    """The run cannot go on for a reason operators and the owner must see; nothing is published."""


def git(repo: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    import os

    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False, env={**os.environ, **(env or {})})
    if check and result.returncode != 0:
        raise Blocked(f"git {' '.join(args)}: {(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout.strip()


def show(repo: Path, ref: str, path: str) -> str | None:
    result = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:{path}"], capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else None


def series_of(tag: str) -> str:
    version = trust.stable_version(tag)
    assert version is not None
    return f"{version[0]}.{version[1]}"


def next_patch(tag: str, tags: list[str]) -> str:
    version = trust.stable_version(tag)
    assert version is not None
    taken = [v[2] for t in tags if (v := trust.stable_version(t)) and v[:2] == version[:2]]
    return f"v{version[0]}.{version[1]}.{max([version[2], *taken]) + 1}"


# -- the world the run reads -----------------------------------------------------------------------------------------------

class World:
    """Live sources: GitHub, OSV, Packagist, registries, Trivy, and the cosign check Fleet also uses."""

    def __init__(self, token: str | None = None) -> None:
        self.github = sources.GitHub(REPOSITORY, token)
        self.registry, self.trivy = sources.Registry(), sources.Trivy()
        self.feeds = {"GitHub Advisory Database": self.github, "OSV": sources.Osv(), "Packagist": sources.Packagist()}

    def release(self, tag: str) -> dict[str, Any] | None:
        return self.github.release(tag)

    def asset(self, url: str) -> bytes:
        return self.github.asset(url)

    def tag_verification(self, tag: str) -> tuple[str, bool, str]:
        return self.github.tag_verification(tag)

    def verify_bundle(self, manifest: bytes, bundle: bytes, tag: str) -> None:
        trust.verify_bundle(manifest, bundle, tag)

    def image_exists(self, reference: str) -> bool:
        return self.registry.digest(reference) == reference.partition("@")[2]

    def advisories(self, source: str, ecosystem: str, packages: dict[str, str]) -> list[sources.Advisory]:
        return self.feeds[source].advisories(ecosystem, packages)

    def scan(self, reference: str) -> list[dict[str, Any]]:
        return self.trivy.scan(reference)

    def tags(self, reference: str) -> list[str]:
        return self.registry.tags(reference)

    def digest(self, reference: str) -> str | None:
        return self.registry.digest(reference)

    def ci_succeeded(self, sha: str) -> bool:
        runs = self.github.get(f"/repos/{REPOSITORY}/actions/runs?head_sha={sha}&event=push&per_page=20").get("workflow_runs") or []
        return any(r.get("name") == "CI" and r.get("conclusion") == "success" for r in runs)


class FixtureWorld:
    """Reads every answer from one JSON file, for tests and the local dry run. Nothing leaves the machine."""

    def __init__(self, path: Path) -> None:
        self.data = json.loads(path.read_text(encoding="utf-8"))

    def release(self, tag: str) -> dict[str, Any] | None:
        return self.data.get("releases", {}).get(tag)

    def asset(self, url: str) -> bytes:
        value = self.data["assets"][url]
        return (json.dumps(value) if not isinstance(value, str) else value).encode()

    def tag_verification(self, tag: str) -> tuple[str, bool, str]:
        kind, verified, reason = self.data.get("tags", {}).get(tag, ["tag", True, "valid"])
        return kind, verified, reason

    def verify_bundle(self, _manifest: bytes, _bundle: bytes, tag: str) -> None:
        if tag in self.data.get("bad_bundles", []):
            raise trust.ValidationError(f"The CI signature of the {tag} release manifest does not verify")

    def image_exists(self, reference: str) -> bool:
        return reference not in self.data.get("unpublished_images", [])

    def advisories(self, source: str, ecosystem: str, packages: dict[str, str]) -> list[sources.Advisory]:
        if source in self.data.get("unreachable", []):
            raise sources.SourceUnavailable(f"{source} could not be reached")
        found = []
        for item in self.data.get("advisories", {}).get(source, []):
            if item["ecosystem"] == ecosystem and item["package"] in packages:
                found.append(sources.Advisory(item["id"], ecosystem, item["package"], item["severity"], item.get("fixed", []), item.get("url", ""),
                                              item.get("aliases", []), {source}))
        return found

    def scan(self, reference: str) -> list[dict[str, Any]]:
        if "Trivy" in self.data.get("unreachable", []):
            raise sources.SourceUnavailable("Trivy could not scan")
        return self.data.get("scans", {}).get(reference, [])

    def tags(self, reference: str) -> list[str]:
        return self.data.get("registry_tags", {}).get(sources.split_image(reference)[1], [])

    def digest(self, reference: str) -> str | None:
        host, path, tag, digest = sources.split_image(reference)
        return digest or self.data.get("registry_digests", {}).get(f"{path}:{tag}")

    def ci_succeeded(self, sha: str) -> bool:
        return sha not in self.data.get("ci_failed", [])


# -- the latest release (decision 1) ------------------------------------------------------------------------------------------

@dataclass
class Latest:
    tag: str
    commit: str
    signer: str
    images: list[str]
    kind: str = "release"


def stable_tags(repo: Path) -> list[str]:
    tags = [t for t in git(repo, "tag", "--list", "v*").split() if trust.stable_version(t)]
    return sorted(tags, key=lambda t: trust.stable_version(t), reverse=True)  # type: ignore[arg-type, return-value]


def resolve_latest(repo: Path, world: Any, signers_file: Path) -> Latest:
    """The highest stable tag, which must pass every check; it never falls back to an older release."""
    tags = stable_tags(repo)
    if not tags:
        raise Blocked("There is no stable release tag")
    tag = tags[0]
    release = world.release(tag)
    if release is None:
        raise Blocked(f"{tag} is the highest stable tag but has no GitHub release yet")
    if release.get("draft") or release.get("prerelease"):
        raise Blocked(f"{tag} is the highest stable tag but its GitHub release is a draft or a prerelease")
    kind, verified, reason = world.tag_verification(tag)
    if kind != "tag" or not verified:
        raise Blocked(f"{tag} is not a signed annotated tag that GitHub verifies ({reason})")
    try:
        signer = trust.tag_signer(repo, tag, signers_file)
        if signer is None:
            raise Blocked(f"{tag} is not signed")
        record = trust.security_patch_record(repo, tag)
        release_kind = trust.check_signer_kind(tag, signer, record)
    except trust.ValidationError as exc:
        raise Blocked(str(exc)) from exc
    assets = {a.get("name"): a.get("url") for a in release.get("assets") or [] if isinstance(a, dict)}
    missing = [name for name in (trust.MANIFEST_ASSET, trust.BUNDLE_ASSET) if name not in assets]
    if missing:
        raise Blocked(f"The {tag} release lacks {', '.join(missing)}")
    manifest = world.asset(assets[trust.MANIFEST_ASSET])
    commit = git(repo, "rev-parse", f"refs/tags/{tag}^{{commit}}")
    try:
        world.verify_bundle(manifest, world.asset(assets[trust.BUNDLE_ASSET]), tag)
        document = json.loads(manifest)
        if document.get("source_commit") != commit or document.get("release_version") != tag:
            raise Blocked(f"The {tag} release manifest does not describe the tagged commit")
        images = sorted(trust.ci_images(document, tag).values())
    except (trust.ValidationError, ValueError) as exc:
        raise Blocked(str(exc)) from exc
    absent = [image for image in images if not world.image_exists(image)]
    if absent:
        raise Blocked(f"The {tag} release manifest names images that are not published: {', '.join(absent)}")
    return Latest(tag, commit, signer, images, release_kind)


# -- the security branch ------------------------------------------------------------------------------------------------------------

# Every branch the automatic security patches own starts with autopatch/: the series branches autopatch/X.Y, the forward
# branches autopatch/forward/vX.Y.Z-YYYYMMDD, and the status feed autopatch/status.
SERIES_PREFIX = "autopatch/"
SERIES_BRANCH = re.compile(r"autopatch/\d+\.\d+")


def series_branch(series: str) -> str:
    return f"{SERIES_PREFIX}{series}"


def branch_head(repo: Path, remote: str, branch: str) -> str | None:
    out = git(repo, "rev-parse", "--verify", "--quiet", f"{remote}/{branch}", check=False)
    return out or None


def ancestor(repo: Path, commit: str, ref: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, ref], check=False).returncode == 0


def patch_tags_on(repo: Path, head: str, series: str) -> list[str]:
    """Security patch tags of a series whose commits are on the branch head."""
    return [t for t in stable_tags(repo) if series_of(t) == series and trust.security_patch_record(repo, t) is not None
            and ancestor(repo, git(repo, "rev-parse", f"refs/tags/{t}^{{commit}}"), head)]


def fix_present(repo: Path, ref: str, fix: dict[str, Any]) -> tuple[bool, str]:
    """Whether `ref` already carries a fix: the package at its fixed version or higher, or the image at the patched reference or later."""
    ecosystem, package, wanted = fix.get("ecosystem"), str(fix.get("package")), str(fix.get("to", ""))
    have = inventory(repo, ref)
    if ecosystem in ("composer", "npm", "go"):
        version = audited(have, ecosystem).get(package if ecosystem != "composer" else package.lower())
        if version is None:
            return True, f"{package} is no longer used"
        ok = sources.version_key(version) >= sources.version_key(wanted)
        return ok, f"{package} {version}"
    if ecosystem == "image":
        refs = [r for r in have["images"] if (patch_policy.image_parts(r) or ("",))[0] == package]
        if not refs:
            return True, f"{package} is no longer used"
        source = str(fix.get("from", ""))
        for found in refs:
            if found == wanted:
                continue
            # A digest-only move keeps the tag, so the tag cannot say which digest is later: the release's old digest still needs the fix.
            if found != source and patch_policy.image_move_allowed(wanted, found) is None:
                continue
            return False, found
        return True, refs[0]
    return True, "rebuilt from the same sources"


def enrollment(repo: Path, latest: Latest, remote: str = "origin") -> dict[str, Any]:
    """What the security branch of the latest series needs: create, advance, nothing, or blocked. Older series are superseded."""
    series = series_of(latest.tag)
    branch = series_branch(series)
    head = branch_head(repo, remote, branch)
    branches = [b.strip().removeprefix(f"{remote}/") for b in git(repo, "branch", "-r", "--list", f"{remote}/{SERIES_PREFIX}*").splitlines()]
    superseded = sorted(b for b in branches if b != branch and SERIES_BRANCH.fullmatch(b))
    plan: dict[str, Any] = {"series": series, "branch": branch, "base": latest.tag, "superseded": superseded}
    if head is None:
        return {**plan, "action": "create", "detail": f"create {branch} from tag {latest.tag}"}
    if ancestor(repo, latest.commit, head):
        return {**plan, "action": "none", "detail": f"{branch} already holds {latest.tag}"}
    # A newer normal release of the same series moved past the branch: every patch released from it must already be in it.
    conflicts = []
    for tag in patch_tags_on(repo, head, series):
        for fix in (trust.security_patch_record(repo, tag) or {}).get("fixes", []):
            present, evidence = fix_present(repo, f"refs/tags/{latest.tag}", fix)
            if not present:
                conflicts.append(f"{tag} fixed {fix.get('id')} in {fix.get('package')} ({fix.get('to')}), but {latest.tag} has {evidence}")
    if conflicts:
        return {**plan, "action": "blocked", "detail": f"{latest.tag} lacks fixes released from {branch}: " + "; ".join(conflicts)}
    return {**plan, "action": "advance", "detail": f"advance {branch} to tag {latest.tag}", "from": head}


# -- what the release ships -------------------------------------------------------------------------------------------------------

def inventory(repo: Path, ref: str, project_images: list[str] | None = None) -> dict[str, Any]:
    """Shipped packages, the Composer development packages CI audits with them, and every pinned image of a revision."""
    out: dict[str, Any] = {"composer": {}, "composer_dev": {}, "npm": {}, "go": {}, "images": []}
    composer = show(repo, ref, LOCK_SOURCES["composer"])
    if composer:
        lock = json.loads(composer)
        for key, section in (("composer", "packages"), ("composer_dev", "packages-dev")):
            for package in lock.get(section) or []:
                out[key][str(package["name"]).lower()] = str(package["version"])
    npm = show(repo, ref, LOCK_SOURCES["npm"])
    if npm:
        for path, entry in (json.loads(npm).get("packages") or {}).items():
            if path and not entry.get("dev") and entry.get("version"):
                out["npm"][patch_policy.npm_name(path)] = str(entry["version"])
    for path in GO_MODULES:
        text = show(repo, ref, path)
        if text:
            for module, (version, _indirect) in patch_policy.go_requires(text)[0].items():
                out["go"][module] = version
    images: set[str] = set()
    compose = show(repo, ref, COMPOSE)
    for line in (compose or "").splitlines():
        found = re.match(r"^\s*image:\s*([^\s$]+@sha256:[0-9a-f]{64})\s*$", line)
        if found:
            images.add(found.group(1))
    for path in DOCKERFILES:
        for line in (show(repo, ref, path) or "").splitlines():
            found = patch_policy.FROM_LINE.match(line)
            if found and "@sha256:" in found.group("image") and "$" not in found.group("image"):
                images.add(found.group("image"))
    out["images"] = sorted(images)
    out["project_images"] = sorted(project_images or [])
    return out


def audited(have: dict[str, Any], ecosystem: str) -> dict[str, str]:
    """The packages the CI audit of an ecosystem covers: `composer audit --locked` also reads the development packages."""
    return {**have.get("composer_dev", {}), **have["composer"]} if ecosystem == "composer" else have[ecosystem]


# -- detection ----------------------------------------------------------------------------------------------------------------------

# What the dependency audits of ci.yml refuse when a release without the advisory can be installed, by the feed they read:
# Composer from any severity, npm from moderate up (scripts/ci/dependency_audit.py). A candidate that leaves such a fix out
# cannot pass CI. An advisory without one only warns there, so it never holds a patch back.
# Keep this in step with that script; a test compares them.
CI_AUDITS = {"composer": ("Packagist", "UNKNOWN"), "npm": ("GitHub Advisory Database", "MEDIUM")}


@dataclass
class Detection:
    fixes: list[dict[str, Any]] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)
    excepted: list[dict[str, Any]] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=dict)
    # Fixes that start no patch, but that a patch must carry to pass the audits of CI.
    companions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return all(state == "answered" for state in self.sources.values())


def load_exceptions(text: str | None, today: dt.date) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Time-limited, evidence-backed exceptions for High or Critical findings without a fix. Expired or vague ones do not count."""
    active: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for entry in (yaml.safe_load(text or "") or {}).get("exceptions") or []:
        ident = str(entry.get("id", ""))
        try:
            expires = dt.date.fromisoformat(str(entry.get("expires")))
        except ValueError:
            problems.append(f"{ident or 'an exception'} has no valid expiry date")
            continue
        if not entry.get("evidence") or not entry.get("approved_by"):
            problems.append(f"{ident} lacks evidence or an approver")
        elif expires < today:
            problems.append(f"{ident} expired on {expires}")
        elif (expires - today).days > EXCEPTION_MAX_DAYS:
            problems.append(f"{ident} runs past the {EXCEPTION_MAX_DAYS}-day limit")
        else:
            active[ident] = {"id": ident, "expires": str(expires), "evidence": str(entry["evidence"])[:500], "approved_by": str(entry["approved_by"])[:100]}
    return active, problems


def dependency_fixes(have: dict[str, Any], world: Any, minimum: str, detection: Detection, exceptions: dict[str, dict[str, Any]]) -> None:
    """Advisories from every source, grouped by package and by shared ids or aliases. When sources disagree on the first
    fixed version, the later one wins, so a candidate never stops short of what any source calls fixed."""
    groups: list[list[sources.Advisory]] = []
    for source in ("GitHub Advisory Database", "OSV", "Packagist"):
        state = "answered"
        for ecosystem in ("composer", "npm", "go"):
            if not audited(have, ecosystem):
                continue
            try:
                found = world.advisories(source, ecosystem, audited(have, ecosystem))
            except sources.UNREADABLE as exc:
                state = f"unavailable: {exc}"
                continue
            for advisory in found:
                names = {advisory.id, *advisory.aliases}
                group = next((g for g in groups if (g[0].ecosystem, g[0].package) == (ecosystem, advisory.package)
                              and names & {n for a in g for n in (a.id, *a.aliases)}), None)
                if group is None:
                    groups.append([advisory])
                else:
                    group.append(advisory)
        detection.sources[source] = state
    rank = lambda severity: sources.SEVERITIES.index(severity if severity in sources.SEVERITIES else "UNKNOWN")
    wanted: dict[tuple[str, str], str] = {}
    pending: list[tuple[bool, dict[str, Any]]] = []
    for group in groups:
        ecosystem, package = group[0].ecosystem, group[0].package
        ident = next((a.id for a in group if a.id.startswith("GHSA-")), group[0].id)
        severity = max((a.severity for a in group), key=rank)
        # A shipped package at or above the minimum starts a patch. A fix the CI audit insists on must at least go along with one.
        starts = package in have[ecosystem] and sources.severity_at_least(severity, minimum)
        feed, lowest = CI_AUDITS.get(ecosystem, ("", ""))
        audited_by_ci = any(feed in a.sources and sources.severity_at_least(a.severity, lowest) for a in group)
        if not starts and not audited_by_ci:
            continue
        current = audited(have, ecosystem)[package]
        firsts, later_anywhere = [], False
        for advisory in group:
            later = sorted((v for v in advisory.fixed if sources.version_key(v) > sources.version_key(current)), key=sources.version_key)
            later_anywhere |= bool(later)
            same = [v for v in later if sources.major(v) == sources.major(current)]
            if same:
                firsts.append(same[0])
        item = {"id": ident, "ecosystem": ecosystem, "package": package, "from": current, "severity": severity,
                "source": ", ".join(sorted({s for a in group for s in a.sources})), "url": next((a.url for a in group if a.id == ident), group[0].url)}
        if firsts:
            target = max(firsts, key=sources.version_key)
            key = (ecosystem, package)
            wanted[key] = max([target, wanted.get(key, target)], key=sources.version_key)
            pending.append((starts, item))
            continue
        reason = "the fix exists only in a new major version" if later_anywhere else "there is no upstream fix"
        if starts and ident in exceptions:
            detection.excepted.append({**item, "exception": exceptions[ident]})
        elif starts:
            detection.blocked.append({**item, "reason": reason})
    # One package moves once: to the highest version any of its advisories needs.
    for starts, item in sorted(pending, key=lambda i: (i[1]["package"], i[1]["id"])):
        (detection.fixes if starts else detection.companions).append({**item, "to": wanted[(item["ecosystem"], item["package"])]})


def newer_in_line(reference: str, world: Any) -> str | None:
    """The newest image of the same repository and tag line, pinned by digest; None when nothing newer exists."""
    repository, tag, digest = patch_policy.image_parts(reference) or ("", None, None)
    if not tag:
        return None
    best = tag
    for candidate in world.tags(reference):
        if patch_policy.image_move_allowed(f"{repository}:{best}@{digest}", f"{repository}:{candidate}@{digest}") is None and candidate != best:
            best = candidate
    newest = world.digest(f"{repository}:{best}")
    if newest is None or (best == tag and newest == digest):
        return None
    return f"{repository}:{best}@{newest}"


def image_fixes(have: dict[str, Any], world: Any, minimum: str, detection: Detection, exceptions: dict[str, dict[str, Any]]) -> None:
    """Fixes for images: a third-party or base image moved within its tag line, or a rebuild of a project image."""
    try:
        qualifying: dict[str, list[dict[str, Any]]] = {}
        for reference in have["images"] + have.get("project_images", []):
            qualifying[reference] = [f for f in world.scan(reference) if sources.severity_at_least(f["severity"], minimum)]
        resolved: dict[str, tuple[str, str]] = {}
        for reference in have["images"]:
            if not qualifying[reference] and not any(qualifying[p] for p in have.get("project_images", [])):
                continue
            newer = newer_in_line(reference, world)
            if newer is None:
                continue
            remaining = {f["id"] for f in world.scan(newer)}
            for finding in qualifying[reference] + [f for p in have.get("project_images", []) for f in qualifying[p]]:
                if finding["id"] not in remaining and finding["id"] in {f["id"] for f in world.scan(reference)}:
                    resolved.setdefault(finding["id"], (reference, newer))
        detection.sources["Trivy"] = "answered"
    except sources.UNREADABLE as exc:
        detection.sources["Trivy"] = f"unavailable: {exc}"
        return
    seen: set[tuple[str, str]] = set()
    for reference, findings in qualifying.items():
        project = reference in have.get("project_images", [])
        for finding in findings:
            name = (patch_policy.image_parts(reference) or (reference,))[0]
            if (finding["id"], name) in seen:
                continue
            seen.add((finding["id"], name))
            item = {"id": finding["id"], "ecosystem": "image", "severity": finding["severity"], "source": "Trivy", "url": finding["url"],
                    "package": name, "from": reference}
            if finding["id"] in resolved:
                old, new = resolved[finding["id"]]
                detection.fixes.append({**item, "package": (patch_policy.image_parts(old) or (old,))[0], "from": old, "to": new})
            elif project and finding.get("fixed") and finding.get("class") == "os-pkgs":
                detection.fixes.append({**item, "ecosystem": "rebuild", "to": f"{finding['package']} {finding['fixed']}"})
            elif project and finding.get("class") != "os-pkgs":
                continue  # Packages inside project images come from the lockfiles, which are checked above.
            elif finding["id"] in exceptions:
                detection.excepted.append({**item, "exception": exceptions[finding["id"]]})
            else:
                detection.blocked.append({**item, "reason": "no image in the same tag line fixes it" if finding.get("fixed") else "there is no upstream fix"})


class _Scans:
    """Scan each image once per run."""

    def __init__(self, world: Any) -> None:
        self.world, self.done = world, {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self.world, name)

    def scan(self, reference: str) -> list[dict[str, Any]]:
        if reference not in self.done:
            self.done[reference] = self.world.scan(reference)
        return self.done[reference]


def detect(have: dict[str, Any], world: Any, minimum: str, exceptions: dict[str, dict[str, Any]]) -> Detection:
    detection = Detection()
    world = _Scans(world)
    dependency_fixes(have, world, minimum, detection, exceptions)
    image_fixes(have, world, minimum, detection, exceptions)
    # One change per image move: several advisories fixed by the same move stay separate records with the same target.
    if detection.fixes:
        detection.fixes += detection.companions
    # A rebuild cannot be proved before CI has built the images. Claimed beside other fixes it would hold them all back
    # when it does not clear the finding, so it is claimed only when it is the whole patch.
    if any(f["ecosystem"] != "rebuild" for f in detection.fixes):
        detection.blocked += [{**f, "reason": "the rebuilt images may clear it; this patch does not claim it"}
                              for f in detection.fixes if f["ecosystem"] == "rebuild"]
        detection.fixes = [f for f in detection.fixes if f["ecosystem"] != "rebuild"]
    return detection


# -- the candidate --------------------------------------------------------------------------------------------------------------------

class NotInstallable(Exception):
    """The package manager cannot install this fix beside everything else; the patch goes on without it."""


# What the package managers print when a registry is down, and when a version cannot be installed. Anything else is a
# real failure of the run.
NO_ANSWER = re.compile(r"curl error \d+|could not resolve host|failed to download|EAI_AGAIN|ENOTFOUND|ECONNREFUSED|ECONNRESET|ETIMEDOUT|"
                       r"dial tcp|i/o timeout|TLS handshake|\b(429|502|503|504) (Too Many|Bad Gateway|Service|Gateway)", re.IGNORECASE)
CANNOT_INSTALL = re.compile(r"could not be resolved to an installable set|ERESOLVE|ETARGET|No matching version|requires go >= |unknown revision")


class PackageManagers:
    """The smallest lockfile change per fix. Runs package managers with scripts and plugins off, in a job with no token."""

    def run(self, command: list[str], cwd: Path) -> None:
        import os

        # Composer 2.9 and later refuse to resolve a set that holds a package with an open advisory, even one with no fix.
        # The patch is judged by the CI audit of the candidate instead, so that refusal is off here.
        name = " ".join(command[:4])
        try:
            result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False, timeout=1800,
                                    env={**os.environ, "COMPOSER_NO_INTERACTION": "1", "COMPOSER_NO_SECURITY_BLOCKING": "1",
                                         "GOFLAGS": "-mod=mod", "GOTOOLCHAIN": "local"})
        except subprocess.TimeoutExpired as exc:
            raise sources.SourceUnavailable(f"{name} did not finish in time") from exc
        if result.returncode != 0:
            output = (result.stderr + result.stdout).strip()
            if NO_ANSWER.search(output):
                raise sources.SourceUnavailable(f"{name} could not reach its registry: {output[-300:]}")
            if CANNOT_INSTALL.search(output):
                raise NotInstallable(f"{name}: {output[-300:]}")
            raise Blocked(f"{name} failed: {output[-300:]}")

    def composer(self, tree: Path, package: str, _version: str) -> None:
        lock = tree / LOCK_SOURCES["composer"]
        before = lock.read_text(encoding="utf-8")
        self.run(["composer", "update", package, "--with-dependencies", "--no-install", "--no-scripts", "--no-plugins", "--no-progress"], tree / "core")
        lock.write_text(only_moved(before, lock.read_text(encoding="utf-8")), encoding="utf-8")

    def npm(self, tree: Path, package: str, version: str) -> None:
        self.run(["npm", "install", f"{package}@{version}", "--package-lock-only", "--ignore-scripts", "--no-save", "--no-audit", "--no-fund"], tree / "core")

    def go(self, tree: Path, module: str, version: str) -> None:
        for path in GO_MODULES:
            folder = tree / Path(path).parent
            if module in patch_policy.go_requires((folder / "go.mod").read_text())[0]:
                self.run(["go", "get", f"{module}@{version}"], folder)
                self.run(["go", "mod", "tidy"], folder)


def only_moved(before: str, after: str) -> str:
    """A Composer lockfile that differs from `before` only in the packages whose version moved. A newer Composer than the
    one that wrote the file also rewrites its own API version and the metadata of packages that did not move, which the
    patch content rule refuses, in this repository and in every Fleet that checks the patch."""
    old, new = json.loads(before), json.loads(after)
    for section in ("packages", "packages-dev"):
        kept = {p["name"]: p for p in old.get(section) or []}
        if section in new:
            new[section] = [kept[p["name"]] if kept.get(p["name"], {}).get("version") == p["version"] else p for p in new[section]]
    if "plugin-api-version" in old:
        new["plugin-api-version"] = old["plugin-api-version"]
    return json.dumps(new, indent=4, ensure_ascii=False) + "\n"


def mirror_paths(tree: Path) -> list[str]:
    """The development compose file and the e2e scripts, which must name the same images as production."""
    return sorted(path.relative_to(tree).as_posix() for path in [tree / "compose.dev.yml", *(tree / "tests/e2e").glob("*.py")]
                  if path.is_file() and patch_policy.MIRROR.match(path.relative_to(tree).as_posix()))


def replace_image(tree: Path, old: str, new: str) -> None:
    for path in (COMPOSE, *DOCKERFILES, *mirror_paths(tree)):
        file = tree / path
        if file.is_file() and old in file.read_text():
            file.write_text(file.read_text().replace(old, new))


def release_notes(tag: str, base: str, fixes: list[dict[str, Any]], excepted: list[dict[str, Any]], today: dt.date, moved: dict[str, Any]) -> str:
    record = [{k: fix[k] for k in ("id", "ecosystem", "package", "from", "to", "severity", "source", "url") if k in fix} for fix in fixes]
    head = {"title": f"CDNFoundry {tag} release notes", "description": f"Security patch of {base}: {len(fixes)} fixed advisories, no database or configuration change.",
            "security_patch": {"base": base, "fixes": record}}
    lines = ["---", yaml.safe_dump(head, sort_keys=False, width=1000).strip(), "---", "", f"# CDNFoundry {tag}", "",
             f"Security patch of [{base}]({base}.md), published {today.isoformat()} by the automated security patch workflow. It changes only",
             "dependencies and image digests. No database migration, no configuration change.", "", "## Fixed advisories", "",
             "| Advisory | Severity | Package or image | Shipped | Fixed | Source |", "| --- | --- | --- | --- | --- | --- |"]
    for fix in fixes:
        link = f"[{fix['id']}]({fix['url']})" if fix.get("url") else fix["id"]
        lines.append(f"| {link} | {fix.get('severity', '')} | `{fix['package']}` | `{fix.get('from', '')}` | `{fix.get('to', '')}` | {fix.get('source', '')} |")
    changed = [f"- `{path}`: `{name}` {old or 'new'} to {new or 'removed'}" for path, items in sorted(moved.items()) for name, (old, new) in sorted(items.items())]
    if changed:
        lines += ["", "## Changed versions", "", *changed]
    if excepted:
        lines += ["", "## Accepted findings without a fix", "", "These High or Critical findings have no fix yet and are accepted until the date shown.", ""]
        lines += [f"- {e['id']} in `{e['package']}`, until {e['exception']['expires']}: {e['exception']['evidence']}" for e in excepted]
    lines += ["", "## Install it with Fleet", "",
              "1. On the Fleet machine, run `git fetch --tags` and open **Security patches** in Fleet web, or run `cdnfoundry-fleet patches check`.",
              f"2. Fleet verifies the tag signer, the CI signature, and that the change from {base} holds only these updates.",
              "3. Choose **Install now**, or let automatic security patches install it in your maintenance window. A canary host goes first.",
              "4. If a health check fails, Fleet rolls the fleet back to the previous release and pauses automatic installs.", "",
              f"To return by hand, run `cdnfoundry-fleet rollback` and `git checkout {base}`. See",
              "[Automated security patches](../security-patches.md).", ""]
    return "\n".join(lines)


def index_row(tree: Path, tag: str) -> None:
    """Regenerate the release index with the base release's own generator, so the docs gate of that tree agrees."""
    generator = tree / "scripts/ci/generate_release_index.py"
    if generator.is_file():
        result = subprocess.run([sys.executable, "-I", str(generator)], cwd=tree, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise Blocked(f"The release index did not regenerate: {result.stderr.strip()[-200:]}")


@dataclass
class Candidate:
    tag: str
    base: str
    commit: str | None
    report: dict[str, Any]
    notes: str
    fixes: list[dict[str, Any]]
    # Fixes the package managers could not install.
    dropped: list[dict[str, Any]]


def apply_fixes(repo: Path, tree: Path, fixes: list[dict[str, Any]], managers: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply each fix to the scratch tree. One the package manager cannot install is undone and reported, never claimed."""
    applied: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for fix in fixes:
        if fix["ecosystem"] == "image":
            replace_image(tree, fix["from"], fix["to"])
        elif fix["ecosystem"] in ("composer", "npm", "go"):
            before = {path: (tree / path).read_bytes() for path in patch_policy.LOCKFILES if (tree / path).is_file()}
            try:
                getattr(managers, fix["ecosystem"])(tree, fix["package"], fix["to"])
                git(tree, "add", "-A")
                present, evidence = fix_present(repo, git(tree, "write-tree"), fix)
                reason = "" if present else f"the package manager left {evidence}"
            except NotInstallable as exc:
                reason = str(exc)
            if reason:
                for path, content in before.items():
                    (tree / path).write_bytes(content)
                dropped.append({**fix, "reason": f"the fix cannot be installed with the other requirements: {reason}"[:500]})
                continue
        applied.append(fix)
    return applied, dropped


def prepare(repo: Path, base: str, tag: str, detection: Detection, managers: Any, today: dt.date) -> Candidate:
    """Build one candidate commit with every fix of the day on the base tag, then check it. Without one installable fix
    there is no commit.

    The publishing job later puts the candidate's tree on the security branch head as a new commit, so an earlier
    candidate that never qualified does not leak into this one.
    """
    with tempfile.TemporaryDirectory(prefix="cdnf-patch-") as folder:
        tree = Path(folder) / "tree"
        git(repo, "worktree", "add", "--detach", "-q", str(tree), f"refs/tags/{base}")
        try:
            fixes, dropped = apply_fixes(repo, tree, detection.fixes, managers)
            if not fixes:
                return Candidate(tag, base, None, {"ok": True, "violations": []}, "", [], dropped)
            notes_path = tree / "docs/operations/releases" / f"{tag}.md"
            notes_path.write_text(release_notes(tag, base, fixes, detection.excepted, today, {}))
            git(tree, "add", "-A")
            env = {"GIT_AUTHOR_NAME": "CDNFoundry security patches", "GIT_AUTHOR_EMAIL": "security-patches@users.noreply.github.com",
                   "GIT_COMMITTER_NAME": "CDNFoundry security patches", "GIT_COMMITTER_EMAIL": "security-patches@users.noreply.github.com"}
            git(tree, "commit", "-q", "-m", f"fix: security patch {tag} of {base}", env=env)
            draft = patch_policy.check(repo, base, git(tree, "rev-parse", "HEAD"), tag)
            notes_path.write_text(release_notes(tag, base, fixes, detection.excepted, today, draft.moved))
            index_row(tree, tag)
            git(tree, "add", "-A")
            git(tree, "commit", "-q", "--amend", "--no-edit", env=env)
            commit = git(tree, "rev-parse", "HEAD")
            report = patch_policy.check(repo, base, commit, tag)
            return Candidate(tag, base, commit, report.as_dict(), notes_path.read_text(), fixes, dropped)
        finally:
            git(repo, "worktree", "remove", "--force", str(tree), check=False)


# -- the daily plan -------------------------------------------------------------------------------------------------------------------------

def plan(repo: Path, world: Any, *, minimum: str, today: dt.date, signers_file: Path, exceptions_text: str | None, remote: str = "origin") -> dict[str, Any]:
    result: dict[str, Any] = {"schema_version": STATUS_SCHEMA, "run_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              "minimum_severity": minimum, "result": "no-fix", "latest_release": None, "security_branch": None,
                              "enrollment": None, "fixes": [], "blocked": [], "excepted": [], "sources": {}, "superseded": [], "candidate": None,
                              "exception_problems": []}
    try:
        latest = resolve_latest(repo, world, signers_file)
    except Blocked as exc:
        return {**result, "result": "blocked", "blocked": [{"reason": str(exc)}]}
    except sources.UNREADABLE as exc:
        return {**result, "result": "not-fully-checked", "sources": {"Release checks": f"unavailable: {exc}"}}
    result["latest_release"] = {"tag": latest.tag, "commit": latest.commit, "signer": latest.signer, "kind": latest.kind}
    enroll = enrollment(repo, latest, remote)
    result |= {"enrollment": enroll, "security_branch": enroll["branch"], "superseded": enroll["superseded"]}
    if enroll["action"] == "blocked":
        return {**result, "result": "blocked", "blocked": [{"reason": enroll["detail"]}]}
    exceptions, problems = load_exceptions(exceptions_text, today)
    result["exception_problems"] = problems
    detection = detect(inventory(repo, f"refs/tags/{latest.tag}", latest.images), world, minimum, exceptions)
    result |= {"fixes": detection.fixes, "blocked": detection.blocked, "excepted": detection.excepted, "sources": detection.sources}
    # Nothing is pushed while a source is silent: the run cannot say what a patch should hold.
    if detection.fixes and detection.complete:
        result["result"] = "fix-available"
        result["candidate"] = {"base": latest.tag, "tag": next_patch(latest.tag, stable_tags(repo))}
    elif not detection.complete:
        result["result"] = "not-fully-checked"
    elif detection.blocked:
        result["result"] = "blocked-fixes"
    return result


def summary(document: dict[str, Any]) -> str:
    """The daily report in plain words, for the workflow summary."""
    latest = document.get("latest_release") or {}
    out = [f"## Security patches: {document['result']}", "", f"- Run: {document['run_at']}",
           f"- Latest release: {latest.get('tag', 'none')}" + (f" (signed by {latest['signer']})" if latest.get("signer") else ""),
           f"- Security branch: {document.get('security_branch') or 'none'}" + (f" ({document['enrollment']['detail']})" if document.get("enrollment") else "")]
    if document.get("candidate"):
        out.append(f"- Candidate: {document['candidate']['tag']} on {document['candidate']['base']}")
    out.append("- Sources: " + (", ".join(f"{k} {v}" for k, v in sorted(document.get("sources", {}).items())) or "none"))
    if document["result"] == "not-fully-checked":
        out.append("- No patch was prepared: a source did not answer, so the run cannot say which findings a patch must fix. Fixes from the "
                   "other sources wait too, because a patch is released as one checked set.")
    for title, key in (("Fixes", "fixes"), ("Blocked", "blocked"), ("Accepted without a fix", "excepted")):
        if document.get(key):
            out += ["", f"### {title}", ""]
            out += [f"- {i.get('id', '')} {i.get('package', '')} {i.get('from', '')} -> {i.get('to', '')} {i.get('reason', '')}".replace("  ", " ").strip() for i in document[key]]
    if document.get("superseded"):
        out += ["", "Superseded security branches (left untouched): " + ", ".join(document["superseded"])]
    for problem in document.get("exception_problems") or []:
        out.append(f"- Exception file: {problem}")
    return "\n".join(out) + "\n"


# -- putting the candidate on the security branch ----------------------------------------------------------------------

BOT = {"GIT_AUTHOR_NAME": "CDNFoundry security patches", "GIT_AUTHOR_EMAIL": "security-patches@users.noreply.github.com",
       "GIT_COMMITTER_NAME": "CDNFoundry security patches", "GIT_COMMITTER_EMAIL": "security-patches@users.noreply.github.com"}


def branch_commit(repo: Path, plan_document: dict[str, Any], candidate: str | None, remote: str = "origin") -> str:
    """The commit to push to autopatch/X.Y: the enrollment step, then the candidate's tree on top. Never a force push.

    Advancing makes a merge commit whose tree is the new release's tree, so the branch moves forward without losing the
    patches released from it. The candidate's tree goes on top as a new commit, so an earlier candidate that never
    qualified does not leak into it.
    """
    enroll = plan_document["enrollment"]
    base = enroll["base"]
    base_commit = git(repo, "rev-parse", f"refs/tags/{base}^{{commit}}")
    if enroll["action"] == "create":
        parent = base_commit
    elif enroll["action"] == "advance":
        tree = git(repo, "rev-parse", f"refs/tags/{base}^{{tree}}")
        parent = git(repo, "commit-tree", tree, "-p", enroll["from"], "-p", base_commit, "-m", f"chore: advance {enroll['branch']} to {base}", env=BOT)
    elif enroll["action"] == "none":
        parent = branch_head(repo, remote, enroll["branch"]) or base_commit
    else:
        raise Blocked(f"{enroll['branch']} is blocked: {enroll['detail']}")
    if candidate is None:
        return parent
    report = patch_policy.check(repo, base, candidate, plan_document["candidate"]["tag"])
    if not report.ok:
        raise Blocked("The candidate breaks the patch content rule: " + "; ".join(report.violations))
    tree = git(repo, "rev-parse", f"{candidate}^{{tree}}")
    commit = git(repo, "commit-tree", tree, "-p", parent, "-m", f"fix: security patch {plan_document['candidate']['tag']} of {base}", env=BOT)
    if not patch_policy.check(repo, base, commit, plan_document["candidate"]["tag"]).ok:
        raise Blocked("The commit for the security branch does not match the checked candidate")
    return commit


# -- the publisher ---------------------------------------------------------------------------------------------------------

def scanned_ids(folder: Path | None) -> set[str] | None:
    """Advisory ids found by the CI image scans of a run, or None when there are no scans to read."""
    if folder is None or not folder.is_dir():
        return None
    found: set[str] = set()
    for path in folder.glob("*.json"):
        if path.name.endswith(".classified.json") or path.name == "summary.json":
            continue
        for section in json.loads(path.read_text()).get("Results") or []:
            found |= {v["VulnerabilityID"] for v in section.get("Vulnerabilities") or []}
    return found


def candidate_of(repo: Path, sha: str) -> tuple[str, str]:
    """(patch tag, base tag) of the head of a security branch: the highest release notes in its tree that record a patch."""
    found: list[tuple[tuple[int, int, int], str, str]] = []
    for path in git(repo, "ls-tree", "--name-only", sha, "docs/operations/releases/").splitlines():
        name = path.rsplit("/", 1)[-1].removesuffix(".md")
        version = trust.stable_version(name)
        record = patch_policy.front_matter(show(repo, sha, path)).get("security_patch") if version else None
        if version and isinstance(record, dict) and trust.stable_version(str(record.get("base", ""))):
            found.append((version, name, str(record["base"])))
    if not found:
        raise Blocked(f"{sha[:12]} holds no security patch release notes")
    _version, tag, base = max(found)
    return tag, base


def publish_decision(repo: Path, world: Any, *, sha: str, branch: str, signers_file: Path, scans: Path | None, remote: str = "origin") -> dict[str, Any]:
    """Whether the CI-qualified head of a security branch may be tagged. Reads the commit with git; runs nothing from it."""
    def stop(action: str, reason: str, **more: Any) -> dict[str, Any]:
        return {"action": action, "sha": sha, "branch": branch, "reason": reason, **more}

    if not SERIES_BRANCH.fullmatch(branch):
        return stop("blocked", f"{branch} is not a security branch")
    if branch_head(repo, remote, branch) != sha:
        return stop("stop", f"{sha[:12]} is not the head of {branch}; the newer head qualifies on its own")
    try:
        succeeded = world.ci_succeeded(sha)
    except sources.UNREADABLE as exc:
        return stop("stop", f"GitHub did not say whether CI succeeded, so nothing is tagged: {exc}")
    if not succeeded:
        return stop("stop", f"CI did not succeed for {sha[:12]}")
    tree = git(repo, "rev-parse", f"{sha}^{{tree}}")
    same = [t for t in stable_tags(repo) if git(repo, "rev-parse", f"refs/tags/{t}^{{tree}}") == tree]
    if same and git(repo, "rev-parse", f"refs/tags/{same[0]}^{{commit}}") != sha:
        return stop("stop", f"{sha[:12]} only moves {branch} to the release {same[0]}; there is nothing new to tag")
    try:
        tag, base = candidate_of(repo, sha)
    except Blocked as exc:
        return stop("stop", str(exc))
    if same and tag not in same:
        # A series branch created at its release: the tree carries the release notes of earlier patches, which are history.
        return stop("stop", f"{sha[:12]} is the release {same[0]}; there is nothing new to tag")
    if series_branch(series_of(tag)) != branch:
        return stop("blocked", f"{tag} does not belong on {branch}")
    report = patch_policy.check(repo, base, sha, tag)
    if not report.ok:
        return stop("blocked", "The patch content rule refuses it: " + "; ".join(report.violations), tag=tag)
    seen = scanned_ids(scans)
    unresolved, rebuilds = [], []
    for fix in report.fixes:
        present, evidence = fix_present(repo, sha, fix)
        if not present:
            unresolved.append(f"{fix.get('id')} ({fix.get('package')} is {evidence})")
        elif fix.get("ecosystem") in ("image", "rebuild"):
            if seen is None:
                return stop("stop", "The image scans of the CI run are not available to prove the image fixes", tag=tag)
            if fix.get("id") in seen:
                (rebuilds if fix.get("ecosystem") == "rebuild" else unresolved).append(f"{fix.get('id')} is still in the image scan")
    if rebuilds and not unresolved:
        # Nothing is wrong with the candidate: the distribution's packages did not reach the rebuilt images yet.
        return stop("stop", "The rebuild did not clear these findings, so there is nothing to tag: " + "; ".join(rebuilds), tag=tag)
    if unresolved:
        return stop("blocked", "Recorded advisories are not resolved: " + "; ".join(unresolved), tag=tag)
    existing = git(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False)
    if existing:
        if existing != sha:
            return stop("blocked", f"{tag} already exists at {existing[:12]}, not at {sha[:12]}", tag=tag)
        try:
            signer = trust.tag_signer(repo, tag, signers_file)
        except trust.ValidationError as exc:
            return stop("blocked", f"{tag} exists at this commit but: {exc}", tag=tag)
        if signer is None:
            return stop("blocked", f"{tag} exists at this commit but is not signed", tag=tag)
        return stop("resume", f"{tag} already exists at this commit, signed by {signer}", tag=tag)
    try:
        latest = resolve_latest(repo, world, signers_file)
    except (Blocked, *sources.UNREADABLE) as exc:
        return stop("stop", f"The latest release cannot be confirmed: {exc}", tag=tag)
    if latest.tag != base:
        return stop("stop", f"The latest release is now {latest.tag}, not {base}; the next daily run requalifies", tag=tag)
    wanted = next_patch(base, stable_tags(repo))
    if wanted != tag:
        return stop("stop", f"The next free version is {wanted}, not {tag}; the next daily run requalifies", tag=tag)
    return stop("tag", f"Tag {tag} on {sha[:12]}", tag=tag, base=base)


def confirm_published(repo: Path, world: Any, tag: str) -> dict[str, Any]:
    """After the release workflow: the tag is Verified, the release and both assets exist, and every image is published."""
    record = trust.security_patch_record(repo, tag)
    if record is None:
        return {"tag": tag, "security_patch": False}
    release = world.release(tag)
    kind, verified, reason = world.tag_verification(tag)
    problems = []
    if kind != "tag" or not verified:
        problems.append(f"GitHub does not show {tag} as Verified ({reason})")
    if release is None or release.get("draft") or release.get("prerelease"):
        problems.append(f"{tag} has no published GitHub release")
    else:
        assets = {a.get("name"): a.get("url") for a in release.get("assets") or []}
        missing = [n for n in (trust.MANIFEST_ASSET, trust.BUNDLE_ASSET) if n not in assets]
        problems += [f"the release lacks {n}" for n in missing]
        if not missing:
            images = trust.ci_images(json.loads(world.asset(assets[trust.MANIFEST_ASSET])), tag).values()
            problems += [f"{image} is not published" for image in images if not world.image_exists(image)]
    return {"tag": tag, "security_patch": True, "base": record.get("base"), "published": not problems, "problems": problems,
            "fixes": [f.get("id") for f in record.get("fixes") or []], "url": f"https://github.com/{REPOSITORY}/releases/tag/{tag}"}


# -- forwarding a published patch to dev ---------------------------------------------------------------------------------

FORWARD_BRANCH = "autopatch/forward/{tag}-{date}"


def forward_branch(repo: Path, tag: str) -> str:
    """The forward branch of a patch, named by its tag and the UTC day it was tagged, so every retry reuses the same branch."""
    stamp = git(repo, "for-each-ref", f"refs/tags/{tag}", "--format=%(taggerdate:unix)").strip() or git(repo, "log", "-1", "--format=%ct", f"refs/tags/{tag}")
    day = dt.datetime.fromtimestamp(int(stamp), tz=dt.timezone.utc).strftime("%Y%m%d")
    return FORWARD_BRANCH.format(tag=tag, date=day)


FORWARD_PATHS = {*patch_policy.LOCKFILES, COMPOSE, *DOCKERFILES, patch_policy.RELEASE_INDEX}


@dataclass
class Forward:
    tag: str
    items: list[dict[str, Any]]
    commit: str | None
    draft: bool

    @property
    def needed(self) -> bool:
        return self.commit is not None

    def description(self) -> str:
        url = f"https://github.com/{REPOSITORY}/releases/tag/{self.tag}"
        lines = [f"Forwards the fixes of the security release [{self.tag}]({url}) to `dev`, so the next normal release carries them.", "",
                 "The same targeted updates were regenerated on `dev`'s own lockfiles and images; the security branch is never merged.", "",
                 "| Advisory | Package or image | On dev |", "| --- | --- | --- |"]
        lines += [f"| {i['id']} | `{i['package']}` | {i['state']}: {i['evidence']} |" for i in self.items]
        if self.draft:
            lines += ["", "This is a draft: at least one fix could not be applied safely on `dev` (see above). A maintainer decides."]
        lines += ["", "Merged automatically once CI passes when it changes only lockfiles, image references, the release notes, and the release index."]
        return "\n".join(lines) + "\n"


def mirrored(line: str, moves: set[tuple[str, str]]) -> str:
    for source, target in sorted(moves, key=lambda pair: -len(pair[0])):
        line = line.replace(source, target)
    return line


def forward_paths_ok(repo: Path, base: str, head: str) -> list[str]:
    """Problems with a forward change: only lockfiles, image lines, the release notes, and the release index may change."""
    problems, moves, mirrors = [], set(), []
    for line in git(repo, "diff", "--no-renames", "--name-status", base, head).splitlines():
        status, path = line.split("\t")[0], line.split("\t")[-1]
        if patch_policy.MIRROR.match(path) and status == "M":
            mirrors.append(path)
            continue
        if re.fullmatch(r"docs/operations/releases/v\d+\.\d+\.\d+\.md", path) and status == "A":
            continue
        if path not in FORWARD_PATHS or status != "M":
            problems.append(f"{path} may not change in a forward")
            continue
        if path == COMPOSE or path in DOCKERFILES:
            old, new = (show(repo, base, path) or "").splitlines(), (show(repo, head, path) or "").splitlines()
            pairs = [patch_policy._Check.image_lines(path, a, b) for a, b in zip(old, new) if a != b]
            if len(old) != len(new) or None in pairs:
                problems.append(f"{path} changed more than image references")
            moves.update(pair for pair in pairs if pair)
    for path in mirrors:
        old, new = (show(repo, base, path) or "").splitlines(), (show(repo, head, path) or "").splitlines()
        if len(old) != len(new) or any(a != b and mirrored(a, moves) != b for a, b in zip(old, new)):
            problems.append(f"{path} changed more than the image moves of the production files")
    return problems


def forward(repo: Path, tag: str, dev: str, managers: Any) -> Forward:
    """Regenerate a published patch's updates on `dev` (never a cherry-pick) and say, per fix, what dev already had."""
    record = trust.security_patch_record(repo, tag)
    if record is None:
        raise Blocked(f"{tag} is not a security patch")
    items, to_apply, conflict = [], [], False
    for fix in record.get("fixes") or []:
        present, evidence = fix_present(repo, dev, fix)
        if present:
            items.append({"id": fix["id"], "package": fix["package"], "state": "already present on dev", "evidence": evidence})
        else:
            to_apply.append((fix, evidence))
    notes_path = f"docs/operations/releases/{tag}.md"
    if not to_apply and show(repo, dev, notes_path) is not None:
        return Forward(tag, items, None, False)
    with tempfile.TemporaryDirectory(prefix="cdnf-forward-") as folder:
        tree = Path(folder) / "tree"
        git(repo, "worktree", "add", "--detach", "-q", str(tree), dev)
        try:
            for fix, evidence in to_apply:
                try:
                    if fix["ecosystem"] == "image":
                        current = next((r for r in inventory(repo, dev)["images"] if (patch_policy.image_parts(r) or ("",))[0] == fix["package"]), None)
                        if current is None or patch_policy.image_move_allowed(current, fix["to"]) is not None:
                            raise Blocked(f"dev has {current}, which cannot move to {fix['to']} within its tag line")
                        replace_image(tree, current, fix["to"])
                    elif fix["ecosystem"] in ("composer", "npm", "go"):
                        getattr(managers, fix["ecosystem"])(tree, fix["package"], fix["to"])
                    items.append({"id": fix["id"], "package": fix["package"], "state": "applied", "evidence": f"{evidence} -> {fix['to']}"})
                except (Blocked, NotInstallable, sources.SourceUnavailable) as exc:
                    conflict = True
                    items.append({"id": fix["id"], "package": fix["package"], "state": "conflict", "evidence": str(exc)[:300]})
            (tree / notes_path).write_text(show(repo, f"refs/tags/{tag}", notes_path) or "")
            index_row(tree, tag)
            git(tree, "add", "-A")
            git(tree, "commit", "-q", "-m", f"fix: forward the fixes of security release {tag} to dev", env=BOT)
            commit = git(tree, "rev-parse", "HEAD")
        finally:
            git(repo, "worktree", "remove", "--force", str(tree), check=False)
    problems = forward_paths_ok(repo, dev, commit)
    if problems:
        conflict = True
        items.append({"id": "-", "package": "-", "state": "conflict", "evidence": "; ".join(problems)})
    return Forward(tag, items, commit, conflict)


# -- status feed --------------------------------------------------------------------------------------------------------------------------

from cdnfoundry_fleet.patches import STATUS_RESULTS as RESULTS, STATUS_SCHEMA  # noqa: E402


def validate_status(document: dict[str, Any]) -> list[str]:
    """Problems with a status.json document. The rules live in Fleet, which reads the feed, so both agree."""
    from cdnfoundry_fleet.patches import status_problems

    return status_problems(document)


def status_document(plan_document: dict[str, Any] | None, *, previous: dict[str, Any] | None = None, latest_patch: dict[str, Any] | None = None,
                    result: str | None = None, now: dt.datetime | None = None) -> dict[str, Any]:
    """The public status.json. A daily run writes it from its plan; the release workflow updates the previous one after a
    publication. The latest published patch is carried forward from the previous document until a newer one replaces it."""
    keep = ("schema_version", "run_at", "minimum_severity", "result", "latest_release", "security_branch", "fixes", "blocked", "excepted", "sources", "superseded")
    usable_previous = previous if previous is not None and not validate_status(previous) else None
    source = plan_document if plan_document is not None else (usable_previous or {})
    document = {key: source.get(key) for key in keep}
    if plan_document is None:
        moment = now or dt.datetime.now(dt.timezone.utc)
        document["run_at"] = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
        document["schema_version"] = STATUS_SCHEMA
        for key in ("fixes", "blocked", "excepted", "superseded"):
            document[key] = document[key] if isinstance(document[key], list) else []
        document["sources"] = document["sources"] if isinstance(document["sources"], dict) else {}
    document["latest_patch"] = latest_patch or (usable_previous or {}).get("latest_patch")
    if result:
        document["result"] = result
    document["fixes"] = [{k: f.get(k) for k in ("id", "ecosystem", "package", "from", "to", "severity", "source", "url")} for f in document["fixes"] or []]
    return document


def confirmed_patch(confirmed: dict[str, Any], published_at: str) -> dict[str, Any] | None:
    """The latest_patch entry for a confirmed publication, or None when the tag is not a published security patch."""
    if not confirmed.get("security_patch") or not confirmed.get("published"):
        return None
    return {"tag": confirmed["tag"], "base": confirmed.get("base"), "published_at": published_at, "fixes": confirmed.get("fixes", []), "url": confirmed.get("url")}


# -- command line ----------------------------------------------------------------------------------------------------------------------------

def _world(args: argparse.Namespace) -> Any:
    import os

    return FixtureWorld(Path(args.fixture)) if args.fixture else World(os.environ.get("GITHUB_TOKEN"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "prepare", "status", "status-commit", "branch-commit", "publish", "confirm", "forward", "forward-check"):
        command = sub.add_parser(name)
        command.add_argument("--repo", default=str(ROOT))
        command.add_argument("--fixture", help="answer every source from this JSON file instead of the network")
        command.add_argument("--out", default="security-patches", help="folder for plan.json, the candidate bundle, and status.json")
        command.add_argument("--remote", default="origin")
        command.add_argument("--today", help="the date of the run (YYYY-MM-DD), for tests")
    sub.choices["plan"].add_argument("--minimum-severity", default="HIGH", type=sources.severity_word, choices=list(sources.SEVERITIES[1:]))
    sub.choices["plan"].add_argument("--signers", default=str(ROOT / trust.SIGNERS_PATH))
    sub.choices["plan"].add_argument("--exceptions", default=str(ROOT / EXCEPTIONS_PATH))
    sub.choices["prepare"].add_argument("--lockfile-only-fixture", action="store_true", help="edit lockfiles directly, for the fixture dry run")
    sub.choices["branch-commit"].add_argument("--candidate", help="the candidate commit, fetched from its bundle")
    for name in ("publish", "confirm"):
        sub.choices[name].add_argument("--signers", default=str(ROOT / trust.SIGNERS_PATH))
    sub.choices["publish"].add_argument("--sha", required=True)
    sub.choices["publish"].add_argument("--branch", required=True)
    sub.choices["publish"].add_argument("--scans", help="folder with the CI run's release image scans")
    sub.choices["confirm"].add_argument("--tag", required=True)
    sub.choices["forward"].add_argument("--tag", required=True)
    sub.choices["forward"].add_argument("--dev", default="HEAD", help="the dev revision to build on")
    sub.choices["forward"].add_argument("--lockfile-only-fixture", action="store_true")
    sub.choices["forward-check"].add_argument("--base", required=True, help="the dev revision the pull request targets")
    sub.choices["forward-check"].add_argument("--head", required=True)
    sub.choices["status"].add_argument("--latest-patch", help="JSON of the latest published patch")
    sub.choices["status"].add_argument("--previous", help="the status.json now on the autopatch/status branch, carried forward")
    sub.choices["status"].add_argument("--confirmed", help="confirm.json of a release that was just checked; updates the previous status")
    sub.choices["status"].add_argument("--result", choices=sorted(RESULTS))
    sub.choices["status-commit"].add_argument("--parent", help="the head of the status branch the commit goes on, when the branch exists")
    args = parser.parse_args(argv)
    repo, out = Path(args.repo), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    if args.command == "plan":
        exceptions = Path(args.exceptions).read_text() if Path(args.exceptions).is_file() else None
        document = plan(repo, _world(args), minimum=args.minimum_severity, today=today, signers_file=Path(args.signers), exceptions_text=exceptions, remote=args.remote)
        (out / "plan.json").write_text(json.dumps(document, indent=1, sort_keys=True) + "\n")
        print(summary(document))
        return 0
    if args.command == "publish":
        decision = publish_decision(repo, _world(args), sha=args.sha, branch=args.branch, signers_file=Path(args.signers),
                                    scans=Path(args.scans) if args.scans else None, remote=args.remote)
        (out / "publish.json").write_text(json.dumps(decision, indent=1, sort_keys=True) + "\n")
        print(f"{decision['action']}: {decision['reason']}")
        return 1 if decision["action"] == "blocked" else 0
    if args.command == "confirm":
        confirmed = confirm_published(repo, _world(args), args.tag)
        (out / "confirm.json").write_text(json.dumps(confirmed, indent=1, sort_keys=True) + "\n")
        print(json.dumps(confirmed))
        return 1 if confirmed["security_patch"] and not confirmed["published"] else 0
    if args.command == "forward":
        result = forward(repo, args.tag, args.dev, LockfileOnly() if args.lockfile_only_fixture else PackageManagers())
        (out / "forward.json").write_text(json.dumps({"tag": result.tag, "branch": forward_branch(repo, result.tag), "items": result.items,
                                                     "commit": result.commit, "draft": result.draft}, indent=1) + "\n")
        (out / "forward.md").write_text(result.description())
        if result.commit:
            git(repo, "update-ref", "refs/security-patches/forward", result.commit)
            git(repo, "bundle", "create", str((out / "forward.bundle").resolve()), "refs/security-patches/forward", f"^{args.dev}")
        print(result.description())
        return 0
    if args.command == "forward-check":
        problems = forward_paths_ok(repo, args.base, args.head)
        print("\n".join(problems) or "The pull request changes only lockfiles, image references, release notes, and the release index.")
        return 1 if problems else 0
    if args.command == "status-commit":
        print(status_commit(repo, out / "status.json", args.parent or None))
        return 0
    if args.command == "status" and args.confirmed:
        print(write_status(args, out, None))
        return 0
    document = json.loads((out / "plan.json").read_text())
    if args.command == "branch-commit":
        print(branch_commit(repo, document, args.candidate, args.remote))
        return 0
    if args.command == "prepare":
        if not document.get("candidate"):
            print("No candidate to prepare.")
            return 0
        candidate = document["candidate"]
        detection = Detection(document["fixes"], document["blocked"], document["excepted"], document["sources"])
        managers = LockfileOnly() if args.lockfile_only_fixture else PackageManagers()
        try:
            built = prepare(repo, candidate["base"], candidate["tag"], detection, managers, today)
        except sources.SourceUnavailable as exc:
            write_prepared(out, document, result="not-fully-checked", candidate=None,
                           sources={**document["sources"], "Package registries": f"unavailable: {exc}"})
            print(f"## Security patches: not-fully-checked\n\nNo patch today: {exc}")
            return 0
        (out / "candidate.json").write_text(json.dumps({"tag": built.tag, "base": built.base, "commit": built.commit, "report": built.report}, indent=1, sort_keys=True) + "\n")
        if built.dropped:
            write_prepared(out, document, result="fix-available" if built.commit else "blocked-fixes", fixes=built.fixes,
                           blocked=document["blocked"] + built.dropped, candidate=document["candidate"] if built.commit else None)
            print("".join(f"- Not installable: {d['id']} {d['package']}: {d['reason']}\n" for d in built.dropped))
        if not built.commit:
            print("No fix could be installed, so there is no candidate.")
            return 0
        git(repo, "update-ref", "refs/security-patches/candidate", built.commit)
        git(repo, "bundle", "create", str((out / "candidate.bundle").resolve()), "refs/security-patches/candidate", f"^refs/tags/{candidate['base']}")
        print(built.notes)
        if not built.report["ok"]:
            print("The candidate breaks the patch content rule:\n" + "\n".join(built.report["violations"]), file=sys.stderr)
            return 1
        return 0
    prepared = out / "prepared-plan.json"
    print(write_status(args, out, json.loads(prepared.read_text()) if prepared.is_file() else document))
    return 0


def write_prepared(out: Path, document: dict[str, Any], **changes: Any) -> None:
    """What the day found once the fixes were tried; the status feed reads it instead of the plan."""
    (out / "prepared-plan.json").write_text(json.dumps({**document, **changes}, indent=1, sort_keys=True) + "\n")


def write_status(args: argparse.Namespace, out: Path, plan_document: dict[str, Any] | None) -> str:
    previous = _read_json(Path(args.previous)) if args.previous else None
    latest_patch, result = json.loads(args.latest_patch) if args.latest_patch else None, args.result
    if args.confirmed:
        confirmed = json.loads(Path(args.confirmed).read_text())
        if not confirmed.get("security_patch"):
            return f"{confirmed.get('tag')} is not a security patch; the status feed is unchanged"
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        latest_patch = confirmed_patch(confirmed, now) or latest_patch
        result = "published" if confirmed.get("published") else "publish-failed"
    status = status_document(plan_document, previous=previous, latest_patch=latest_patch, result=result)
    problems = validate_status(status)
    if problems:
        raise SystemExit("status.json is not valid: " + "; ".join(problems))
    (out / "status.json").write_text(json.dumps(status, indent=1, sort_keys=True) + "\n")
    return f"wrote {out / 'status.json'}"


STATUS_BRANCH = "autopatch/status"


def status_commit(repo: Path, status_file: Path, parent: str | None) -> str:
    """A commit on the status branch that holds only status.json, on top of the branch as it is, so the push never forces."""
    blob = git(repo, "hash-object", "-w", str(status_file))
    tree = subprocess.run(["git", "-C", str(repo), "mktree"], input=f"100644 blob {blob}\tstatus.json\n", capture_output=True, text=True, check=True).stdout.strip()
    env = {"GIT_AUTHOR_NAME": "CDNFoundry security patches", "GIT_AUTHOR_EMAIL": "security-patches@users.noreply.github.com",
           "GIT_COMMITTER_NAME": "CDNFoundry security patches", "GIT_COMMITTER_EMAIL": "security-patches@users.noreply.github.com"}
    status = json.loads(status_file.read_text())
    message = f"Security patch status {status.get('run_at')}: {status.get('result')}"
    return git(repo, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", message, env=env)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


class LockfileOnly:
    """For the fixture dry run only: write the fixed version straight into the lockfile, as the package manager would."""

    def composer(self, tree: Path, package: str, version: str) -> None:
        path = tree / LOCK_SOURCES["composer"]
        data = json.loads(path.read_text())
        for entry in [*(data.get("packages") or []), *(data.get("packages-dev") or [])]:
            if str(entry["name"]).lower() == package:
                entry["version"] = version
        path.write_text(json.dumps(data, indent=4) + "\n")

    def npm(self, tree: Path, package: str, version: str) -> None:
        path = tree / LOCK_SOURCES["npm"]
        data = json.loads(path.read_text())
        for key, entry in data.get("packages", {}).items():
            if key and patch_policy.npm_name(key) == package:
                entry["version"] = version
        path.write_text(json.dumps(data, indent=2) + "\n")

    def go(self, tree: Path, module: str, version: str) -> None:
        for path in GO_MODULES:
            file = tree / path
            if file.is_file():
                file.write_text(re.sub(rf"(\b{re.escape(module)}) v\S+", rf"\1 {version}", file.read_text()))
            summed = file.with_name("go.sum")
            if summed.is_file():
                summed.write_text(re.sub(rf"(\b{re.escape(module)}) v[^\s/]+", rf"\1 {version}", summed.read_text()))


if __name__ == "__main__":
    sys.exit(main())
