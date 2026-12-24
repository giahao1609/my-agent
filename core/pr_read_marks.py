"""Remembers which feedback items of a pull request were already read.

Marks are item ids, not a timestamp: a comment posted while the feedback is being fetched
would be skipped forever by a "newest date seen" mark.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from uuid import uuid4

_SAFE_NAME = re.compile(r"[A-Za-z0-9._-]+")


class PrReadMarks:
    """One small JSON file per pull request, shared by every host that uses this data directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _path(self, owner: str, repo: str, pull_number: int) -> Path:
        if not (_SAFE_NAME.fullmatch(owner) and _SAFE_NAME.fullmatch(repo)):
            raise ValueError(f"Invalid GitHub repository name: '{owner}/{repo}'")
        return self.directory / f"{owner}__{repo}__{int(pull_number)}.json".lower()

    def load(self, owner: str, repo: str, pull_number: int) -> set[str] | None:
        """Return the ids already read, or None when this pull request was never read."""
        path = self._path(owner, repo, pull_number)
        if not path.exists():
            return None
        return set(json.loads(path.read_text(encoding="utf-8")))

    def add(self, owner: str, repo: str, pull_number: int, keys: set[str]) -> None:
        """Mark items as read, keeping marks another host saved in the meantime."""
        path = self._path(owner, repo, pull_number)
        merged = keys | (self.load(owner, repo, pull_number) or set())
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(sorted(merged)), encoding="utf-8")
        os.replace(tmp, path)
