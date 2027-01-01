#!/usr/bin/env python3
"""Check the publisher's signature of every pinned upstream image that has one, and list the images that have none.

A digest pins what is used, not who made it. Where the publisher signs, this checks that the pinned digest carries a signature from
that publisher's own release workflow, so a swapped image is refused before its digest reaches a release. It runs in CI and never on
a deployment.

    python3 scripts/ci/image_signatures.py            # offline: every pinned repository is listed in security/upstream-images.json
    python3 scripts/ci/image_signatures.py --verify   # also checks the signatures; needs cosign and the registries
    python3 scripts/ci/image_signatures.py --search   # also looks whether a publisher in the unsigned list signs by now

COSIGN names the command when it is not `cosign`, for example a container; {root} in it becomes the repository's path.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
LIST = ROOT / "security/upstream-images.json"
TRUSTED_ROOT = "scripts/cdnfoundry_fleet/sigstore_trusted_root.json"
PIN = re.compile(r"(?<![\w./-])([a-z0-9][a-z0-9./_-]*?)(?::([A-Za-z0-9._-]+))?@(sha256:[0-9a-f]{64})")
# What is not used to build, test or run a release.
SKIPPED = (":!docs", ":!maintainers", ":!tests", ":!core/tests", ":!CHANGELOG.md", ":!supply-chain/release-manifest.example.json")
OWN = "ghcr.io/cdnfoundry/"
REFUSED = re.compile(r"no matching (signatures|attestations|CertificateIdentity)|no signatures found|invalid signature|failed to verify", re.I)


def pins(root: pathlib.Path = ROOT) -> dict[tuple[str, str], str]:
    """(repository, digest) => tag of every upstream image pinned in a tracked file."""
    files = subprocess.run(["git", "-C", str(root), "grep", "-lE", "@sha256:[0-9a-f]{64}", "--", ".", *SKIPPED], capture_output=True, text=True).stdout.split("\n")
    found: dict[tuple[str, str], str] = {}
    for name in filter(None, files):
        found |= parse((root / name).read_text(encoding="utf-8"))
    return dict(sorted(found.items()))


def parse(text: str) -> dict[tuple[str, str], str]:
    return {(repository, digest): tag or "" for repository, tag, digest in PIN.findall(text)
            if not repository.startswith(OWN) and len(set(digest[7:])) > 1}


def problems(found: dict[tuple[str, str], str], known: dict) -> list[str]:
    listed = {**known["signed"], **known["unsigned"], **known["not_checked"]}
    used = {repository for repository, _ in found}
    twice = [name for name in listed if sum(name in known[part] for part in ("signed", "unsigned", "not_checked")) > 1]
    return ([f"{name}: pinned but not listed. Look for a signature with --search after adding it to security/upstream-images.json" for name in sorted(used - set(listed))]
            + [f"{name}: listed but no longer pinned" for name in sorted(set(listed) - used)] + [f"{name}: listed twice" for name in twice])


def cosign(*arguments: str) -> subprocess.CompletedProcess:
    command = [part.replace("{root}", str(ROOT)) for part in shlex.split(os.environ.get("COSIGN", "cosign"))]
    return subprocess.run([*command, *arguments], capture_output=True, text=True, cwd=ROOT)


def verify(image: str, identity: str, issuer: str, attempts: int = 3) -> tuple[str, str]:
    """('verified' | 'refused' | 'unsigned' | 'unreachable', detail). Only a registry or network problem is tried again."""
    detail = ""
    for attempt in range(attempts):
        done = cosign("verify", "--trusted-root", TRUSTED_ROOT, "--certificate-identity-regexp", identity, "--certificate-oidc-issuer", issuer, image)
        if done.returncode == 0:
            return "verified", ""
        detail = next((line for line in done.stderr.splitlines() if line.startswith("Error")), done.stderr.strip()[:400])[:400]
        if "no signatures found" in done.stderr:
            return "unsigned", detail
        if REFUSED.search(done.stderr):
            return "refused", detail
        time.sleep(5 * (attempt + 1))
    return "unreachable", detail


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--verify", action="store_true", help="check the signatures of the publishers that sign")
    parser.add_argument("--search", action="store_true", help="look for signatures of the publishers listed as unsigned")
    options = parser.parse_args()
    known, found = json.loads(LIST.read_text(encoding="utf-8")), pins()
    failures = problems(found, known)
    rows = []
    for (repository, digest), tag in found.items():
        name, state = f"{repository}{':' + tag if tag else ''}", "not listed"
        if repository in known["signed"]:
            state = "signed, not checked in this run"
            if options.verify:
                state, detail = verify(f"{repository}@{digest}", **known["signed"][repository])
                if state != "verified":
                    failures.append(f"{name}: {state}. {detail}")
        elif repository in known["unsigned"]:
            state = f"not signed by its publisher (looked up {known['unsigned'][repository]})"
            if options.search:
                answer, detail = verify(f"{repository}@{digest}", "^$", "https://none.invalid")
                if answer == "refused":
                    failures.append(f"{name}: its publisher signs now. Add who signs it to security/upstream-images.json. {detail}")
                elif answer == "unreachable":
                    failures.append(f"{name}: the registry could not be asked. {detail}")
        elif repository in known["not_checked"]:
            state = "not checked: " + known["not_checked"][repository]
        rows.append(f"| {name} | `{digest[7:19]}` | {state} |")
    report = "\n".join(["| Image | Digest | Signature |", "| --- | --- | --- |", *rows])
    print(report)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as summary:
            summary.write(f"## Signatures of upstream images\n\n{report}\n")
    for failure in failures:
        print(f"image_signatures: {failure}", file=sys.stderr)
    print(f"image_signatures={'failed' if failures else 'passed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
