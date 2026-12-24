#!/usr/bin/env python3
"""macOS notifications for new comments on your open pull requests.

Usage:
    python scripts/pr_comment_notifier.py run [--dry-run]     check once
    python scripts/pr_comment_notifier.py install [--interval SECONDS]
    python scripts/pr_comment_notifier.py uninstall

Authentication comes from the GitHub CLI (`gh auth login`); no token is stored.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LABEL = "com.myagent.pr-comment-notifier"
# Kept outside the source tree: release directories are immutable and get replaced.
MYAGENT_HOME = Path(os.getenv("MYAGENT_HOME", str(Path.home() / ".my-agent"))).expanduser()
LOG_DIR = MYAGENT_HOME / "logs" / "pr_notifier"
STATE_PATH = LOG_DIR / "state.json"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
SOUND = "/System/Library/Sounds/Glass.aiff"
SOUND_GAIN = "4"  # 1 is the normal level

Api = Callable[..., Any]
Notify = Callable[[str, str], None]


def gh(*args: str) -> Any:
    """Run a `gh` command and parse its JSON output."""
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=60, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"gh exited {result.returncode}")
    return json.loads(result.stdout)


def notify(title: str, body: str) -> None:
    """Show a macOS notification. Text is passed as argv, never as AppleScript source."""
    subprocess.run(
        [
            "osascript",
            "-e", "on run argv",
            "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e", "end run",
            title,
            body,
        ],
        check=True,
        timeout=30,
    )


def play_sound() -> None:
    """Play louder than a notification sound, which follows the system alert volume."""
    subprocess.run(["/usr/bin/afplay", "-v", SOUND_GAIN, SOUND], check=False, timeout=30)


def _flatten(pages: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [item for page in pages for item in page]


def fetch_comments(api: Api, repo: str, number: int) -> list[dict[str, Any]]:
    """Return line comments, conversation comments and reviews of one PR."""
    sources = {
        "line": f"repos/{repo}/pulls/{number}/comments",
        "issue": f"repos/{repo}/issues/{number}/comments",
        "review": f"repos/{repo}/pulls/{number}/reviews",
    }
    comments = []
    for kind, endpoint in sources.items():
        for item in _flatten(api("api", "--paginate", "--slurp", f"{endpoint}?per_page=100")):
            body = (item.get("body") or "").strip()
            state = item.get("state", "")
            created = item.get("created_at") or item.get("submitted_at")
            if not created or state == "PENDING":
                continue
            # A "COMMENTED" review with no body only wraps line comments.
            if kind == "review" and not body and state == "COMMENTED":
                continue
            comments.append(
                {
                    "key": f"{kind}:{item['id']}",
                    "author": (item.get("user") or {}).get("login", "?"),
                    "body": " ".join(body.split()) or state,
                    "created": created,
                    "url": item.get("html_url", ""),
                }
            )
    return comments


def check(
    api: Api = gh,
    send: Notify = notify,
    state_path: Path = STATE_PATH,
    now: str | None = None,
) -> list[dict[str, Any]]:
    """Notify once per PR that has comments not seen before. The first run only records the start time."""
    now = now or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = json.loads(state_path.read_text()) if state_path.exists() else None
    started = state["started"] if state else now
    seen = set(state["seen"]) if state else set()
    # Last `updatedAt` handled per PR: unchanged PRs cost no API calls.
    updated = dict(state.get("updated", {})) if state else {}

    me = api("api", "user")["login"]
    prs = api(
        "search", "prs", "--author=@me", "--state=open", "--limit=50",
        "--json", "number,repository,updatedAt",
    )
    changed = [
        pr for pr in prs
        if updated.get(f"{pr['repository']['nameWithOwner']}#{pr['number']}") != pr["updatedAt"]
    ]

    def fetch(pr: dict[str, Any]) -> list[dict[str, Any]] | Exception:
        try:
            return fetch_comments(api, pr["repository"]["nameWithOwner"], pr["number"])
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            return exc

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch, changed))

    fresh = []
    for pr, comments in zip(changed, results, strict=True):
        repo, number = pr["repository"]["nameWithOwner"], pr["number"]
        if isinstance(comments, Exception):
            print(f"{now} skipped {repo}#{number}: {comments}", file=sys.stderr)
            continue
        updated[f"{repo}#{number}"] = pr["updatedAt"]
        for comment in comments:
            if comment["created"] < started or comment["key"] in seen:
                continue
            if comment["author"] != me:
                fresh.append({**comment, "pr": f"{repo}#{number}"})
            else:
                seen.add(comment["key"])

    fresh.sort(key=lambda c: c["created"])
    by_pr: dict[str, list[dict[str, Any]]] = {}
    for comment in fresh:
        by_pr.setdefault(comment["pr"], []).append(comment)
    for pr_name, items in by_pr.items():
        authors = ", ".join(dict.fromkeys(c["author"] for c in items))
        send(pr_name, f"{len(items)} comment mới từ {authors}")
    for comment in fresh:
        print(f"{now} {comment['pr']} {comment['author']}: {comment['url']}")
        seen.add(comment["key"])

    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"started": started, "seen": sorted(seen), "updated": updated}))
    tmp.replace(state_path)
    return fresh


def build_plist(interval: int, gh_path: str) -> dict[str, Any]:
    """launchd has a minimal PATH, so the directory of `gh` is added explicitly.

    The script path keeps symlinks, so a job installed from `~/.my-agent/stable`
    follows later promotions and rollbacks.
    """
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-B", os.path.abspath(__file__), "run"],
        "StartInterval": interval,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": f"{os.path.dirname(gh_path)}:/usr/bin:/bin"},
        "StandardOutPath": str(LOG_DIR / "notifier.log"),
        "StandardErrorPath": str(LOG_DIR / "notifier.error.log"),
    }


def install(interval: int) -> None:
    gh_path = shutil.which("gh")
    if not gh_path:
        raise SystemExit("GitHub CLI `gh` not found on PATH.")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True, check=False)
    PLIST_PATH.write_bytes(plistlib.dumps(build_plist(interval, gh_path)))
    subprocess.run(["launchctl", "bootstrap", domain, str(PLIST_PATH)], check=True)
    print(f"Installed: checks every {interval}s. Log: {LOG_DIR / 'notifier.log'}")


def uninstall() -> None:
    subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, check=False
    )
    PLIST_PATH.unlink(missing_ok=True)
    print("Uninstalled.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run_cmd = sub.add_parser("run", help="check once")
    run_cmd.add_argument("--dry-run", action="store_true", help="list PRs' comments, change nothing")
    install_cmd = sub.add_parser("install", help="run in the background with launchd")
    install_cmd.add_argument("--interval", type=int, default=60)
    sub.add_parser("uninstall", help="remove the background job")
    args = parser.parse_args()

    if args.command == "install":
        install(args.interval)
    elif args.command == "uninstall":
        uninstall()
    elif args.dry_run:
        prs = gh("search", "prs", "--author=@me", "--state=open", "--limit=50",
                 "--json", "number,repository")
        for pr in prs:
            repo = pr["repository"]["nameWithOwner"]
            count = len(fetch_comments(gh, repo, pr["number"]))
            print(f"{repo}#{pr['number']}: {count} comments")
        print(f"{len(prs)} open pull requests")
    elif check():
        play_sound()


if __name__ == "__main__":
    main()
