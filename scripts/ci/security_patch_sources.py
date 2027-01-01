"""Where the daily security patch run reads facts: GitHub, OSV, Packagist, image registries, and Trivy.

Every source is untrusted input with a bounded answer. A source that cannot be reached is recorded as not answering, so
the day's result becomes "not fully checked", never "no fixes". Tests and the fixture dry run replace these classes with
fakes that read a local file.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAXIMUM_ANSWER_BYTES = 8 * 1024 * 1024
TRIVY_IMAGE = "aquasec/trivy:0.66.0@sha256:086971aaf400beebd94e8300fd8ea623774419597169156cec56eec5b00dfb1e"
SEVERITIES = ("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL")
OSV_ECOSYSTEMS = {"composer": "Packagist", "npm": "npm", "go": "Go"}
GITHUB_ECOSYSTEMS = {"composer": "composer", "npm": "npm", "go": "go"}
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class SourceUnavailable(Exception):
    """A source did not answer; the run records it and does not claim the day was checked."""


# What a source that is down, or answers with something else than it documents, raises.
UNREADABLE = (SourceUnavailable, FileNotFoundError, ValueError, KeyError, TypeError)


def request(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None, method: str | None = None,
            timeout: int = 60) -> tuple[bytes, dict[str, str]]:
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": "cdnfoundry-security-patches", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read(MAXIMUM_ANSWER_BYTES + 1)
            answered = {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FileNotFoundError(url) from exc
        raise SourceUnavailable(f"{urllib.parse.urlsplit(url).hostname} answered {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise SourceUnavailable(f"{urllib.parse.urlsplit(url).hostname} could not be reached: {exc}") from exc
    if len(body) > MAXIMUM_ANSWER_BYTES:
        raise SourceUnavailable(f"{urllib.parse.urlsplit(url).hostname} answered with too much data")
    return body, answered


def severity_word(severity: str) -> str:
    """One word per severity: GitHub and OSV also write MODERATE for MEDIUM. A word nobody knows is UNKNOWN."""
    word = severity.upper().replace("MODERATE", "MEDIUM")
    return word if word in SEVERITIES else "UNKNOWN"


def severity_at_least(severity: str, minimum: str) -> bool:
    return SEVERITIES.index(severity_word(severity)) >= SEVERITIES.index(severity_word(minimum))


# -- versions -----------------------------------------------------------------------------------------------------------

def version_key(version: str) -> tuple[tuple[int, Any], ...]:
    """A comparison key for package versions: numbers compare as numbers, a prerelease sorts before its release."""
    text = version.lstrip("vV").split("+", 1)[0]
    main, _, pre = text.partition("-")
    parts: list[tuple[int, Any]] = [(1, int(p)) if p.isdigit() else (0, p) for p in main.split(".")]
    parts += [(1, 0)] * (4 - len(parts)) if len(parts) < 4 else []
    parts.append((1, "") if not pre else (0, pre))
    return tuple(parts)


def major(version: str) -> str:
    return version.lstrip("vV").split(".", 1)[0]


@dataclass
class Advisory:
    id: str
    ecosystem: str
    package: str
    severity: str
    fixed: list[str]
    url: str
    aliases: list[str] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.severity = severity_word(self.severity)


# -- GitHub ---------------------------------------------------------------------------------------------------------------

class GitHub:
    """Read-only GitHub API access for detection. The token, when given, is the workflow's read-only token."""

    def __init__(self, repository: str, token: str | None = None) -> None:
        self.repository, self.token = repository, token

    def get(self, path: str, accept: str = "application/vnd.github+json") -> Any:
        headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28", **({"Authorization": f"Bearer {self.token}"} if self.token else {})}
        body, _ = request(f"https://api.github.com{path}", headers=headers)
        return json.loads(body) if accept.endswith("json") else body

    def release(self, tag: str) -> dict[str, Any] | None:
        try:
            return self.get(f"/repos/{self.repository}/releases/tags/{tag}")
        except FileNotFoundError:
            return None

    def asset(self, url: str) -> bytes:
        return self.get(url.removeprefix("https://api.github.com"), "application/octet-stream")

    def tag_verification(self, tag: str) -> tuple[str, bool, str]:
        """(object type, verified, reason) GitHub reports for a tag ref."""
        try:
            ref = self.get(f"/repos/{self.repository}/git/ref/tags/{tag}")
        except FileNotFoundError:
            return "missing", False, "no such tag"
        if ref["object"]["type"] != "tag":
            return ref["object"]["type"], False, "lightweight tag"
        verification = self.get(f"/repos/{self.repository}/git/tags/{ref['object']['sha']}").get("verification") or {}
        return "tag", bool(verification.get("verified")), str(verification.get("reason", ""))

    def advisories(self, ecosystem: str, packages: dict[str, str]) -> list[Advisory]:
        """Reviewed GitHub advisories that affect any of these exact package versions."""
        found: list[Advisory] = []
        names = sorted(packages)
        for start in range(0, len(names), 40):
            affects = ",".join(f"{n}@{packages[n]}" for n in names[start:start + 40])
            query = urllib.parse.urlencode({"ecosystem": GITHUB_ECOSYSTEMS[ecosystem], "affects": affects, "per_page": 100, "type": "reviewed"})
            for advisory in self.get(f"/advisories?{query}"):
                for vulnerability in advisory.get("vulnerabilities") or []:
                    package = (vulnerability.get("package") or {}).get("name", "")
                    if package in packages:
                        patched = vulnerability.get("first_patched_version")
                        found.append(Advisory(advisory["ghsa_id"], ecosystem, package, str(advisory.get("severity", "unknown")).upper(),
                                              [patched] if patched else [], advisory.get("html_url", ""),
                                              [i for i in [advisory.get("cve_id")] if i], {"GitHub Advisory Database"}))
        return found


