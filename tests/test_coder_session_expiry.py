from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from core.context import ExecutionContext
from core.session import SessionRecord, SessionState
from persistence.sqlite_coder_session_store import SQLiteCoderSessionStore

NOW = datetime.now(UTC)


async def _store(tmp_path: Path) -> SQLiteCoderSessionStore:
    store = SQLiteCoderSessionStore(tmp_path / "state.db")
    await store.initialize()
    return store


async def _add(
    store: SQLiteCoderSessionStore,
    session_id: str,
    state: SessionState,
    idle_days: float,
    project_id: str = "p1",
    task_id: str | None = "t1",
) -> None:
    context = ExecutionContext(workspace_id="/ws", agent_id="coder", task_id=task_id, project_id=project_id)
    await store.save(SessionRecord(session_id=session_id, context=context, state=state))
    stamp = (NOW - timedelta(days=idle_days)).isoformat()
    with sqlite3.connect(store._database_path) as conn:
        conn.execute("UPDATE coder_sessions SET updated_at = ? WHERE session_id = ?", (stamp, session_id))


def _add_pending_approval(store: SQLiteCoderSessionStore, session_id: str, status: str) -> None:
    with sqlite3.connect(store._database_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS pending_approvals (tool_call_id TEXT, session_id TEXT, status TEXT)")
        conn.execute("INSERT INTO pending_approvals VALUES (?, ?, ?)", (f"tc-{session_id}", session_id, status))


@pytest.mark.asyncio
async def test_expire_stale_fails_only_idle_non_terminal_sessions(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await _add(store, "old-running", SessionState.RUNNING, idle_days=40)
    await _add(store, "old-cancelling", SessionState.CANCELLING, idle_days=40)
    await _add(store, "old-waiting", SessionState.WAITING_APPROVAL, idle_days=40)
    await _add(store, "old-stopped", SessionState.STOPPED, idle_days=40)
    await _add(store, "fresh-running", SessionState.RUNNING, idle_days=1)

    expired = await store.expire_stale(NOW - timedelta(days=7))

    assert expired == ("old-cancelling", "old-running", "old-waiting")
    states = {s.session_id: s.state for s in await store.list_for_project("p1")}
    assert states["old-running"] is SessionState.FAILED
    assert states["old-cancelling"] is SessionState.FAILED
    assert states["old-waiting"] is SessionState.FAILED
    assert states["old-stopped"] is SessionState.STOPPED
    assert states["fresh-running"] is SessionState.RUNNING
    assert await store.expire_stale(NOW - timedelta(days=7)) == ()


@pytest.mark.asyncio
async def test_expire_stale_keeps_sessions_with_an_unanswered_approval(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await _add(store, "awaiting-user", SessionState.WAITING_APPROVAL, idle_days=40)
    await _add(store, "answered", SessionState.RUNNING, idle_days=40)
    _add_pending_approval(store, "awaiting-user", "PENDING")
    _add_pending_approval(store, "answered", "APPROVED")

    assert await store.expire_stale(NOW - timedelta(days=7)) == ("answered",)
    assert (await store.get("awaiting-user")).state is SessionState.WAITING_APPROVAL


@pytest.mark.asyncio
async def test_latest_resumable_skips_sessions_idle_past_the_cutoff(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await _add(store, "stale", SessionState.RUNNING, idle_days=30)

    assert (await store.get_latest_resumable("p1")).session_id == "stale"
    assert await store.get_latest_resumable("p1", active_since=NOW - timedelta(days=7)) is None
    assert await store.get_latest_resumable("p1", task_id="t1", active_since=NOW - timedelta(days=7)) is None

    await _add(store, "live", SessionState.RUNNING, idle_days=0.5)
    latest = await store.get_latest_resumable("p1", task_id="t1", active_since=NOW - timedelta(days=7))
    assert latest is not None and latest.session_id == "live"


@pytest.mark.asyncio
async def test_touch_refreshes_only_non_terminal_sessions(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await _add(store, "idle", SessionState.RUNNING, idle_days=30)
    await _add(store, "done", SessionState.STOPPED, idle_days=30)

    assert await store.touch("idle") is True
    assert await store.touch("done") is False
    assert await store.touch("missing") is False

    assert await store.expire_stale(NOW - timedelta(days=7)) == ()
    assert (await store.get_latest_resumable("p1", active_since=NOW - timedelta(days=7))).session_id == "idle"


def test_ttl_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    from my_agent_mcp import server

    monkeypatch.delenv("MYAGENT_CODER_SESSION_TTL_HOURS", raising=False)
    assert server._coder_session_ttl() == timedelta(hours=168)
    monkeypatch.setenv("MYAGENT_CODER_SESSION_TTL_HOURS", "12")
    assert server._coder_session_ttl() == timedelta(hours=12)
    monkeypatch.setenv("MYAGENT_CODER_SESSION_TTL_HOURS", "0")
    assert server._coder_session_ttl() is None
    assert server._coder_session_active_since() is None
    monkeypatch.setenv("MYAGENT_CODER_SESSION_TTL_HOURS", "soon")
    assert server._coder_session_ttl() == timedelta(hours=168)
