#!/usr/bin/env python3
"""The dependency advisory gate of CI, without a hand-written ignore list.

Usage: dependency_audit.py composer|npm|docs

An advisory at or above the audit's level fails the check when a release without it can be installed: a newer stable
version in the same major version. An advisory with no such release is shown as a warning and in the step summary, and
passes. An audit that did not run, an answer that cannot be read, or a registry that does not answer fails: it is never
reported as clean. Abandoned and filtered packages fail as they do for `composer audit` itself.

With CDNF_SECURITY_REPORT_ONLY set, findings only warn: CI sets it on security patch branches and patch tags, which can
hold no more than the daily run could install.

Exit 0: nothing to do now. Exit 1: install a fix. Exit 2: the audit could not be made.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import security_patch_sources as sources  # noqa: E402

NPM_SEVERITIES = ("info", "low", "moderate", "high", "critical")


@dataclass(frozen=True)
class Audit:
    folder: str
    command: tuple[str, ...]
    # The lowest npm severity that counts; Composer counts every advisory.
    level: str = ""


AUDITS = {
    "composer": Audit("core", ("composer", "audit", "--locked", "--no-interaction", "--format=json")),
    "npm": Audit("core", ("npm", "audit", "--omit=dev", "--audit-level=moderate", "--json"), "moderate"),
    "docs": Audit("docs", ("npm", "audit", "--audit-level=high", "--json"), "high"),
}


class AuditFailed(Exception):
    """The audit could not be made or read."""


@dataclass
class Finding:
    package: str
    version: str
    advisory: str
    severity: str
    url: str
    # Empty when a release without the advisory can be installed.
    reason: str = ""


def run(audit: Audit, root: Path) -> tuple[int, Any]:
    name = " ".join(audit.command[:2])
    try:
        result = subprocess.run(audit.command, cwd=root / audit.folder, capture_output=True, text=True, check=False, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AuditFailed(f"{name} did not run: {exc}") from exc
    detail = (result.stderr or result.stdout).strip()[-400:]
    if result.returncode not in (0, 1):
        raise AuditFailed(f"{name} did not finish (exit {result.returncode}): {detail}")
    try:
        return result.returncode, json.loads(result.stdout)
    except ValueError as exc:
        raise AuditFailed(f"{name} gave no readable answer (exit {result.returncode}): {detail}") from exc


def composer_findings(root: Path, code: int, answer: Any, packagist: sources.Packagist) -> tuple[list[Finding], list[str]]:
    """Findings, and the problems that fail whatever has a fix."""
    if not isinstance(answer, dict) or "advisories" not in answer or "abandoned" not in answer:
        raise AuditFailed("composer audit answered in a form this check does not know")
    if answer.get("unreachable-repositories"):
        raise AuditFailed(f"composer audit could not reach: {answer['unreachable-repositories']}")
    lock = json.loads((root / "core/composer.lock").read_text(encoding="utf-8"))
    installed = {str(p["name"]).lower(): str(p["version"]) for key in ("packages", "packages-dev") for p in lock.get(key) or []}
    findings: list[Finding] = []
    listed = 0
    # PHP writes an empty map as []. An ignore entry in composer.json changes nothing: its advisories are judged too.
    for key in ("advisories", "ignored-advisories"):
        for name, entries in (answer.get(key) or {}).items():
            current = installed.get(name.lower())
            if current is None:
                raise AuditFailed(f"composer audit names {name}, which core/composer.lock does not hold")
            for entry in entries.values() if isinstance(entries, dict) else entries:
                listed += 1
                constraint = str(entry.get("affectedVersions", ""))
                if not sources.affects(constraint, current):
                    raise AuditFailed(f"The affected range {constraint!r} of {name} cannot be read: it does not hold the installed {current}")
                try:
                    fixed = packagist.releases_without(name.lower(), constraint, current)
                except sources.SourceUnavailable as exc:
                    raise AuditFailed(str(exc)) from exc
                finding = Finding(name, current, str(entry.get("advisoryId", "")), str(entry.get("severity") or "unknown"), str(entry.get("link") or ""))
                if not any(sources.major(v) == sources.major(current) for v in fixed):
                    finding.reason = f"fixed only in the new major version {sources.major(fixed[0])}" if fixed else "no fixed release yet"
                findings.append(finding)
    problems = []
    config = json.loads((root / "core/composer.json").read_text(encoding="utf-8")).get("config") or {}
    if answer["abandoned"] and (config.get("audit") or {}).get("abandoned") != "report":
        problems += [f"{name} is abandoned" + (f"; use {other} instead" if other else "") for name, other in sorted(answer["abandoned"].items())]
    problems += [f"{name} is on a Composer filter list" for name in sorted(answer.get("filter") or {})]
    if code == 1 and not listed and not problems and not answer["abandoned"]:
        raise AuditFailed("composer audit failed without saying why")
    return findings, problems


def npm_findings(root: Path, audit: Audit, code: int, answer: Any) -> list[Finding]:
    if not isinstance(answer, dict) or "error" in answer or not isinstance(answer.get("vulnerabilities"), dict) or "metadata" not in answer:
        message = answer.get("message") if isinstance(answer, dict) else None
        raise AuditFailed(f"npm audit did not answer: {message or 'unknown form'}")
    locked = json.loads((root / audit.folder / "package-lock.json").read_text(encoding="utf-8")).get("packages") or {}
    lowest = NPM_SEVERITIES.index(audit.level)
    # A severity nobody knows counts.
    counts = lambda severity: severity not in NPM_SEVERITIES or NPM_SEVERITIES.index(severity) >= lowest
    findings: list[Finding] = []
    for name, entry in sorted(answer["vulnerabilities"].items()):
        severity = str(entry.get("severity"))
        if not counts(severity):
            continue
        fix = entry.get("fixAvailable")
        if fix is True or isinstance(fix, dict) and fix.get("isSemVerMajor") is False:
            reason = ""
        elif fix is False:
            reason = "no fixed release yet"
        elif isinstance(fix, dict) and fix.get("isSemVerMajor") is True:
            of = "" if fix.get("name") == name else f" of {fix.get('name')}"
            reason = f"fixed only in the new major version {fix.get('version')}{of}"
        else:
            raise AuditFailed(f"npm audit does not say whether {name} can be fixed")
        version = ", ".join(sorted({str((locked.get(node) or {}).get("version", "?")) for node in entry.get("nodes") or []})) or "?"
        via = entry.get("via") or []
        own = [v for v in via if isinstance(v, dict) and counts(str(v.get("severity")))]
        for advisory in own:
            url = str(advisory.get("url", ""))
            findings.append(Finding(name, version, url.rsplit("/", 1)[-1] or str(advisory.get("title", "")), str(advisory.get("severity")), url, reason))
        if not own:
            through = ", ".join(sorted(v if isinstance(v, str) else str(v.get("name")) for v in via))
            findings.append(Finding(name, version, f"through {through}", severity, "", reason))
    if code == 1 and not findings:
        raise AuditFailed("npm audit failed without naming an advisory at its level")
    return findings


def command_text(text: str) -> str:
    """Advisory text is untrusted: it must not start a second workflow command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|").replace("<", "&lt;")