# -- OSV ----------------------------------------------------------------------------------------------------------------------

class Osv:
    def __init__(self, limit: int = 300) -> None:
        self.limit = limit

    def advisories(self, ecosystem: str, packages: dict[str, str]) -> list[Advisory]:
        names = sorted(packages)
        ids: dict[str, set[str]] = {}
        for start in range(0, len(names), 500):
            queries = [{"package": {"name": n, "ecosystem": OSV_ECOSYSTEMS[ecosystem]}, "version": packages[n].lstrip("v") if ecosystem != "go" else packages[n]}
                       for n in names[start:start + 500]]
            body, _ = request("https://api.osv.dev/v1/querybatch", data=json.dumps({"queries": queries}).encode(), headers={"Content-Type": "application/json"})
            for name, result in zip(names[start:start + 500], json.loads(body).get("results", [])):
                for vuln in result.get("vulns") or []:
                    ids.setdefault(vuln["id"], set()).add(name)
        found: list[Advisory] = []
        for vuln_id in sorted(ids)[: self.limit]:
            detail = json.loads(request(f"https://api.osv.dev/v1/vulns/{urllib.parse.quote(vuln_id)}")[0])
            severity = str((detail.get("database_specific") or {}).get("severity", "UNKNOWN")).upper()
            for affected in detail.get("affected") or []:
                package = (affected.get("package") or {}).get("name")
                if package not in ids[vuln_id]:
                    continue
                fixed = [event["fixed"] for r in affected.get("ranges") or [] for event in r.get("events") or [] if "fixed" in event]
                found.append(Advisory(vuln_id, ecosystem, package, severity, fixed, f"https://osv.dev/vulnerability/{vuln_id}",
                                      list(detail.get("aliases") or []), {"OSV"}))
        return found


# -- Packagist ----------------------------------------------------------------------------------------------------------------

STABLE = re.compile(r"v?\d+(\.\d+)*")


