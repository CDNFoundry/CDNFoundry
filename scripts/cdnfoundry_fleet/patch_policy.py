"""What a security patch release may change relative to its base release, checked from two git revisions.

A patch may move only the dependencies its recorded advisories name (and what the package manager moves with them), bump
an image within its tag line, and add its own release notes and the regenerated release index. Everything else is
refused, so no new code runs with credentials and an upgrade to the patch needs no database or configuration change.

CI runs this through `scripts/ci/security_patch_policy.py` from the default branch; Fleet runs the copy it is running
before it installs a patch. Both read the two revisions with git and execute nothing from them.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

LOCKFILES = {
    "core/composer.lock": "composer",
    "core/package-lock.json": "npm",
    "edge-agent/go.mod": "go", "edge-agent/go.sum": "go",
    "edge-gateway/go.mod": "go", "edge-gateway/go.sum": "go",
}
COMPOSE = "compose.prod.yml"
RELEASE_INDEX = "docs/operations/releases/index.md"
DOCKERFILE = re.compile(r"(^|/)Dockerfile(\.[A-Za-z0-9_.-]+)?$")
# Files that must name the same images as production (the development stack and the e2e scripts that qualify it). A patch
# may change them only by repeating, character for character, an image move it already made in compose.prod.yml or a Dockerfile.
MIRROR = re.compile(r"^(compose\.dev\.yml|tests/e2e/[A-Za-z0-9_]+\.py)$")
# "rebuild": an OS package inside a project image, fixed by rebuilding the image from the same sources; it changes no file.
ECOSYSTEMS = {"composer", "npm", "go", "image", "rebuild"}
# Images whose two-part tags are a language or OS minor line (php 8.5, alpine 3.22): only the digest may move there.
MINOR_LINES = {"php", "alpine", "golang", "node", "python"}
# How many modules Go may move with one named module. More is churn, not a security fix.
GO_MOVED_WITH_LIMIT = 8
IMAGE = re.compile(r"^(?P<repo>[a-z0-9][a-z0-9._/-]*)(?::(?P<tag>[A-Za-z0-9._-]+))?(?:@(?P<digest>sha256:[0-9a-f]{64}))?$")
# ClickHouse names a release line by year and month (26.8), so its last two numbers are the patch.
PATCH_NUMBERS = {"clickhouse/clickhouse-server": 2}
VERSION_TAG = re.compile(r"^(?P<prefix>v?)(?P<numbers>\d+(?:\.\d+)*)(?P<suffix>.*)$")
FROM_LINE = re.compile(r"^FROM\s+(?P<flags>(?:--\S+\s+)*)(?P<image>\S+)(?P<alias>\s+AS\s+\S+)?\s*$", re.IGNORECASE)


@dataclass
class PatchReport:
    tag: str
    base: str | None = None
    violations: list[str] = field(default_factory=list)
    moved: dict[str, dict[str, tuple[str | None, str | None]]] = field(default_factory=dict)
    images: dict[str, tuple[str, str]] = field(default_factory=dict)
    fixes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def as_dict(self) -> dict[str, Any]:
        return {"tag": self.tag, "base": self.base, "ok": self.ok, "violations": self.violations,
                "moved": {path: {name: list(change) for name, change in sorted(moved.items())} for path, moved in sorted(self.moved.items())},
                "images": {line: list(change) for line, change in sorted(self.images.items())}}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise ValueError(f"git {' '.join(args)}: {(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout


def _show(repo: Path, ref: str, path: str) -> str | None:
    result = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:{path}"], capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else None


def front_matter(text: str | None) -> dict[str, Any]:
    if not text or not text.startswith("---\n"):
        return {}
    try:
        value = yaml.safe_load(text[4:].split("\n---\n", 1)[0])
    except yaml.YAMLError:
        return {}
    return value if isinstance(value, dict) else {}


# -- lockfiles ----------------------------------------------------------------------------------------------------------

def composer_packages(text: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    data = json.loads(text)
    packages = {str(p["name"]).lower(): p for key in ("packages", "packages-dev") for p in data.get(key) or []}
    rest = {k: v for k, v in data.items() if k not in {"packages", "packages-dev"}}
    return packages, rest


def composer_requires(package: dict[str, Any]) -> set[str]:
    return {name.lower() for name in (package.get("require") or {}) if "/" in name}


def npm_packages(text: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    data = json.loads(text)
    return {path: entry for path, entry in (data.get("packages") or {}).items()}, {k: v for k, v in data.items() if k != "packages"}


def npm_name(path: str) -> str:
    return path.rsplit("node_modules/", 1)[-1]


def go_requires(text: str) -> tuple[dict[str, tuple[str, bool]], list[str]]:
    """The require lines of a go.mod (module -> (version, indirect)), and every other line, normalized."""
    requires: dict[str, tuple[str, bool]] = {}
    other: list[str] = []
    block = False
    for raw in text.splitlines():
        line = raw.strip()
        if line == "require (":
            block = True
            continue
        if block and line == ")":
            block = False
            continue
        body = line[len("require "):] if line.startswith("require ") and not line.endswith("(") else line if block else None
        if body is None:
            if line:
                other.append(line)
            continue
        parts = body.split()
        if len(parts) >= 2:
            requires[parts[0]] = (parts[1], "// indirect" in body)
    return requires, other


def go_sum_modules(text: str) -> dict[str, set[str]]:
    modules: dict[str, set[str]] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3:
            modules.setdefault(parts[0], set()).add(f"{parts[1]} {parts[2]}")
    return modules


# -- images ---------------------------------------------------------------------------------------------------------------

def image_parts(reference: str) -> tuple[str, str | None, str | None] | None:
    found = IMAGE.match(reference.strip().strip("\"'"))
    return (found.group("repo"), found.group("tag"), found.group("digest")) if found else None


def image_move_allowed(old: str, new: str) -> str | None:
    """None when `new` is `old` with only the last version number and/or the digest moved; else the reason it is not."""
    before, after = image_parts(old), image_parts(new)
    if before is None or after is None:
        return f"{new} is not an image reference this checker understands"
    if before[0] != after[0]:
        return f"{old} moved to another repository ({after[0]})"
    if after[2] is None:
        return f"{new} is not pinned by digest"
    if before[1] == after[1]:
        return None
    if before[1] is None or after[1] is None:
        return f"{old} changed its tag line"
    old_tag, new_tag = VERSION_TAG.match(before[1]), VERSION_TAG.match(after[1])
    if old_tag is None or new_tag is None or old_tag.group("prefix", "suffix") != new_tag.group("prefix", "suffix"):
        return f"{old} moved from tag line {before[1]} to {after[1]}"
    old_numbers = [int(n) for n in old_tag.group("numbers").split(".")]
    new_numbers = [int(n) for n in new_tag.group("numbers").split(".")]
    patch = PATCH_NUMBERS.get(before[0], 1) if len(old_numbers) == 4 else 1
    if len(old_numbers) < 2 or len(old_numbers) != len(new_numbers) or old_numbers[:-patch] != new_numbers[:-patch]:
        return f"{old} moved from tag line {before[1]} to {after[1]}; only the last version number may change"
    if len(old_numbers) == 2 and before[0].rsplit("/", 1)[-1] in MINOR_LINES:
        return f"{before[0]} {before[1]} is a minor line; only its digest may change"
    if new_numbers <= old_numbers:
        return f"{old} moved backwards to {after[1]}"
    return None


# -- the check ---------------------------------------------------------------------------------------------------------------

class _Check:
    def __init__(self, repo: Path, base: str, head: str, tag: str) -> None:
        self.repo, self.base, self.head = repo, base, head
        self.report = PatchReport(tag)

    def refuse(self, text: str) -> None:
        self.report.violations.append(text)

    def named(self, ecosystem: str) -> set[str]:
        return {str(fix.get("package", "")).lower() for fix in self.report.fixes if fix.get("ecosystem") == ecosystem}

    def run(self) -> PatchReport:
        tag = self.report.tag
        notes_path = f"docs/operations/releases/{tag}.md"
        record = front_matter(_show(self.repo, self.head, notes_path)).get("security_patch")
        if not isinstance(record, dict):
            self.refuse(f"{notes_path} does not record a security patch")
            return self.report
        self.report.base = str(record.get("base", ""))
        fixes = record.get("fixes")
        if not isinstance(fixes, list) or not fixes or not all(isinstance(f, dict) for f in fixes):
            self.refuse(f"{notes_path} records no fixed advisory")
            return self.report
        self.report.fixes = fixes
        for fix in fixes:
            if fix.get("ecosystem") not in ECOSYSTEMS or not fix.get("id") or not fix.get("package"):
                self.refuse(f"A recorded fix lacks its advisory, package or a known ecosystem: {json.dumps(fix)[:160]}")
        changes = [line.split("\t") for line in _git(self.repo, "diff", "--no-renames", "--name-status", self.base, self.head).splitlines() if line]
        mirrors = []
        for status, path in ((change[0], change[-1]) for change in changes):
            if MIRROR.match(path) and status == "M":
                mirrors.append(path)
            elif path == notes_path:
                if status != "A":
                    self.refuse(f"{notes_path} must be a new file")
            elif path == RELEASE_INDEX and status == "M":
                self.index()
            elif path in LOCKFILES and status == "M":
                getattr(self, LOCKFILES[path] if not path.endswith("go.sum") else "gosum")(path)
            elif (path == COMPOSE or DOCKERFILE.search(path)) and status == "M":
                self.images(path)
            else:
                self.refuse(f"{path} may not change in a security patch ({'added' if status == 'A' else 'deleted' if status == 'D' else 'changed'})")
        for path in mirrors:
            self.mirror(path)
        if notes_path not in {change[-1] for change in changes}:
            self.refuse(f"{notes_path} is missing")
        return self.report

    def pair(self, path: str) -> tuple[str, str]:
        return _show(self.repo, self.base, path) or "", _show(self.repo, self.head, path) or ""

    def index(self) -> None:
        before, after = self.pair(RELEASE_INDEX)
        old, new = before.splitlines(), after.splitlines()
        added = [line for line in new if line not in old]
        if [line for line in old if line not in new] or len(added) != 1 or not added[0].startswith(f"| [{self.report.tag}]({self.report.tag}.md) |"):
            self.refuse(f"{RELEASE_INDEX} may only gain the row of {self.report.tag}")

    def composer(self, path: str) -> None:
        before, after = self.pair(path)
        try:
            (old, old_rest), (new, new_rest) = composer_packages(before), composer_packages(after)
        except (ValueError, KeyError, TypeError):
            self.refuse(f"{path} is not a Composer lockfile")
            return
        if old_rest != new_rest:
            self.refuse(f"{path} changed more than its packages (for example content-hash), so composer.json changed")
        moved = {n: (old.get(n, {}).get("version"), new.get(n, {}).get("version")) for n in set(old) | set(new) if old.get(n) != new.get(n)}
        allowed = self.closure(self.named("composer"), lambda name: composer_requires(new.get(name, {})))
        self.settle(path, moved, allowed)

    def npm(self, path: str) -> None:
        before, after = self.pair(path)
        try:
            (old, old_rest), (new, new_rest) = npm_packages(before), npm_packages(after)
        except (ValueError, TypeError, AttributeError):
            self.refuse(f"{path} is not an npm lockfile")
            return
        if old_rest != new_rest or old.get("") != new.get(""):
            self.refuse(f"{path} changed more than its packages, so package.json changed")
        changed = [p for p in (set(old) | set(new)) - {""} if old.get(p) != new.get(p)]
        moved = {npm_name(p): (old.get(p, {}).get("version"), new.get(p, {}).get("version")) for p in changed}
        for p in changed:
            if (new.get(p) or old.get(p) or {}).get("dev"):
                self.refuse(f"{path}: {npm_name(p)} is a development dependency that is not shipped")
        by_name: dict[str, set[str]] = {}
        for p, entry in new.items():
            by_name.setdefault(npm_name(p), set()).update((entry.get("dependencies") or {}).keys())
        allowed = self.closure(self.named("npm"), lambda name: by_name.get(name, set()))
        self.settle(path, moved, allowed)

    def go(self, path: str) -> None:
        before, after = self.pair(path)
        (old, old_other), (new, new_other) = go_requires(before), go_requires(after)
        if old_other != new_other:
            self.refuse(f"{path} changed more than its require lines")
        moved = {m: (old.get(m, (None,))[0], new.get(m, (None,))[0]) for m in set(old) | set(new) if old.get(m) != new.get(m)}
        named = self.named("go")
        extra = [m for m in moved if m.lower() not in named]
        for module in extra:
            if not (new.get(module) or old.get(module) or ("", False))[1]:
                self.refuse(f"{path}: {module} is a direct requirement that no recorded advisory names")
        if named & {m.lower() for m in moved} and len(extra) > GO_MOVED_WITH_LIMIT:
            self.refuse(f"{path}: {len(extra)} modules moved with the named ones; at most {GO_MOVED_WITH_LIMIT} may")
        if moved and not named & {m.lower() for m in moved}:
            self.refuse(f"{path}: {', '.join(sorted(moved))} moved, but no recorded advisory names a module of this file")
        self.report.moved[path] = moved

    def gosum(self, path: str) -> None:
        before, after = self.pair(path)
        old, new = go_sum_modules(before), go_sum_modules(after)
        changed = {m for m in set(old) | set(new) if old.get(m) != new.get(m)}
        go_mod = path[: -len("go.sum")] + "go.mod"
        mod_before, mod_after = self.pair(go_mod)
        allowed = {m for m, change in ((m, (go_requires(mod_before)[0].get(m), go_requires(mod_after)[0].get(m))) for m in changed) if change[0] != change[1]}
        allowed |= self.named("go")
        for module in sorted(changed):
            if module.lower() not in {a.lower() for a in allowed}:
                self.refuse(f"{path}: {module} changed, but neither go.mod nor a recorded advisory moved it")

    def closure(self, start: set[str], requires: Any) -> set[str]:
        seen, todo = set(), list(start)
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            todo.extend(requires(name) - seen)
        return seen

    def settle(self, path: str, moved: dict[str, tuple[str | None, str | None]], allowed: set[str]) -> None:
        self.report.moved[path] = moved
        named = self.named(LOCKFILES[path])
        if moved and not named & set(moved):
            self.refuse(f"{path}: {', '.join(sorted(moved)[:5])} moved, but no recorded advisory names a package of this file")
        for name in sorted(set(moved) - allowed):
            self.refuse(f"{path}: {name} moved, but no recorded advisory names it or a package that depends on it")

    def images(self, path: str) -> None:
        before, after = self.pair(path)
        old, new = before.splitlines(), after.splitlines()
        if len(old) != len(new):
            self.refuse(f"{path} gained or lost lines; only image references may change")
            return
        named = self.named("image")
        for number, (a, b) in enumerate(zip(old, new), start=1):
            if a == b:
                continue
            pair = self.image_lines(path, a, b)
            if pair is None:
                self.refuse(f"{path}:{number} changed a line that is not an image reference")
                continue
            reason = image_move_allowed(*pair)
            if reason:
                self.refuse(f"{path}:{number}: {reason}")
            elif (repository := (image_parts(pair[0]) or ("",))[0]) not in named:
                self.refuse(f"{path}:{number}: {repository} moved, but no recorded advisory names it")
            else:
                self.report.images[f"{path}:{number}"] = pair
        if path == COMPOSE:
            try:
                old_services = (yaml.safe_load(before) or {}).get("services", {})
                new_services = (yaml.safe_load(after) or {}).get("services", {})
            except yaml.YAMLError:
                self.refuse(f"{path} is not valid YAML")
                return
            strip = lambda services: {name: {k: v for k, v in (svc or {}).items() if k != "image"} for name, svc in services.items()}
            if strip(old_services) != strip(new_services):
                self.refuse(f"{path} changed more than image references")

    def mirror(self, path: str) -> None:
        """A mirror file may change only where it repeats an image move this patch already made in a production file."""
        moves = sorted(set(self.report.images.values()), key=lambda pair: -len(pair[0]))
        before, after = self.pair(path)
        old, new = before.splitlines(), after.splitlines()
        if len(old) != len(new):
            self.refuse(f"{path} gained or lost lines; only image references may change")
            return
        for number, (a, b) in enumerate(zip(old, new), start=1):
            if a == b:
                continue
            moved = a
            for source, target in moves:
                moved = moved.replace(source, target)
            if moved != b:
                self.refuse(f"{path}:{number} changed more than the image moves of the production files")

    @staticmethod
    def image_lines(path: str, a: str, b: str) -> tuple[str, str] | None:
        if path == COMPOSE:
            prefix = re.compile(r"^(\s*image:\s*)(\S+)\s*$")
            ma, mb = prefix.match(a), prefix.match(b)
            if ma and mb and ma.group(1) == mb.group(1) and "${" not in a + b:
                return ma.group(2), mb.group(2)
            return None
        fa, fb = FROM_LINE.match(a), FROM_LINE.match(b)
        if fa and fb and fa.group("flags") == fb.group("flags") and fa.group("alias") == fb.group("alias") and "$" not in a + b:
            return fa.group("image"), fb.group("image")
        return None


def check(repo: Path, base: str, head: str, tag: str) -> PatchReport:
    """Check the change from `base` to `head` for the security patch `tag`. Executes nothing from either revision."""
    checker = _Check(repo, base, head, tag)
    report = checker.run()
    if report.base and report.base != base.removeprefix("refs/tags/"):
        report.violations.append(f"The release notes name {report.base} as the base, not {base.removeprefix('refs/tags/')}")
    return report
