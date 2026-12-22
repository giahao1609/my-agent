from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from core.context import ExecutionContext
from core.session import SessionRecord, SessionState


class SQLiteCoderSessionStore:
    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        connection = sqlite3.connect(self._database_path)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize_sync(self) -> None:
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS coder_sessions (
                    session_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT,
                    agent_id TEXT,
                    context_session_id TEXT,
                    task_id TEXT,
                    project_id TEXT,
                    runtime_id TEXT,
                    model_id TEXT,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_coder_sessions_project
                ON coder_sessions(project_id, updated_at)
                """
            )

    async def save(self, session: SessionRecord) -> None:
        await asyncio.to_thread(self._save_sync, session)

    def _save_sync(self, session: SessionRecord) -> None:
        now = datetime.now(UTC).isoformat()
        context = session.context

        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO coder_sessions (
                    session_id,
                    workspace_id,
                    user_id,
                    agent_id,
                    context_session_id,
                    task_id,
                    project_id,
                    runtime_id,
                    model_id,
                    state,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    workspace_id = excluded.workspace_id,
                    user_id = excluded.user_id,
                    agent_id = excluded.agent_id,
                    context_session_id = excluded.context_session_id,
                    task_id = excluded.task_id,
                    project_id = excluded.project_id,
                    runtime_id = excluded.runtime_id,
                    model_id = excluded.model_id,
                    state = excluded.state,
                    updated_at = excluded.updated_at
                """,
                (
                    session.session_id,
                    context.workspace_id,
                    context.user_id,
                    context.agent_id,
                    context.session_id,
                    context.task_id,
                    context.project_id,
                    session.runtime_id,
                    session.model_id,
                    session.state.value,
                    now,
                    now,
                ),
            )

    async def get(self, session_id: str) -> SessionRecord | None:
        return await asyncio.to_thread(self._get_sync, session_id)

    def _get_sync(self, session_id: str) -> SessionRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM coder_sessions
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()

        return self._row_to_session(row) if row is not None else None

    async def list_for_project(
        self,
        project_id: str,
    ) -> tuple[SessionRecord, ...]:
        return await asyncio.to_thread(
            self._list_for_project_sync,
            project_id,
        )

    def _list_for_project_sync(
        self,
        project_id: str,
    ) -> tuple[SessionRecord, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM coder_sessions
                WHERE project_id = ?
                ORDER BY updated_at DESC, session_id ASC
                """,
                (project_id,),
            ).fetchall()

        return tuple(self._row_to_session(row) for row in rows)

    async def get_latest_resumable(
        self,
        project_id: str,
        task_id: str | None = None,
        active_since: datetime | None = None,
    ) -> SessionRecord | None:
        """Latest resumable session; with `active_since`, sessions idle since before it are ignored."""
        return await asyncio.to_thread(
            self._get_latest_resumable_sync,
            project_id,
            task_id,
            active_since,
        )

    _RESUMABLE_STATES = (
        SessionState.CREATED.value,
        SessionState.STARTING.value,
        SessionState.RUNNING.value,
        SessionState.WAITING_APPROVAL.value,
    )

    def _get_latest_resumable_sync(
        self,
        project_id: str,
        task_id: str | None,
        active_since: datetime | None = None,
    ) -> SessionRecord | None:
        clauses = ["project_id = ?", f"state IN ({', '.join('?' * len(self._RESUMABLE_STATES))})"]
        params: list[object] = [project_id, *self._RESUMABLE_STATES]
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if active_since is not None:
            clauses.append("updated_at >= ?")
            params.append(active_since.astimezone(UTC).isoformat())

        with self._connect() as connection:
            row = connection.execute(
                f"""
                SELECT *
                FROM coder_sessions
                WHERE {' AND '.join(clauses)}
                ORDER BY updated_at DESC, session_id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()

        return self._row_to_session(row) if row is not None else None

    # Non-terminal states a session can be left in when its host goes away without stop/cancel.
    _EXPIRABLE_STATES = (*_RESUMABLE_STATES, SessionState.CANCELLING.value)

    async def touch(self, session_id: str) -> bool:
        """Record activity on a non-terminal session. Returns False if it is unknown or terminal."""
        return await asyncio.to_thread(self._touch_sync, session_id)

    def _touch_sync(self, session_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                f"""
                UPDATE coder_sessions
                SET updated_at = ?
                WHERE session_id = ?
                  AND state IN ({', '.join('?' * len(self._EXPIRABLE_STATES))})
                """,
                (datetime.now(UTC).isoformat(), session_id, *self._EXPIRABLE_STATES),
            )
        return cursor.rowcount > 0

    async def expire_stale(self, idle_before: datetime) -> tuple[str, ...]:
        """Mark non-terminal sessions idle since before `idle_before` as failed.

        Sessions that still own a PENDING approval are kept, so an approval the user has
        not answered yet is never orphaned. Returns the expired session ids.
        """
        return await asyncio.to_thread(self._expire_stale_sync, idle_before)

    def _expire_stale_sync(self, idle_before: datetime) -> tuple[str, ...]:
        cutoff = idle_before.astimezone(UTC).isoformat()
        placeholders = ", ".join("?" * len(self._EXPIRABLE_STATES))
        with self._connect() as connection:
            has_approvals = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pending_approvals'"
            ).fetchone()
            keep_pending = (
                "AND session_id NOT IN (SELECT session_id FROM pending_approvals "
                "WHERE status = 'PENDING' AND session_id IS NOT NULL)"
                if has_approvals
                else ""
            )
            where = f"state IN ({placeholders}) AND updated_at < ? {keep_pending}"
            params = (*self._EXPIRABLE_STATES, cutoff)
            ids = tuple(
                str(row["session_id"])
                for row in connection.execute(
                    f"SELECT session_id FROM coder_sessions WHERE {where} ORDER BY session_id", params
                ).fetchall()
            )
            if ids:
                connection.execute(
                    f"UPDATE coder_sessions SET state = ?, updated_at = ? WHERE {where}",
                    (SessionState.FAILED.value, datetime.now(UTC).isoformat(), *params),
                )
        return ids

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> SessionRecord:
        context = ExecutionContext(
            workspace_id=str(row["workspace_id"]),
            user_id=row["user_id"],
            agent_id=row["agent_id"],
            session_id=row["context_session_id"],
            task_id=row["task_id"],
            project_id=row["project_id"],
        )

        return SessionRecord(
            session_id=str(row["session_id"]),
            context=context,
            runtime_id=row["runtime_id"],
            model_id=row["model_id"],
            state=SessionState(str(row["state"])),
        )