def affects(constraint: str, version: str) -> bool:
    """Whether a Composer constraint such as ">=2.6.0,<2.11.1|>=3.0,<3.0.4" or ">=3.4.0,<=5.16.0" holds `version`."""
    compare = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, "<": lambda a, b: a < b,
               "!=": lambda a, b: a != b, "=": lambda a, b: a == b, "==": lambda a, b: a == b, "": lambda a, b: a == b}
    for part in re.split(r"\s*\|\|?\s*", constraint.strip()):
        terms = re.findall(r"(>=|<=|!=|==|>|<|=|)\s*(v?\d[^\s,]*)", part)
        if part == "*" or terms and all(compare[op](version_key(version), version_key(bound)) for op, bound in terms):
            return True
    return False


class Packagist:
    """The advisory feed `composer audit` reads, and the releases Packagist offers. The feed can hold an advisory days
    before GitHub reviews it, or one GitHub never lists."""

    def __init__(self) -> None:
        self._releases: dict[str, list[str]] = {}

    def releases(self, package: str) -> list[str]:
        """Every stable version Packagist offers. A package it cannot list is a source that did not answer."""
        if package not in self._releases:
            if not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", package):
                raise SourceUnavailable(f"{package!r} is not a Packagist package name")
            try:
                body, _ = request(f"https://repo.packagist.org/p2/{package}.json")
                # The minified format drops unchanged keys between entries; the version differs in each, so it is always there.
                versions = [str(entry["version"]) for entry in json.loads(body)["packages"][package]]
            except (FileNotFoundError, ValueError, KeyError, TypeError) as exc:
                raise SourceUnavailable(f"repo.packagist.org did not list the releases of {package}") from exc
            self._releases[package] = [v for v in versions if STABLE.fullmatch(v)]
        return self._releases[package]

    def releases_without(self, package: str, constraint: str, current: str) -> list[str]:
        """Stable releases newer than `current` that an advisory with this affected range does not hold, oldest first.
        The CI audit (dependency_audit.py) and the daily planner both decide "can this be fixed" with this list, so a
        range that ends in "<=" and names no fixed version is answered the same way by both."""
        return sorted((v for v in self.releases(package) if version_key(v) > version_key(current) and not affects(constraint, v)), key=version_key)

    def advisories(self, ecosystem: str, packages: dict[str, str]) -> list[Advisory]:
        if ecosystem != "composer":
            return []
        body, _ = request("https://packagist.org/api/security-advisories/", data=urllib.parse.urlencode([("packages[]", n) for n in sorted(packages)]).encode())
        answer = json.loads(body).get("advisories")
        found: list[Advisory] = []
        # PHP writes an empty map as [].
        for name, entries in (answer if isinstance(answer, dict) else {}).items():
            for entry in entries if name in packages else []:
                constraint = str(entry.get("affectedVersions", ""))
                if not affects(constraint, packages[name]):
                    continue
                fixed = self.releases_without(name, constraint, packages[name])
                known = [str(s.get("remoteId")) for s in entry.get("sources") or [] if str(s.get("remoteId", "")).startswith("GHSA-")]
                names = [*known, entry["advisoryId"], *([entry["cve"]] if entry.get("cve") else [])]
                found.append(Advisory(names[0], ecosystem, name, str(entry.get("severity") or "UNKNOWN"), fixed, entry.get("link") or "", names[1:], {"Packagist"}))
        return found


# -- registries and Trivy ---------------------------------------------------------------------------------------------------------

def split_image(reference: str) -> tuple[str, str, str | None, str | None]:
    """(registry host, repository path, tag, digest) of an image reference; Docker Hub names get their full path."""
    name, _, digest = reference.partition("@")
    host, _, rest = name.partition("/")
    if not rest or ("." not in host and ":" not in host and host != "localhost"):
        host, rest = "registry-1.docker.io", name if "/" in name else f"library/{name}"
    path, _, tag = rest.partition(":")
    return host, path, tag or None, digest or None


