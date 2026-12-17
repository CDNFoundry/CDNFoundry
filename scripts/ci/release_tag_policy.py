#!/usr/bin/env python3
"""Refuse a release tag that breaks the release contract, before anything is published from it.

A stable tag `vX.Y.Z` must be greater than every other stable tag of its X.Y series, so a normal release from `main`
can never collide with a security patch released from `autopatch/X.Y`. It must come from one of the two places releases
are made, signed by a principal of the default branch's allowed signers file that may sign it:

* a commit on `main`, signed by the owner (`release-owner`). From 2.9.0 on it is `vX.Y.0`: patch numbers belong to
  security patches;
* a commit on `autopatch/X.Y` (older patches: `security/X.Y`) that records a security patch of an earlier release in the same series, signed by the
  owner or the project signer (`security-patches`).

Prerelease tags (`vX.Y.Z-suffix`) keep the existing rules and are not checked here.

Usage: release_tag_policy.py TAG [--repo DIR] [--main-ref REF] [--signers-ref REF]
The remote refs must be fetched first (CI fetches `main`, `autopatch/*`, `security/*` and every tag).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import release_trust as trust  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402


class PolicyError(Exception):
    pass


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        raise PolicyError(f"git {' '.join(args)}: {(result.stderr or result.stdout).strip()[:300]}")
    return result


def stable_tags(repo: Path) -> dict[str, tuple[int, int, int]]:
    tags = git(repo, "tag", "--list", "v*").stdout.split()
    return {tag: version for tag in tags if (version := trust.stable_version(tag)) is not None}


# From this version on, a normal release from main is always vX.Y.0, so a security patch vX.Y.(Z+1) never collides with it.
FIRST_MINOR_ONLY = (2, 9, 0)


def next_free(tags: dict[str, tuple[int, int, int]], series: tuple[int, int]) -> str:
    patches = [version[2] for version in tags.values() if version[:2] == series]
    return f"v{series[0]}.{series[1]}.{max(patches) + 1 if patches else 0}"


def is_ancestor(repo: Path, commit: str, ref: str) -> bool:
    if git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).returncode != 0:
        return False
    return git(repo, "merge-base", "--is-ancestor", commit, ref, check=False).returncode == 0


def check(repo: Path, tag: str, *, main_ref: str = "origin/main", security_prefix: str = "origin/autopatch/", legacy_prefix: str | None = "origin/security/", signers_ref: str | None = None) -> str:
    """Return the kind of release the tag is, or raise PolicyError saying why it is refused."""
    version = trust.stable_version(tag)
    if version is None:
        return "prerelease"
    tags = stable_tags(repo)
    series = version[:2]
    higher = sorted((other for other, found in tags.items() if found[:2] == series and other != tag and found >= version), key=lambda t: tags[t])
    if higher:
        raise PolicyError(f"{tag} is not greater than {', '.join(higher)} in the {series[0]}.{series[1]} series; "
                          f"the next free version is {next_free(tags, series)}")
    commit = git(repo, "rev-parse", f"refs/tags/{tag}^{{commit}}").stdout.strip()
    on_main = is_ancestor(repo, commit, main_ref)
    branch = f"{security_prefix}{series[0]}.{series[1]}"
    on_security = is_ancestor(repo, commit, branch)
    if not on_security and legacy_prefix:
        # Patches tagged before the autopatch/ rename were released from security/X.Y; their tags stay valid.
        legacy = f"{legacy_prefix}{series[0]}.{series[1]}"
        if is_ancestor(repo, commit, legacy):
            on_security, branch = True, legacy
    record = trust.security_patch_record(repo, tag)
    if on_main and record is not None:
        raise PolicyError(f"{tag} is on main but its release notes record a security patch; security patches come only from {branch}")
    if on_main and record is None and version >= FIRST_MINOR_ONLY and version[2] != 0:
        raise PolicyError(f"{tag} is a normal release with a patch number. Patch numbers belong to security patches; a normal "
                          f"release from main is a new minor or major, so the next one is v{version[0]}.{version[1] + 1}.0 or later")
    if not on_main and not on_security:
        raise PolicyError(f"{tag} points at {commit[:12]}, which is on neither main nor {branch}")
    if on_security and not on_main:
        if record is None:
            raise PolicyError(f"{tag} is on {branch} but its release notes record no security patch")
        base = trust.check_patch_record(tag, record)
        if base not in tags:
            raise PolicyError(f"{tag} names {base} as its base, which is not a release tag")
    signers = git(repo, "show", f"{signers_ref or main_ref}:{trust.SIGNERS_PATH}", check=False)
    if signers.returncode != 0:
        raise PolicyError(f"The default branch has no {trust.SIGNERS_PATH}")
    with tempfile.NamedTemporaryFile("w", suffix=".signers") as handle:
        handle.write(signers.stdout)
        handle.flush()
        try:
            principal = trust.tag_signer(repo, tag, Path(handle.name))
            if principal is None:
                raise PolicyError(f"{tag} is not a signed annotated tag")
            return trust.check_signer_kind(tag, principal, record)
        except ValidationError as exc:
            raise PolicyError(str(exc)) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("tag")
    parser.add_argument("--repo", default=str(ROOT))
    parser.add_argument("--main-ref", default="origin/main")
    parser.add_argument("--security-prefix", default="origin/autopatch/")
    parser.add_argument("--signers-ref", help="ref whose security/allowed_signers is trusted (default: the main ref)")
    args = parser.parse_args(argv)
    try:
        kind = check(Path(args.repo), args.tag, main_ref=args.main_ref, security_prefix=args.security_prefix, signers_ref=args.signers_ref)
    except PolicyError as exc:
        print(f"Refusing {args.tag}: {exc}", file=sys.stderr)
        return 1
    print(f"{args.tag}: {kind} tag accepted by the release contract")
    return 0


if __name__ == "__main__":
    sys.exit(main())
