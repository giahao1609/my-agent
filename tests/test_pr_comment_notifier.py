from __future__ import annotations

from pathlib import Path

from scripts.pr_comment_notifier import check


def _api(comments: list[dict], reviews: list[dict] | None = None, updated: str | None = None, fail: bool = False):
    def api(*args: str):
        if args == ("api", "user"):
            return {"login": "me"}
        if args[0] == "search":
            stamp = updated or f"{len(comments)}-{len(reviews or [])}"
            return [{"number": 1, "repository": {"nameWithOwner": "o/r"}, "updatedAt": stamp}]
        endpoint = args[-1]
        if fail:
            raise RuntimeError("boom")
        if "/issues/" in endpoint:
            return [comments]
        if "/reviews" in endpoint:
            return [reviews or []]
        return [[]]

    return api


def _comment(cid: int, author: str, created: str, body: str = "hi") -> dict:
    return {"id": cid, "user": {"login": author}, "created_at": created, "body": body}


def test_first_run_skips_old_comments_and_later_ones_notify_once(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    sent: list[tuple[str, str]] = []
    send = lambda title, body: sent.append((title, body))
    old = _comment(1, "bob", "2026-01-01T00:00:00Z")

    assert check(_api([old]), send, state, now="2026-01-02T00:00:00Z") == []

    new = _comment(2, "bob", "2026-01-03T00:00:00Z", "line one\nline two")
    mine = _comment(3, "me", "2026-01-03T00:00:00Z")
    check(_api([old, new, mine]), send, state)
    check(_api([old, new, mine]), send, state)

    assert sent == [("o/r#1", "1 comment mới từ bob")]


def test_reviews_without_content_are_ignored(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    sent: list[str] = []
    send = lambda title, body: sent.append(body)
    check(_api([]), send, state, now="2026-01-01T00:00:00Z")
    base = {"user": {"login": "bob"}, "submitted_at": "2026-01-02T00:00:00Z", "body": ""}
    reviews = [
        {**base, "id": 1, "state": "COMMENTED"},
        {**base, "id": 2, "state": "PENDING"},
        {**base, "id": 3, "state": "APPROVED"},
    ]

    check(_api([], reviews), send, state)

    assert sent == ["1 comment mới từ bob"]


def test_many_comments_on_one_pr_give_one_notification(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    sent: list[str] = []
    send = lambda title, body: sent.append(body)
    check(_api([]), send, state, now="2026-01-01T00:00:00Z")
    comments = [_comment(i, "bob", "2026-01-02T00:00:00Z") for i in range(8)]
    comments.append(_comment(9, "amy", "2026-01-03T00:00:00Z"))

    check(_api(comments), send, state)

    assert sent == ["9 comment mới từ bob, amy"]


def test_unchanged_pr_is_not_fetched_and_failed_fetch_is_retried(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    sent: list[str] = []
    send = lambda title, body: sent.append(body)
    check(_api([], updated="t1"), send, state, now="2026-01-01T00:00:00Z")
    new = [_comment(1, "bob", "2026-01-02T00:00:00Z")]

    check(_api(new, updated="t1"), send, state)
    assert sent == []
    check(_api(new, updated="t2", fail=True), send, state)
    assert sent == []
    check(_api(new, updated="t2"), send, state)
    assert sent == ["1 comment mới từ bob"]
