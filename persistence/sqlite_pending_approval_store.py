from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_APPROVAL_MAX_AGE_SECONDS: float = 86400.0  # 24 hours


def _utc_iso_now() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_optional_id(value: Any) -> str | None:
    if value is None:
        return None
    text = value.strip() if isinstance(value, str) else str(value).strip()
    return text or None


def _canonical_arguments_json(arguments: Any, *, redact: bool = False) -> str:
    if arguments is None:
        normalized: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        normalized = arguments
    elif hasattr(arguments, "items"):
        normalized = dict(arguments.items())
    else:
        raise ValueError("approval arguments must be a mapping.")
    raw_json = json.dumps(normalized, sort_keys=True)
    if redact:
        try:
            from core.security_scanner import SecretRedactor
            return SecretRedactor.redact_json(raw_json)
        except Exception:
            return json.dumps({"redaction": "[REDACTED_SECRET]"})
    return raw_json


class SqlitePendingApprovalStore:
    """Durable SQLite-backed store for pending tool approval requests.

    Pending approvals are written to disk immediately so they survive process
    restarts or host switches.  The Control Plane and CoderAgent load them on
    startup/resume and verify approval status, session/project boundaries,
    and expiration TTL before continuing execution.
    """

    def __init__(
        self,
        database_path: str | Path,
        *,
        default_max_age_seconds: float = DEFAULT_APPROVAL_MAX_AGE_SECONDS,
    ) -> None:
        self._database_path = Path(database_path)
        self._default_max_age_seconds = default_max_age_seconds

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        conn = sqlite3.connect(self._database_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize_sync(self) -> None:
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_approvals (
                    tool_call_id     TEXT PRIMARY KEY,
                    task_id          TEXT,
                    session_id       TEXT,
                    project_id       TEXT,
                    tool_name        TEXT NOT NULL,
                    arguments_json   TEXT NOT NULL DEFAULT '{}',
                    reason           TEXT NOT NULL DEFAULT '',
                    risk_explanation TEXT NOT NULL DEFAULT '',
                    prompt           TEXT NOT NULL DEFAULT '',
                    status           TEXT NOT NULL DEFAULT 'PENDING',
                    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
                    expires_at       TEXT,
                    resolved_at      TEXT,
                    resolution_note  TEXT,
                    executed_at      TEXT,
                    execution_result_json TEXT
                )
                """
            )
            # Schema migrations for backward compatibility using PRAGMA introspection
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(pending_approvals)").fetchall()
            }
            for col, col_type in (
                ("session_id", "TEXT"),
                ("project_id", "TEXT"),
                ("status", "TEXT NOT NULL DEFAULT 'PENDING'"),
                ("expires_at", "TEXT"),
                ("resolved_at", "TEXT"),
                ("resolution_note", "TEXT"),
                ("executed_at", "TEXT"),
                ("execution_result_json", "TEXT"),
            ):
                if col not in existing_cols:
                    try:
                        conn.execute(f"ALTER TABLE pending_approvals ADD COLUMN {col} {col_type}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" in str(exc).lower():
                            pass
                        else:
                            raise

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_approvals_task
                ON pending_approvals(task_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_approvals_session
                ON pending_approvals(session_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_approvals_project
                ON pending_approvals(project_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_approvals_status
                ON pending_approvals(status)
                """
            )

    def is_expired(self, approval: dict[str, Any], now: datetime | None = None) -> bool:
        """Determines whether a pending approval record has exceeded its expiration TTL."""
        ref_now = now or datetime.now(UTC)
        expires_at_str = approval.get("expires_at")
        if expires_at_str:
            try:
                exp_dt = datetime.fromisoformat(expires_at_str)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=UTC)
                return ref_now >= exp_dt
            except (ValueError, TypeError):
                pass

        created_at_str = approval.get("created_at")
        if created_at_str:
            try:
                created_dt = datetime.fromisoformat(created_at_str)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=UTC)
                return (ref_now - created_dt).total_seconds() >= self._default_max_age_seconds
            except (ValueError, TypeError):
                pass
        return False

    async def save(self, approval: dict[str, Any]) -> None:
        await asyncio.to_thread(self._save_sync, approval)

    def _save_sync(self, approval: dict[str, Any]) -> None:
        tool_call_id = approval["tool_call_id"]
        now_dt = datetime.now(UTC)
        incoming_session = _normalize_optional_id(approval.get("session_id"))
        incoming_project = _normalize_optional_id(approval.get("project_id"))
        incoming_tool = _normalize_optional_id(approval.get("tool_name"))
        incoming_task = _normalize_optional_id(approval.get("task_id"))

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM pending_approvals WHERE tool_call_id = ?",
                (tool_call_id,),
            ).fetchone()

            if existing is not None:
                existing_dict = self._row_to_dict(existing)
                # 1. Symmetric scope & identity consistency checks - fail closed (no adoption or omission bypass)
                for field, label, incoming_val in (
                    ("session_id", "sessions", incoming_session),
                    ("project_id", "projects", incoming_project),
                    ("task_id", "tasks", incoming_task),
                    ("tool_name", "tool_name", incoming_tool),
                ):
                    existing_val = _normalize_optional_id(existing_dict.get(field))
                    if existing_val != incoming_val:
                        if existing_val is None:
                            raise ValueError(
                                f"Cannot assign {field} '{incoming_val}' to existing approval "
                                f"{tool_call_id} with missing {field} ownership"
                            )
                        if incoming_val is None:
                            raise ValueError(
                                f"Cannot overwrite {field}-owned approval {tool_call_id} without "
                                f"matching {field} (existing: {existing_val})"
                            )
                        raise ValueError(
                            f"tool_call_id collision across {label}: {tool_call_id} "
                            f"({existing_val} != {incoming_val})"
                        )

                # 2. Terminal state / resurrection check (only PENDING checks TTL expiration)
                existing_status = existing_dict.get("status", "PENDING")
                is_curr_expired = existing_status == "EXPIRED" or (
                    existing_status == "PENDING" and self.is_expired(existing_dict, now_dt)
                )
                if existing_status in {"APPROVED", "REJECTED", "EXPIRED"} or is_curr_expired:
                    term_reason = (
                        "EXPIRED"
                        if existing_status == "PENDING" and is_curr_expired
                        else existing_status
                    )
                    raise ValueError(
                        f"Cannot resurrect terminal/expired approval {tool_call_id} "
                        f"(current status: {term_reason})"
                    )
                if approval.get("status", "PENDING") != "PENDING":
                    raise ValueError(
                        f"Cannot transition approval {tool_call_id} via save(); use claim_and_resolve()"
                    )

                # 3. Operation payload immutability: existing PENDING arguments cannot change,
                #    and fail closed when redaction prevents verifying raw equivalence.
                if "arguments" in approval:
                    existing_raw_json = _canonical_arguments_json(existing_dict.get("arguments"))
                    incoming_raw_json = _canonical_arguments_json(approval.get("arguments"))
                    incoming_redacted_json = _canonical_arguments_json(
                        approval.get("arguments"), redact=True
                    )
                    redaction_involved = (
                        "[REDACTED_" in existing_raw_json
                        or incoming_raw_json != incoming_redacted_json
                    )
                    if redaction_involved or existing_raw_json != incoming_raw_json:
                        raise ValueError(
                            f"Cannot verify or modify arguments of existing PENDING approval {tool_call_id}"
                        )

                # 4. Idempotent re-save of PENDING: preserve identity, arguments, created_at, expires_at
                reason_val = approval.get("reason", existing_dict.get("reason", ""))
                risk_val = approval.get("risk_explanation", existing_dict.get("risk_explanation", ""))
                try:
                    from core.security_scanner import SecretRedactor
                    reason_val = SecretRedactor.redact(reason_val)
                    risk_val = SecretRedactor.redact(risk_val)
                except Exception:
                    pass
                conn.execute(
                    """
                    UPDATE pending_approvals
                    SET reason = ?, risk_explanation = ?, prompt = ?
                    WHERE tool_call_id = ? AND status = 'PENDING'
                    """,
                    (
                        reason_val,
                        risk_val,
                        approval.get("prompt", existing_dict.get("prompt", "")),
                        tool_call_id,
                    ),
                )
                return

            # Brand new approval record insertion
            created_at = approval.get("created_at") or now_dt.isoformat()
            expires_at = approval.get("expires_at")
            if not expires_at:
                try:
                    c_dt = datetime.fromisoformat(created_at)
                    if c_dt.tzinfo is None:
                        c_dt = c_dt.replace(tzinfo=UTC)
                except (ValueError, TypeError):
                    c_dt = now_dt
                expires_at = (c_dt + timedelta(seconds=self._default_max_age_seconds)).isoformat()

            status = approval.get("status", "PENDING")

            reason = approval.get("reason", "")
            risk_explanation = approval.get("risk_explanation", "")
            raw_args = _canonical_arguments_json(approval.get("arguments"))
            try:
                from core.security_scanner import SecretRedactor
                reason = SecretRedactor.redact(reason)
                risk_explanation = SecretRedactor.redact(risk_explanation)
                arguments_json = SecretRedactor.redact_json(raw_args)
            except Exception:
                reason = "[REDACTED_SECRET]"
                risk_explanation = "[REDACTED_SECRET]"
                arguments_json = json.dumps({"redaction": "[REDACTED_SECRET]"})

            conn.execute(
                """
                INSERT INTO pending_approvals
                    (tool_call_id, task_id, session_id, project_id, tool_name,
                     arguments_json, reason, risk_explanation, prompt, status,
                     created_at, expires_at, resolved_at, resolution_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tool_call_id,
                    incoming_task,
                    incoming_session,
                    incoming_project,
                    incoming_tool or "",
                    arguments_json,
                    reason,
                    risk_explanation,
                    approval.get("prompt", "May MyAgent perform this sensitive action?"),
                    status,
                    created_at,
                    expires_at,
                    approval.get("resolved_at"),
                    approval.get("resolution_note"),
                ),
            )

    async def resolve(
        self,
        tool_call_id: str,
        *,
        status: str = "APPROVED",
        session_id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        note: str = "",
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(
            self._resolve_sync,
            tool_call_id,
            status=status,
            session_id=session_id,
            project_id=project_id,
            task_id=task_id,
            note=note,
        )

    async def claim_and_resolve(
        self,
        tool_call_id: str,
        *,
        status: str = "APPROVED",
        session_id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        res = await asyncio.to_thread(
            self._resolve_sync,
            tool_call_id,
            status=status,
            session_id=session_id,
            project_id=project_id,
            task_id=task_id,
            note=note,
        )
        if res is None:
            raise KeyError(f"no pending approval for tool call: {tool_call_id}")
        return res

    def _claim_and_resolve_sync(
        self,
        tool_call_id: str,
        *,
        status: str = "APPROVED",
        session_id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        res = self._resolve_sync(
            tool_call_id,
            status=status,
            session_id=session_id,
            project_id=project_id,
            task_id=task_id,
            note=note,
        )
        if res is None:
            raise KeyError(f"no pending approval for tool call: {tool_call_id}")
        return res

    def _resolve_sync(
        self,
        tool_call_id: str,
        *,
        status: str = "APPROVED",
        session_id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        note: str = "",
    ) -> dict[str, Any] | None:
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE tool_call_id = ?",
                (tool_call_id,),
            ).fetchone()
            if not row:
                return None

            rec = self._row_to_dict(row)
            curr_status = rec.get("status", "PENDING")

            # Scope checks
            if session_id and rec.get("session_id") and rec.get("session_id") != session_id:
                raise ValueError(
                    f"Approval session mismatch: {rec.get('session_id')} != {session_id}"
                )
            if project_id and rec.get("project_id") and rec.get("project_id") != project_id:
                raise ValueError(
                    f"Approval project mismatch: {rec.get('project_id')} != {project_id}"
                )
            if task_id and rec.get("task_id") != task_id:
                raise ValueError(
                    f"Approval task mismatch: {rec.get('task_id')} != {task_id}"
                )

            # Terminal state check MUST run before TTL expiration so terminal records stay immutable.
            if curr_status in {"APPROVED", "REJECTED", "EXPIRED"} or curr_status != "PENDING":
                raise ValueError(
                    f"Approval for tool call {tool_call_id} is in non-pending state: {curr_status}"
                )

            # Only PENDING approvals transition to EXPIRED when TTL elapses.
            if self.is_expired(rec, now_dt):
                conn.execute(
                    """
                    UPDATE pending_approvals
                    SET status = 'EXPIRED', resolved_at = ?, resolution_note = ?
                    WHERE tool_call_id = ? AND status = 'PENDING'
                    """,
                    (now_iso, "Approval TTL expired prior to execution", tool_call_id),
                )
                conn.commit()
                raise PermissionError(
                    f"Approval for tool call {tool_call_id} has expired (TTL elapsed)"
                )

            try:
                from core.security_scanner import SecretRedactor
                clean_note = SecretRedactor.redact(note)
            except Exception:
                clean_note = note

            # Atomic CAS update: exactly one winner
            cur = conn.execute(
                """
                UPDATE pending_approvals
                SET status = ?, resolved_at = ?, resolution_note = ?
                WHERE tool_call_id = ? AND status = 'PENDING'
                """,
                (status, now_iso, clean_note, tool_call_id),
            )
            if cur.rowcount != 1:
                raise ValueError(
                    f"Approval for tool call {tool_call_id} was claimed or resolved concurrently by another request"
                )

            updated_row = conn.execute(
                "SELECT * FROM pending_approvals WHERE tool_call_id = ?",
                (tool_call_id,),
            ).fetchone()
            return self._row_to_dict(updated_row) if updated_row else None

    async def record_execution(
        self,
        tool_call_id: str,
        *,
        execution_success: bool,
        result: dict[str, Any] | None = None,
        executed_at: str | None = None,
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(
            self._record_execution_sync,
            tool_call_id,
            execution_success=execution_success,
            result=result,
            executed_at=executed_at,
        )

    def _record_execution_sync(
        self,
        tool_call_id: str,
        *,
        execution_success: bool,
        result: dict[str, Any] | None = None,
        executed_at: str | None = None,
    ) -> dict[str, Any] | None:
        now_iso = executed_at or _utc_iso_now()
        raw_json = json.dumps(result or {"success": execution_success})
        try:
            from core.security_scanner import SecretRedactor
            res_json = SecretRedactor.redact_json(raw_json)
        except Exception:
            res_json = json.dumps({"redaction": "[REDACTED_SECRET]"})
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pending_approvals
                SET executed_at = ?, execution_result_json = ?
                WHERE tool_call_id = ?
                """,
                (now_iso, res_json, tool_call_id),
            )
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE tool_call_id = ?",
                (tool_call_id,),
            ).fetchone()
            return self._row_to_dict(row) if row else None

    async def get(self, tool_call_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._get_sync, tool_call_id)

    def _get_sync(self, tool_call_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE tool_call_id = ?",
                (tool_call_id,),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    async def list_by_session(
        self,
        session_id: str,
        *,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_by_session_sync, session_id, active_only=active_only)

    def _list_by_session_sync(
        self,
        session_id: str,
        *,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pending_approvals WHERE session_id = ? ORDER BY created_at",
                (session_id,),
            ).fetchall()
        records = [self._row_to_dict(r) for r in rows]
        if active_only:
            records = [
                r for r in records
                if r.get("status") == "PENDING" and not self.is_expired(r)
            ]
        return records

    async def list_by_project(
        self,
        project_id: str,
        *,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_by_project_sync, project_id, active_only=active_only)

    def _list_by_project_sync(
        self,
        project_id: str,
        *,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pending_approvals WHERE project_id = ? ORDER BY created_at",
                (project_id,),
            ).fetchall()
        records = [self._row_to_dict(r) for r in rows]
        if active_only:
            records = [
                r for r in records
                if r.get("status") == "PENDING" and not self.is_expired(r)
            ]
        return records

    async def list_by_task(
        self,
        task_id: str,
        *,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_by_task_sync, task_id, active_only=active_only)

    def _list_by_task_sync(
        self,
        task_id: str,
        *,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pending_approvals WHERE task_id = ? ORDER BY created_at",
                (task_id,),
            ).fetchall()
        records = [self._row_to_dict(r) for r in rows]
        if active_only:
            records = [
                r for r in records
                if r.get("status") == "PENDING" and not self.is_expired(r)
            ]
        return records

    async def list_all(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_all_sync, active_only=active_only)

    def _list_all_sync(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pending_approvals ORDER BY created_at"
            ).fetchall()
        records = [self._row_to_dict(r) for r in rows]
        if active_only:
            records = [
                r for r in records
                if r.get("status") == "PENDING" and not self.is_expired(r)
            ]
        return records

    async def delete(self, tool_call_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._delete_sync, tool_call_id)

    def _delete_sync(self, tool_call_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE tool_call_id = ?",
                (tool_call_id,),
            ).fetchone()
            if row:
                conn.execute(
                    "DELETE FROM pending_approvals WHERE tool_call_id = ?",
                    (tool_call_id,),
                )
        return self._row_to_dict(row) if row else None

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["arguments"] = json.loads(d.pop("arguments_json", "{}"))
        return d
