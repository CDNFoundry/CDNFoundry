"""Real git repositories with SSH-signed tags and throwaway keys, and a fake GitHub that serves release assets.

Nothing here contacts a network or uses a real signing key.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

COMPONENTS = ("core", "web", "edge-control", "edge-runtime", "edge-agent", "edge-gateway", "mmdb-updater")
REPOSITORY = "CDNFoundry/CDNFoundry"


def git(repo: Path, *args: str, **env: str) -> str:
    import os

    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False,
                            env={**os.environ, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
                                 "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test", **env})
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr}")
    return result.stdout.strip()


def ssh_key(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    key = folder / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)], check=True)
    return key


def public(key: Path) -> str:
    return " ".join(key.with_suffix(".pub").read_text().split()[:2])


@dataclass
class SignedRepo:
    path: Path
    owner: Path
    project: Path
    stranger: Path
    keys: dict[str, Path] = field(default_factory=dict)

    def signers(self, *, project: bool = True) -> str:
        lines = [f'release-owner namespaces="git" {public(self.owner)}']
        if project:
            lines.append(f'security-patches namespaces="git" {public(self.project)}')
        return "\n".join(lines) + "\n"

    def write(self, path: str, text: str) -> None:
        file = self.path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def commit(self, message: str) -> str:
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.path, "rev-parse", "HEAD")

    def tag(self, name: str, *, key: Path | None = None, annotated: bool = True, ref: str = "HEAD") -> None:
        if key is None:
            git(self.path, "tag", *(["-a", "-m", name] if annotated else []), name, ref)
        else:
            git(self.path, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", "tag", "-s", "-m", name, name, ref)

    def notes(self, tag: str, *, base: str | None = None, fixes: list[dict[str, Any]] | None = None) -> None:
        head = f"title: CDNFoundry {tag} release notes\ndescription: Fixture release.\n"
        if base:
            fixes = fixes if fixes is not None else [{"id": "GHSA-aaaa-bbbb-cccc", "ecosystem": "composer", "package": "vendor/library",
                                                     "from": "1.0.0", "to": "1.0.1"}]
            head += "security_patch:\n  base: " + base + "\n  fixes: " + json.dumps(fixes) + "\n"
        self.write(f"docs/operations/releases/{tag}.md", f"---\n{head}---\n\n# CDNFoundry {tag}\n")


def signed_repo(tmp: Path) -> SignedRepo:
    keys = tmp / "keys"
    repo = SignedRepo(tmp / "repo", ssh_key(keys, "owner"), ssh_key(keys, "project"), ssh_key(keys, "stranger"))
    repo.path.mkdir(parents=True)
    git(repo.path, "init", "-q", "-b", "main")
    repo.write("security/allowed_signers", repo.signers())
    repo.write("VERSION", "1.0.0\n")
    return repo


def ci_manifest(tag: str, commit: str, *, digest: str = "a", images: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {"schema_version": 1, "release_version": tag, "source_commit": commit, "created_at": "2026-12-14T00:00:00Z",
            "workflow_run_id": "1", "database_migration": "2026_01_01_000000_fixture",
            "images": images if images is not None else [
                {"component": c, "image": f"ghcr.io/cdnfoundry/cdnfoundry-{c}@sha256:{digest * 64}"} for c in COMPONENTS]}


class FakeGitHub:
    """Serves `releases/tags/<tag>` and the two assets like api.github.com does."""

    def __init__(self) -> None:
        self.releases: dict[str, dict[str, Any]] = {}
        self.assets: dict[str, bytes] = {}
        self.asked: list[str] = []

    def publish(self, tag: str, manifest: dict[str, Any] | None, *, bundle: bool = True, draft: bool = False, prerelease: bool = False) -> None:
        assets = []
        if manifest is not None:
            for name, body in (("release-manifest.json", json.dumps(manifest).encode()), ("release-manifest.sigstore.json", b'{"bundle": true}')):
                if name.endswith("sigstore.json") and not bundle:
                    continue
                url = f"https://api.github.com/repos/{REPOSITORY}/releases/assets/{len(self.assets) + 1}"
                self.assets[url] = body
                assets.append({"name": name, "url": url})
        self.releases[tag] = {"tag_name": tag, "draft": draft, "prerelease": prerelease, "assets": assets}

    def __call__(self, url: str, _accept: str) -> bytes:
        self.asked.append(url)
        if url in self.assets:
            return self.assets[url]
        prefix = f"https://api.github.com/repos/{REPOSITORY}/releases/tags/"
        if url.startswith(prefix) and url[len(prefix):] in self.releases:
            return json.dumps(self.releases[url[len(prefix):]]).encode()
        raise FileNotFoundError(url)


class FakeCosign:
    """Stands in for `docker run cosign verify-blob`; accepts only the identity it was told is the signer."""

    def __init__(self, signer_ref: str | None = None) -> None:
        self.signer_ref = signer_ref
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], **_options: Any) -> subprocess.CompletedProcess:
        self.calls.append(command)
        identity = command[command.index("--certificate-identity") + 1]
        ok = self.signer_ref is None or identity.endswith("@" + self.signer_ref)
        return subprocess.CompletedProcess(command, 0 if ok else 1, "Verified OK" if ok else "", "" if ok else "none of the expected identities matched")
