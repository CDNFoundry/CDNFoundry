from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))

import release_notes  # noqa: E402

TAGS = sorted(path.stem for path in (ROOT / "docs/operations/releases").glob("v*.md"))


@pytest.fixture()
def notes(tmp_path: Path):
    releases = tmp_path / "docs/operations/releases"
    releases.mkdir(parents=True)
    (tmp_path / "docs/operations/safeguards.md").write_text("x")
    (tmp_path / "docs/index.md").write_text("x")
    (tmp_path / "CHANGELOG.md").write_text("x")

    def write(body: str) -> str:
        (releases / "v1.2.0.md").write_text(f"---\ntitle: v1.2.0\n---\n{body}")
        return release_notes.release_text("v1.2.0", tmp_path)

    return write


def test_relative_links_become_full_addresses(notes):
    assert notes("[a](../safeguards.md#limits)") == "[a](https://cdnfoundry.github.io/CDNFoundry/operations/safeguards#limits)"
    assert notes("[a](../../index.md)") == "[a](https://cdnfoundry.github.io/CDNFoundry/)"
    assert notes("[a](../../../CHANGELOG.md)") == "[a](https://github.com/CDNFoundry/CDNFoundry/blob/v1.2.0/CHANGELOG.md)"


def test_other_links_and_the_text_stay(notes):
    body = "# Title\n\n[a](https://example.com/x.md) [b](#title)\n\n---\n\nend\n"
    assert notes(body) == body


def test_a_link_to_a_missing_file_fails(notes):
    with pytest.raises(SystemExit, match="leads to no file"):
        notes("[a](../gone.md)")


def test_missing_notes_fail(tmp_path: Path):
    with pytest.raises(SystemExit, match="Missing docs/operations/releases/v9.9.0.md"):
        release_notes.release_text("v9.9.0", tmp_path)


@pytest.mark.parametrize("tag", TAGS)
def test_every_release_has_no_relative_link(tag):
    text = release_notes.release_text(tag)
    assert not text.startswith("---")
    assert re.findall(r"\]\((?!https?://|mailto:|#)[^)]*\)", text) == []
