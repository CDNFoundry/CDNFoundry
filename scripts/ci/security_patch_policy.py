#!/usr/bin/env python3
"""Refuse a security patch that changes more than its recorded advisories allow.

Usage: security_patch_policy.py --base vX.Y.Z --head REV --tag vX.Y.(Z+1) [--repo DIR] [--json FILE]

Run it from the default branch. It reads both revisions with git and executes nothing from them. The rules are in
scripts/cdnfoundry_fleet/patch_policy.py, which Fleet also runs before it installs a patch, and in
docs/operations/security-patches.md#patch-content.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import patch_policy  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=str(ROOT))
    parser.add_argument("--base", required=True, help="the release tag the patch is built on")
    parser.add_argument("--head", required=True, help="the candidate revision")
    parser.add_argument("--tag", required=True, help="the patch release tag")
    parser.add_argument("--json", help="write the report here")
    args = parser.parse_args(argv)
    try:
        report = patch_policy.check(Path(args.repo), args.base, args.head, args.tag)
    except ValueError as exc:
        print(f"Cannot check the patch: {exc}", file=sys.stderr)
        return 2
    if args.json:
        Path(args.json).write_text(json.dumps(report.as_dict(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
    for violation in report.violations:
        print(f"refused: {violation}", file=sys.stderr)
    for path, moved in sorted(report.moved.items()):
        for name, (old, new) in sorted(moved.items()):
            print(f"{path}: {name} {old or 'new'} -> {new or 'removed'}")
    for line, (old, new) in sorted(report.images.items()):
        print(f"{line}: {old} -> {new}")
    print(f"{args.tag}: {'accepted' if report.ok else 'refused'} as a security patch of {args.base}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
