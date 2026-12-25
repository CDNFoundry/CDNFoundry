"""The chosen design and its places, kept in Fleet's state (and so in the encrypted vault and its backup).

Only assignments, skips, and the answers are stored. The state of a place is worked out from the inventory each time, so the
file can never disagree with what is installed. Every write keeps the version before it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .common import StateError, atomic_json, utc_now

DIRECTORY = "design"
FILE = "design.json"
SCHEMA = 1
KEPT_VERSIONS = 10


class DesignStore:
    def __init__(self, work: Path) -> None:
        self.directory = work / DIRECTORY
        self.path = self.directory / FILE

    def load(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            found = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise StateError(f"The saved design is unreadable: {exc}. Restore it from a vault backup, or remove it with `topology choose --remove`") from exc
        if not isinstance(found, dict) or found.get("schema_version") != SCHEMA or not isinstance(found.get("places"), list):
            raise StateError("The saved design has a schema this Fleet does not know. Use the Fleet that wrote it, or remove it with `topology choose --remove`")
        return found

    def save(self, design: dict[str, Any]) -> dict[str, Any]:
        previous = self.load() if self.path.exists() else None
        revision = (previous["revision"] + 1) if previous else 1
        saved = {**{k: design[k] for k in ("template", "title", "answers", "places", "notes")}, "schema_version": SCHEMA, "revision": revision, "saved_at": utc_now()}
        if previous:
            atomic_json(self.directory / "history" / f"design-{previous['revision']:06d}.json", previous, 0o600)
            for old in sorted((self.directory / "history").glob("design-*.json"))[:-KEPT_VERSIONS]:
                old.unlink(missing_ok=True)
        atomic_json(self.path, saved, 0o600)
        return saved

    def remove(self) -> bool:
        """Forget the design and its places. No node, host, or secret is touched."""
        if not self.path.exists():
            return False
        self.path.unlink()
        return True
