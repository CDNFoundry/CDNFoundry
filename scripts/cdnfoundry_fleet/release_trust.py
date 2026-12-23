"""Check that a published release is what CDNFoundry released before Fleet signs it for the fleet.

Two independent proofs are required:

* the git tag is a signed annotated tag, signed by a principal in the pinned allowed signers file that may sign that
  kind of tag (the owner signs every release, the project signer only security patches);
* the release manifest attached to the GitHub release is signed keyless by the `ci.yml` workflow of the project on
  that tag, and names the commit the checkout is on.

The image digests Fleet deploys then come from that verified manifest, not from a registry tag lookup. A release
published before these proofs existed lacks some of them: that is reported by name, and only an operator override,
recorded in Fleet history, lets Fleet fall back to the registry lookup. A proof that is present but wrong is never
overridable.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from . import manifest as mf
from .common import ValidationError

REPOSITORY = "CDNFoundry/CDNFoundry"
SIGNERS_PATH = "security/allowed_signers"
OIDC_ISSUER = "https://token.actions.githubusercontent.com"
# The cosign release CI signs with, as the upstream static build for this machine, so the Fleet machine needs no Docker.
COSIGN_VERSION = "v3.0.2"
COSIGN_DOWNLOAD = f"https://github.com/sigstore/cosign/releases/download/{COSIGN_VERSION}/"
# SHA-256 of each build, from the cosign_checksums.txt of that release. A download that does not match is never run.
COSIGN_BUILDS = {
    ("linux", "amd64"): ("cosign-linux-amd64", "46dbdcb5467a3dfec2526923d0b3365e40c8d9dc00ec23d5aca3437449e8cbfd"),
    ("linux", "arm64"): ("cosign-linux-arm64", "17fd784737ca54d7d8a343c82da6c5d6dbdee971e66644d923d1b057fb97d7ed"),
    ("darwin", "amd64"): ("cosign-darwin-amd64", "0fc2b6f16b900abdfda3153b11fc435a8cbe3830e8e820fe8ad5fe4149a5b472"),
    ("darwin", "arm64"): ("cosign-darwin-arm64", "3823b044de184da21e300bc5e20dd29d3fa9243af3ba70c4a5da1712f3385d46"),
    ("windows", "amd64"): ("cosign-windows-amd64.exe", "7a137280d8686665ceb4d8565df2a0ac63f28031e014cdcae5d56891a6c8a400"),
}
MACHINES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
MAXIMUM_COSIGN_BYTES = 256 * 1024 * 1024
MANIFEST_ASSET, BUNDLE_ASSET = "release-manifest.json", "release-manifest.sigstore.json"
MAXIMUM_ASSET_BYTES = 1_048_576
# Hosts GitHub sends release data and release assets from. Any other redirect is refused.
# The Sigstore public-good trusted root (Fulcio CAs, Rekor and CT logs, timestamp authority), shipped with Fleet so
# verification works offline and never depends on tuf-repo-cdn.sigstore.dev, which some networks block. It comes from
# github.com/sigstore/root-signing targets/trusted_root.json; replace it, and this hash, when Sigstore rotates its keys.
TRUSTED_ROOT = Path(__file__).with_name("sigstore_trusted_root.json")
TRUSTED_ROOT_SHA256 = "6494e21ea73fa7ee769f85f57d5a3e6a08725eae1e38c755fc3517c9e6bc0b66"
# cosign output that means the verifier could not reach or load its trust material, not that the signature is wrong.
VERIFIER_FAILURES = ("tuf", "trusted root is required", "failed to download", "dial tcp", "no such host", "i/o timeout")
GITHUB_HOSTS = {"api.github.com", "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
STABLE = re.compile(r"^v(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$")
# What each principal of the allowed signers file may sign.
PRINCIPAL_KINDS = {"release-owner": {"release", "security-patch"}, "security-patches": {"security-patch"}}
COMPONENT_VARIABLES = {
    "core": "CDNF_CORE_IMAGE", "web": "CDNF_WEB_IMAGE", "edge-control": "CDNF_EDGE_CONTROL_IMAGE", "edge-runtime": "CDNF_EDGE_RUNTIME_IMAGE",
    "edge-agent": "CDNF_EDGE_AGENT_IMAGE", "edge-gateway": "CDNF_EDGE_GATEWAY_IMAGE", "mmdb-updater": "CDNF_MMDB_UPDATER_IMAGE",
    "lightning-stream": "CDNF_LIGHTNING_STREAM_IMAGE", "control-db": "CDNF_CONTROL_DB_IMAGE",
}
# A release published before an optional capability existed has no image for it.
OPTIONAL_COMPONENTS = {"lightning-stream", "control-db"}
IMAGE_PREFIX = "ghcr.io/cdnfoundry/cdnfoundry-"

Get = Callable[[str, str], bytes]
Run = Callable[..., subprocess.CompletedProcess]


class MissingProof(ValidationError):
    """The release lacks something Fleet now requires. Only these can be overridden, and the override is recorded."""

    def __init__(self, tag: str, missing: list[str]) -> None:
        self.tag, self.missing = tag, missing
        super().__init__(
            f"Release {tag} cannot be verified because it lacks: {'; '.join(missing)}. Releases published before verified releases "
            "existed lack these proofs. Upgrade to a newer release, or accept the release without them with "
            "--accept-unverified-release \"<reason>\"; the reason is recorded in Fleet history."
        )


class VerifierUnavailable(ValidationError):
    """The Fleet machine cannot run the signature check. The release is not at fault, and no override skips the check."""

    def __init__(self, tag: str, cause: str) -> None:
        self.tag = tag
        super().__init__(
            f"Fleet cannot check the CI signature of release {tag} on this machine: {cause}. Fleet checks it with cosign "
            f"{COSIGN_VERSION}, which it downloads from github.com once, and the Sigstore trusted root shipped in the checkout. "
            "Fix the cause and retry. --accept-unverified-release does not skip this check."
        )


def stable_version(tag: str) -> tuple[int, int, int] | None:
    """`vX.Y.Z` with numeric parts and no leading zeros; anything else (a prerelease, a branch name) is not a stable release."""
    found = STABLE.match(tag)
    return (int(found.group(1)), int(found.group(2)), int(found.group(3))) if found else None


def certificate_identity(tag: str) -> str:
    return f"https://github.com/{REPOSITORY}/.github/workflows/ci.yml@refs/tags/{tag}"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        raise ValidationError(f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()[:300]}")
    return result


def tag_commit(repo: Path, tag: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").stdout.strip()


def tag_signer(repo: Path, tag: str, signers_file: Path) -> str | None:
    """The allowed principal that signed the tag, None when it is not a signed annotated tag. A bad signature raises."""
    if _git(repo, "cat-file", "-t", f"refs/tags/{tag}", check=False).stdout.strip() != "tag":
        return None
    body = _git(repo, "cat-file", "tag", f"refs/tags/{tag}").stdout
    if "-----BEGIN SSH SIGNATURE-----" not in body and "-----BEGIN PGP SIGNATURE-----" not in body:
        return None
    result = _git(repo, "-c", f"gpg.ssh.allowedSignersFile={signers_file}", "verify-tag", "--raw", tag, check=False)
    found = re.search(r'Good "git" signature for (\S+) with', result.stderr + result.stdout)
    if result.returncode != 0 or found is None:
        raise ValidationError(f"The signature of tag {tag} is not from an allowed release signer")
    return found.group(1)


def read_at(repo: Path, ref: str, path: str) -> str | None:
    result = _git(repo, "show", f"{ref}:{path}", check=False)
    return result.stdout if result.returncode == 0 else None


def front_matter(text: str | None) -> dict[str, Any]:
    if not text or not text.startswith("---\n"):
        return {}
    head = text[4:].split("\n---\n", 1)[0]
    try:
        value = yaml.safe_load(head)
    except yaml.YAMLError:
        return {}
    return value if isinstance(value, dict) else {}


def security_patch_record(repo: Path, tag: str) -> dict[str, Any] | None:
    """The `security_patch` record in the release notes of a tag, or None for a normal release."""
    record = front_matter(read_at(repo, f"refs/tags/{tag}", f"docs/operations/releases/{tag}.md")).get("security_patch")
    return record if isinstance(record, dict) else None


def check_patch_record(tag: str, record: dict[str, Any]) -> str:
    """A security patch names its base: an earlier release in the same X.Y series. Returns the base tag."""
    version, base = stable_version(tag), stable_version(str(record.get("base", "")))
    if version is None or base is None or base[:2] != version[:2] or base[2] >= version[2]:
        raise ValidationError(f"The release notes of {tag} do not name an earlier release of the same series as its base")
    fixes = record.get("fixes")
    if not isinstance(fixes, list) or not fixes:
        raise ValidationError(f"The release notes of {tag} record no fixed advisory")
    return str(record["base"])


def check_signer_kind(tag: str, principal: str, record: dict[str, Any] | None) -> str:
    kind = "security-patch" if record is not None else "release"
    if kind not in PRINCIPAL_KINDS.get(principal, set()):
        raise ValidationError(f"Tag {tag} is a {kind.replace('-', ' ')}, which {principal} may not sign")
    return kind


def github_get(url: str, accept: str = "application/vnd.github+json") -> bytes:
    """One bounded HTTPS read from GitHub. Redirects may only go to GitHub's own release hosts."""
    from .release import _tls_context

    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "cdnfoundry-fleet", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(request, timeout=30, context=_tls_context()) as response:
            if urllib.parse.urlsplit(response.geturl()).hostname not in GITHUB_HOSTS:
                raise ValidationError(f"{url} redirected to a host that is not GitHub")
            body = response.read(MAXIMUM_ASSET_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FileNotFoundError(url) from exc
        raise ValidationError(f"GitHub answered {exc.code} for {url}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ValidationError(f"Could not reach GitHub to read {url}: {exc}") from exc
    if len(body) > MAXIMUM_ASSET_BYTES:
        raise ValidationError(f"{url} answered with more than {MAXIMUM_ASSET_BYTES} bytes")
    return body


def release_assets(tag: str, get: Get = github_get) -> tuple[dict[str, Any], dict[str, bytes]]:
    """The published GitHub release of a tag and the two manifest assets it carries (each absent when not attached)."""
    try:
        info = json.loads(get(f"https://api.github.com/repos/{REPOSITORY}/releases/tags/{tag}", "application/vnd.github+json"))
    except FileNotFoundError:
        return {}, {}
    except ValueError as exc:
        raise ValidationError(f"GitHub answered with something that is not a release for {tag}") from exc
    if not isinstance(info, dict):
        raise ValidationError(f"GitHub answered with something that is not a release for {tag}")
    assets: dict[str, bytes] = {}
    for asset in info.get("assets") or []:
        name = asset.get("name") if isinstance(asset, dict) else None
        if name in (MANIFEST_ASSET, BUNDLE_ASSET) and isinstance(asset.get("url"), str):
            url = asset["url"]
            if not url.startswith(f"https://api.github.com/repos/{REPOSITORY}/releases/assets/"):
                raise ValidationError(f"The {name} asset of {tag} is not stored with the project's release")
            assets[name] = get(url, "application/octet-stream")
    return info, assets


def cache_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "cdnfoundry-fleet"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "cdnfoundry-fleet"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def cosign_download(url: str, target: Path) -> None:
    """One bounded HTTPS download of a cosign build. Redirects may only go to GitHub's own release hosts."""
    from .release import _tls_context

    request = urllib.request.Request(url, headers={"User-Agent": "cdnfoundry-fleet"})
    with urllib.request.urlopen(request, timeout=120, context=_tls_context()) as response, target.open("wb") as out:
        if urllib.parse.urlsplit(response.geturl()).hostname not in GITHUB_HOSTS:
            raise ValidationError(f"{url} redirected to a host that is not GitHub")
        written = 0
        for block in iter(lambda: response.read(1 << 20), b""):
            written += len(block)
            if written > MAXIMUM_COSIGN_BYTES:
                raise ValidationError(f"{url} is larger than {MAXIMUM_COSIGN_BYTES} bytes")
            out.write(block)


def cosign_binary(tag: str, *, system: str | None = None, machine: str | None = None, folder: Path | None = None,
                  download: Callable[[str, Path], None] | None = None) -> Path:
    """The pinned cosign build for this machine, downloaded once into the cache and checked against its hash before every use."""
    key = ((system or platform.system()).lower(), MACHINES.get((machine or platform.machine()).lower(), (machine or platform.machine()).lower()))
    if key not in COSIGN_BUILDS:
        raise VerifierUnavailable(tag, f"cosign {COSIGN_VERSION} has no build for {key[0]} on {key[1]}")
    name, expected = COSIGN_BUILDS[key]
    folder = folder or cache_dir()
    binary = folder / f"{COSIGN_VERSION}-{name}"
    if binary.is_file() and _sha256(binary) == expected:
        return binary
    folder.mkdir(parents=True, exist_ok=True)
    partial = binary.with_name(binary.name + ".partial")
    try:
        (download or cosign_download)(COSIGN_DOWNLOAD + name, partial)
        if _sha256(partial) != expected:
            raise VerifierUnavailable(tag, f"the downloaded {name} does not match its pinned SHA-256, so Fleet did not run it")
        partial.chmod(0o755)
        os.replace(partial, binary)
    except VerifierUnavailable:
        raise
    except (ValidationError, urllib.error.URLError, OSError) as exc:
        raise VerifierUnavailable(tag, f"cosign {COSIGN_VERSION} could not be downloaded: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)
    return binary


def verify_bundle(manifest: bytes, bundle: bytes, tag: str, run: Run = subprocess.run, binary: str | None = None) -> None:
    """Check the keyless Sigstore signature CI made over the manifest, for the project's ci.yml on this tag."""
    if binary is None:
        binary = str(cosign_binary(tag)) if run is subprocess.run else "cosign"
    if not TRUSTED_ROOT.is_file() or _sha256(TRUSTED_ROOT) != TRUSTED_ROOT_SHA256:
        raise VerifierUnavailable(tag, f"the Sigstore trusted root {TRUSTED_ROOT.name} in the checkout is missing or altered")
    with tempfile.TemporaryDirectory(prefix="cdnf-release-") as folder:
        Path(folder, MANIFEST_ASSET).write_bytes(manifest)
        Path(folder, BUNDLE_ASSET).write_bytes(bundle)
        try:
            result = run([binary, "verify-blob", "--trusted-root", str(TRUSTED_ROOT), "--bundle", str(Path(folder, BUNDLE_ASSET)), "--certificate-identity", certificate_identity(tag),
                          "--certificate-oidc-issuer", OIDC_ISSUER, str(Path(folder, MANIFEST_ASSET))],
                         capture_output=True, text=True, check=False, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VerifierUnavailable(tag, f"cosign could not run: {exc}") from exc
    output = (result.stderr or result.stdout).strip()
    if result.returncode != 0 and any(marker in output.lower() for marker in VERIFIER_FAILURES):
        raise VerifierUnavailable(tag, f"cosign could not load its trust material: {output[-300:]}")
    if result.returncode != 0:
        raise ValidationError(f"The CI signature of the {tag} release manifest does not verify for {certificate_identity(tag)}: "
                              + (result.stderr or result.stdout).strip()[-300:])


def ci_images(document: dict[str, Any], tag: str) -> dict[str, str]:
    """The image of every component, from a CI release manifest, as the `CDNF_*_IMAGE` values Fleet deploys."""
    images = document.get("images")
    if not isinstance(images, list):
        raise ValidationError(f"The {tag} release manifest lists no images")
    out: dict[str, str] = {}
    for entry in images:
        component = entry.get("component") if isinstance(entry, dict) else None
        image = str(entry.get("image", "")) if isinstance(entry, dict) else ""
        repository, _, digest = image.partition("@")
        if component not in COMPONENT_VARIABLES or repository != IMAGE_PREFIX + component or not mf.DIGEST.match(digest):
            raise ValidationError(f"The {tag} release manifest lists an image that is not a pinned project image: {image[:120]}")
        if COMPONENT_VARIABLES[component] in out:
            raise ValidationError(f"The {tag} release manifest lists {component} twice")
        out[COMPONENT_VARIABLES[component]] = image
    absent = sorted(set(COMPONENT_VARIABLES) - OPTIONAL_COMPONENTS - {name for name, variable in COMPONENT_VARIABLES.items() if variable in out})
    if absent:
        raise ValidationError(f"The {tag} release manifest lacks the images of {', '.join(absent)}")
    return out


@dataclass
class PublishedRelease:
    tag: str
    commit: str
    env_images: dict[str, str]
    kind: str = "release"
    signer: str | None = None
    base: str | None = None
    fixes: list[dict[str, Any]] = field(default_factory=list)
    verified: bool = True
    missing: list[str] = field(default_factory=list)
    signers_text: str | None = None

    def summary(self) -> dict[str, Any]:
        return {"tag": self.tag, "commit": self.commit, "kind": self.kind, "signer": self.signer, "base": self.base,
                "verified": self.verified, "missing": self.missing}


def verify_published(repo: Path, tag: str, signers_file: Path | None, *, get: Get = github_get, run: Run = subprocess.run,
                     exists: Callable[[str], bool] | None = None, accept_unverified: str | None = None,
                     registry: Callable[[str, str], str] | None = None, require_checkout: bool = True) -> PublishedRelease:
    """Verify the published release `tag` against the checkout at `repo`, which must be on that tag.

    `require_checkout=False` checks a release before checking it out (Fleet's patch check); installing it checks again on the tag.
    """
    if stable_version(tag) is None:
        raise ValidationError(f"{tag} is not a stable release tag (vX.Y.Z)")
    commit = tag_commit(repo, tag)
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if require_checkout and head != commit:
        raise ValidationError(f"The checkout is not on {tag}; run `git checkout {tag}` first")
    missing: list[str] = []
    signer = kind = base = None
    record = security_patch_record(repo, tag)
    fixes: list[dict[str, Any]] = []
    if signers_file is None or not signers_file.is_file():
        missing.append(f"an allowed signers file ({SIGNERS_PATH} in the checkout)")
    else:
        signer = tag_signer(repo, tag, signers_file)
        if signer is None:
            missing.append("a signed annotated tag")
        else:
            kind = check_signer_kind(tag, signer, record)
    if record is not None:
        base = check_patch_record(tag, record)
        fixes = [fix for fix in record["fixes"] if isinstance(fix, dict)]
    info, assets = release_assets(tag, get)
    if not info:
        missing.append("a published GitHub release")
    elif info.get("draft") or info.get("prerelease"):
        raise ValidationError(f"The GitHub release of {tag} is a draft or a prerelease, not a published release")
    else:
        missing += [f"the {name} release asset" for name in (MANIFEST_ASSET, BUNDLE_ASSET) if name not in assets]
    env_images: dict[str, str] = {}
    if MANIFEST_ASSET in assets:
        try:
            document = json.loads(assets[MANIFEST_ASSET])
        except ValueError as exc:
            raise ValidationError(f"The {tag} release manifest is not JSON") from exc
        if not isinstance(document, dict):
            raise ValidationError(f"The {tag} release manifest is not a manifest")
        if BUNDLE_ASSET in assets:
            verify_bundle(assets[MANIFEST_ASSET], assets[BUNDLE_ASSET], tag, run)
        if document.get("release_version") != tag:
            raise ValidationError(f"The release manifest attached to {tag} describes {str(document.get('release_version'))[:40]}")
        if "source_commit" not in document:
            missing.append("the source commit in the release manifest")
        elif document["source_commit"] != commit:
            raise ValidationError(f"The {tag} release manifest was built from {str(document['source_commit'])[:12]}, not from the tagged commit {commit[:12]}")
        env_images = ci_images(document, tag)
    if missing:
        if not accept_unverified:
            raise MissingProof(tag, missing)
        if not env_images:
            from .release import IMAGE_NAMES, OPTIONAL_IMAGES, REGISTRY, registry_digest

            lookup = registry or registry_digest
            env_images = {}
            for variable, name in IMAGE_NAMES.items():
                try:
                    env_images[variable] = f"{REGISTRY}{name}@{lookup(name, tag)}"
                except ValidationError as exc:
                    # A release published before an optional component existed has no image for it.
                    if name not in OPTIONAL_IMAGES or "is not published" not in str(exc):
                        raise
    for variable, image in env_images.items():
        if exists is not None and not exists(image):
            raise ValidationError(f"The image {image} named by the {tag} release manifest is not published")
    signers_text = read_at(repo, f"refs/tags/{tag}", SIGNERS_PATH) if not missing else None
    return PublishedRelease(tag, commit, env_images, kind or ("security-patch" if record else "release"), signer, base, fixes,
                            verified=not missing, missing=missing, signers_text=signers_text)
