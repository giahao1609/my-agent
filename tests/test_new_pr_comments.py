from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.git_review_coordinator import GitReviewCoordinator, ReviewComment, ReviewThread
from core.pr_read_marks import PrReadMarks
from my_agent_mcp import server


def _thread(cid: int, body: str, *replies: tuple[int, str, str]) -> ReviewThread:
    comments = [ReviewComment(cid, "lead", body, "2026-01-01T00:00:00Z", "")]
    comments += [ReviewComment(i, who, text, "2026-01-02T00:00:00Z", "") for i, who, text in replies]
    return ReviewThread(thread_id=cid, path="a.py", line=1, diff_hunk="", comments=comments)


@pytest.fixture
def pr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """A fake PR whose feedback the tests change between reads."""
    data: dict[str, Any] = {
        "threads": [], "issues": [],
        "state": {"threads": {}, "reviews": [], "truncated": False, "viewer": "me"},
    }
    coordinator = server._git_review_coordinator

    async def threads(*_: object) -> list[ReviewThread]:
        return data["threads"]

    async def issues(*_: object) -> list[dict[str, Any]]:
        return data["issues"]

    async def state(*_: object) -> dict[str, Any]:
        return data["state"]

    info = {"number": 7, "title": "T", "state": "open", "user": {"login": "me"}}
    monkeypatch.setattr(server, "_initialize", AsyncMock())
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "x.db")
    monkeypatch.setattr(coordinator, "get_pull_request", AsyncMock(return_value=info))
    monkeypatch.setattr(coordinator, "fetch_pr_threads", threads)
    monkeypatch.setattr(coordinator, "fetch_issue_comments", issues)
    monkeypatch.setattr(coordinator, "fetch_review_state", state)
    monkeypatch.setattr(coordinator, "find_open_pull_request", AsyncMock(return_value=7))
    return data


async def _read(**kwargs: Any) -> dict[str, Any]:
    return await server.get_new_pr_comments(branch="feat/x", repo="o/r", **kwargs)


@pytest.mark.asyncio
async def test_each_item_is_returned_once(pr: dict[str, Any]) -> None:
    pr["threads"] = [_thread(1, "first")]
    first = await _read()
    assert first["first_read"] is True
    assert "first" in first["text"]

    again = await _read()
    assert again["new_count"] == 0
    assert "text" not in again

    # The reply is older than the newest item already read, as when it lands during a fetch.
    pr["threads"] = [_thread(1, "first", (2, "lead", "reply"), (3, "me", "my answer"))]
    pr["issues"] = [
        {"id": 5, "author": "ci", "author_type": "Bot", "body": "bot", "created_at": "2026-01-03T00:00:00Z"}
    ]
    third = await _read()
    assert third["new_count"] == 1
    assert "reply" in third["text"]
    assert "first" not in third["text"]
    assert "my answer" not in third["text"]
    assert "bot" not in third["text"]


@pytest.mark.asyncio
async def test_first_read_leaves_out_resolved_threads(pr: dict[str, Any]) -> None:
    pr["threads"] = [_thread(1, "done"), _thread(2, "open")]
    pr["state"]["threads"] = {1: (True, False), 2: (False, False)}

    result = await _read()
    assert result["new_count"] == 1
    assert "open" in result["text"]
    assert "done" not in result["text"]
    assert (await _read())["new_count"] == 0


@pytest.mark.asyncio
async def test_new_review_is_shown_with_all_verdicts(pr: dict[str, Any]) -> None:
    def review(rid: int, who: str, state: str, body: str) -> dict[str, Any]:
        return {
            "databaseId": rid, "author": {"login": who}, "state": state, "body": body,
            "submittedAt": "2026-01-01T00:00:00Z",
        }

    pr["state"]["reviews"] = [review(1, "lead", "APPROVED", "old summary")]
    await _read()
    pr["state"]["reviews"] += [review(2, "qa", "CHANGES_REQUESTED", "new summary"),
                               review(3, "qa", "COMMENTED", "")]

    result = await _read()
    assert result["new_count"] == 1
    assert "new summary" in result["text"]
    assert "old summary" not in result["text"]
    assert "lead APPROVED" in result["text"]


@pytest.mark.asyncio
async def test_peek_and_failed_fetch_do_not_mark_as_read(
    pr: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    pr["threads"] = [_thread(1, "first")]
    assert (await _read(mark_read=False))["new_count"] == 1
    with monkeypatch.context() as m:
        m.setattr(
            server._git_review_coordinator, "fetch_issue_comments",
            AsyncMock(side_effect=RuntimeError("boom")),
        )
        with pytest.raises(RuntimeError):
            await _read()
    assert (await _read())["new_count"] == 1


@pytest.mark.asyncio
async def test_find_open_pull_request(monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator = GitReviewCoordinator(token="t")
    request = AsyncMock(return_value=[{"number": 9}])
    monkeypatch.setattr(coordinator, "_request", request)

    assert await coordinator.find_open_pull_request("o", "r", "feat/a&b") == 9
    request.assert_awaited_once_with("/repos/o/r/pulls?head=o%3Afeat%2Fa%26b&state=open")

    request.return_value = []
    with pytest.raises(ValueError, match="No open pull request"):
        await coordinator.find_open_pull_request("o", "r", "x")
    request.return_value = [{"number": 1}, {"number": 2}]
    with pytest.raises(ValueError, match="#1, #2"):
        await coordinator.find_open_pull_request("o", "r", "x")


def test_marks_merge_and_reject_unsafe_names(tmp_path: Path) -> None:
    marks = PrReadMarks(tmp_path / "marks")
    assert marks.load("O", "r", 1) is None
    marks.add("O", "r", 1, {"line:1"})
    marks.add("o", "r", 1, {"line:2"})
    assert marks.load("o", "R", 1) == {"line:1", "line:2"}
    with pytest.raises(ValueError, match="Invalid"):
        marks.load("../x", "r", 1)