def report(name: str, findings: list[Finding], problems: list[str], report_only: bool = False) -> str:
    """Print the annotations and return the step summary."""
    open_findings = [f for f in findings if f.reason]
    for finding in findings:
        level = "warning" if finding.reason or report_only else "error"
        state = finding.reason or "a fixed release can be installed"
        line = f"{finding.package} {finding.version}: {finding.advisory} ({finding.severity}), {state}. {finding.url}"
        print(f"::{level} title=Dependency advisory::{command_text(line.strip())}")
    for problem in problems:
        print(f"::{'warning' if report_only else 'error'} title=Dependency audit::{command_text(problem)}")
    lines = [f"### Dependency audit: {name}", ""]
    if not findings and not problems:
        lines.append("No advisory at the level this check refuses.")
    if findings:
        lines += ["| Package | Version | Advisory | Severity | Link | Result |", "| --- | --- | --- | --- | --- | --- |"]
        lines += [f"| {cell(f.package)} | {cell(f.version)} | {cell(f.advisory)} | {cell(f.severity)} | {cell(f.url)} | {cell(f.reason or 'FAILS: update it')} |"
                  for f in findings]
    lines += [f"- FAILS: {cell(problem)}" for problem in problems]
    lines += ["", f"{len(findings) - len(open_findings)} with an installable fix, {len(open_findings)} without one."]
    if report_only:
        lines.append("Security patch revision: the findings above are reported and do not fail the check.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("audit", choices=sorted(AUDITS))
    name = parser.parse_args(argv).audit
    audit = AUDITS[name]
    try:
        code, answer = run(audit, root)
        if audit.command[0] == "composer":
            findings, problems = composer_findings(root, code, answer, sources.Packagist())
        else:
            findings, problems = npm_findings(root, audit, code, answer), []
        report_only = bool(os.environ.get("CDNF_SECURITY_REPORT_ONLY"))
        summary = report(name, findings, problems, report_only)
    except AuditFailed as exc:
        print(f"::error title=Dependency audit not made::{command_text(str(exc))}")
        return 2
    print(summary)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(summary)
    return 1 if not report_only and (problems or any(not f.reason for f in findings)) else 0


if __name__ == "__main__":
    sys.exit(main())