class Registry:
    """Anonymous, read-only access to Docker Hub, GHCR and Quay: tag lists and manifest digests."""

    TOKENS = {"registry-1.docker.io": "https://auth.docker.io/token?service=registry.docker.io&scope=repository:{path}:pull",
              "ghcr.io": "https://ghcr.io/token?scope=repository:{path}:pull",
              "quay.io": "https://quay.io/v2/auth?service=quay.io&scope=repository:{path}:pull"}
    ACCEPT = ("application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, "
              "application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json")

    PAGES = 100

    def _token(self, host: str, path: str) -> str:
        if host not in self.TOKENS:
            raise SourceUnavailable(f"{host} is not a registry this run can read")
        return json.loads(request(self.TOKENS[host].format(path=path))[0])["token"]

    def digest(self, reference: str) -> str | None:
        host, path, tag, digest = split_image(reference)
        try:
            _, headers = request(f"https://{host}/v2/{path}/manifests/{digest or tag or 'latest'}", method="HEAD",
                                 headers={"Authorization": f"Bearer {self._token(host, path)}", "Accept": self.ACCEPT})
        except FileNotFoundError:
            return None
        found = headers.get("docker-content-digest", "")
        return found if DIGEST.match(found) else None

    def tags(self, reference: str) -> list[str]:
        """Every tag of the repository. A registry answers in pages and names the next one in the Link header: reading only the
        first hides the newest versions of every image with a long history."""
        host, path, _tag, _digest = split_image(reference)
        authorization = {"Authorization": f"Bearer {self._token(host, path)}"}
        url, found = f"https://{host}/v2/{path}/tags/list?n=1000", []
        for _page in range(self.PAGES):
            body, headers = request(url, headers=authorization)
            found += [str(t) for t in json.loads(body).get("tags") or []]
            following = re.search(r'<([^>]+)>;\s*rel="?next"?', headers.get("link", ""))
            if not following:
                return found
            # The token is only for this registry, so a link to another host is not followed.
            url = urllib.parse.urljoin(url, following[1])
            if urllib.parse.urlsplit(url)[:2] != ("https", host):
                raise SourceUnavailable(f"{host} named a next page of {path} on another host")
        raise SourceUnavailable(f"{host} lists more than {self.PAGES} pages of tags for {path}")


class Trivy:
    """Scan an image with the pinned Trivy image, as the CI scan gate does."""

    def __init__(self, cache: Path | None = None) -> None:
        self.cache = cache or Path(tempfile.gettempdir()) / "cdnf-security-patches-trivy"

    def scan(self, reference: str) -> list[dict[str, Any]]:
        self.cache.mkdir(parents=True, exist_ok=True)
        try:
            result = subprocess.run(["docker", "run", "--rm", "-v", f"{self.cache}:/root/.cache", TRIVY_IMAGE, "image", "--quiet", "--scanners", "vuln",
                                     "--format", "json", "--exit-code", "0", reference], capture_output=True, text=True, check=False, timeout=1200,
                                    env={**os.environ})
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceUnavailable(f"Trivy could not scan {reference}: {exc}") from exc
        if result.returncode != 0:
            raise SourceUnavailable(f"Trivy could not scan {reference}: {result.stderr.strip()[-200:]}")
        findings = []
        for section in json.loads(result.stdout).get("Results") or []:
            for vuln in section.get("Vulnerabilities") or []:
                findings.append({"id": vuln["VulnerabilityID"], "package": vuln.get("PkgName", ""), "installed": vuln.get("InstalledVersion", ""),
                                 "fixed": vuln.get("FixedVersion") or "", "severity": str(vuln.get("Severity", "UNKNOWN")).upper(),
                                 "url": vuln.get("PrimaryURL") or f"https://avd.aquasec.com/nvd/{vuln['VulnerabilityID'].lower()}",
                                 "class": section.get("Class", "")})
        return findings
