"""Run ruff on the Python files a branch changed and report only findings on lines it added or edited.

The repository still carries ruff findings from before linting was enforced. Checking whole files
would fail every pull request that touches one of them, so CI holds new and edited lines to the
rules and leaves the old findings for a dedicated cleanup.

Usage: python scripts/ruff_changed_lines.py [BASE_REF]   (default: origin/main)
Exit status: 0 when no finding falls on a changed line, 1 otherwise.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def changed_lines(base: str) -> dict[str, set[int]]:
    """Map each changed .py file to the line numbers it added or edited on this branch."""
    files = [
        f for f in git("diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD", "--", "*.py").split() if f
    ]
    result: dict[str, set[int]] = {}
    for path in files:
        lines: set[int] = set()
        for row in git("diff", "-U0", f"{base}...HEAD", "--", path).splitlines():
            match = HUNK.match(row)
            if match:
                start, count = int(match.group(1)), int(match.group(2) or "1")
                lines.update(range(start, start + count))
        if lines:
            result[path] = lines
    return result


def ruff_findings(paths: list[str]) -> list[dict]:
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--output-format", "json", "--no-fix", *paths],
        capture_output=True,
        text=True,
        check=False,  # exit 1 only means findings; real failures are handled below
    )
    if proc.returncode not in (0, 1):
        sys.stderr.write(proc.stderr)
        raise SystemExit(proc.returncode)
    return json.loads(proc.stdout or "[]")


def main() -> int:
    base = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    changed = changed_lines(base)
    if not changed:
        print(f"No Python lines changed against {base}.")
        return 0

    root = Path.cwd().resolve()
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    hits = []
    for finding in ruff_findings(sorted(changed)):
        path = Path(finding["filename"]).resolve().relative_to(root).as_posix()
        row = finding["location"]["row"]
        # A finding without a rule code is a syntax error: always report it.
        if finding.get("code") is None or row in changed.get(path, set()):
            hits.append((path, row, finding["location"]["column"], finding.get("code") or "E999", finding["message"]))

    for path, row, col, code, message in hits:
        print(f"{path}:{row}:{col}: {code} {message}")
        if annotate:
            print(f"::error file={path},line={row},col={col},title=ruff {code}::{message}")

    total = sum(len(v) for v in changed.values())
    print(f"{len(hits)} ruff finding(s) on {total} changed line(s) in {len(changed)} file(s) against {base}.")
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
