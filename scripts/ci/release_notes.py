#!/usr/bin/env python3
"""Print the text of a GitHub release from its release notes page: python3 scripts/ci/release_notes.py vX.Y.Z

The notes are a page of the documentation site, so their links are relative to docs/operations/releases. On the GitHub
release page such links lead nowhere, so each one becomes a full address: a documentation page on the published site, and
any other file in the repository at the tag. A link to a file that does not exist fails the release.
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
SITE = "https://cdnfoundry.github.io/CDNFoundry/"
REPOSITORY = "https://github.com/CDNFoundry/CDNFoundry/blob/"
LINK = re.compile(r"(\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")
ABSOLUTE = re.compile(r"[a-z][a-z0-9+.-]*:|//|#", re.IGNORECASE)


def release_text(tag: str, root: pathlib.Path = ROOT) -> str:
    page = root / "docs/operations/releases" / f"{tag}.md"
    if not page.is_file():
        raise SystemExit(f"Missing {page.relative_to(root)}; every release tag needs its release notes.")
    text = re.sub(r"\A---\n.*?\n---\n", "", page.read_text(encoding="utf-8"), flags=re.DOTALL)

    def full(match: re.Match[str]) -> str:
        target = match.group(2)
        if ABSOLUTE.match(target):
            return match.group(0)
        path, _, heading = target.partition("#")
        file = (root / "docs" / path.lstrip("/") if path.startswith("/") else page.parent / path).resolve()
        if not file.is_file() or not file.is_relative_to(root.resolve()):
            raise SystemExit(f"{tag}: the link {target} leads to no file.")
        name = file.relative_to(root.resolve()).as_posix()
        if name.startswith("docs/") and name.endswith(".md"):
            address = SITE + re.sub(r"(^|/)index$", r"\1", name[len("docs/"):-len(".md")])
        else:
            address = f"{REPOSITORY}{tag}/{name}"
        return match.group(1) + address + (f"#{heading}" if heading else "") + match.group(3)

    return LINK.sub(full, text)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    sys.stdout.write(release_text(sys.argv[1]))
