from __future__ import annotations

import copy
import hashlib
import hmac
import inspect
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from typing import Any

from core.context import ExecutionContext
from core.events import AgentEvent, EventType
from core.orchestrator import Orchestrator


def _canonical_args_json(arguments: Mapping[str, object]) -> str:
    return json.dumps(dict(arguments), sort_keys=True)


def _bound_operation_signature(
    tool_name: str,
    arguments: Mapping[str, object],
    context: ExecutionContext,
) -> tuple[str, str, str | None, str | None]:
    return (
        tool_name,
        _canonical_args_json(arguments),
        getattr(context, "project_id", None),
        getattr(context, "task_id", None),
    )


def _canonical_payload_digest(
    tool_name: str,
    arguments: Mapping[str, object],
    context: ExecutionContext,
) -> str:
    sig = _bound_operation_signature(tool_name, arguments, context)
    serialized = json.dumps(sig, sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class CoderAgent:
    def __init__(
        self,
        orchestrator: Orchestrator,
        *,
        approval_store: Any | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        self._approval_store = approval_store
        self._pending_approvals: dict[
            tuple[str, str],
            tuple[str, Mapping[str, object], ExecutionContext],
        ] = {}
        self._pending_arg_digests: dict[tuple[str, str], str] = {}
        self._resolving_keys: set[tuple[str, str]] = set()

    async def run(
        self,
        message: str,
        context: ExecutionContext,
    ) -> AsyncIterator[AgentEvent]:
        session_id = await self._orchestrator.start_session(context)

        async for event in self.run_session(
            session_id,
            message,
            context,
        ):
            yield event

    async def run_session(
        self,
        session_id: str,
        message: str,
        context: ExecutionContext,
    ) -> AsyncIterator[AgentEvent]:
        session_context = await self._resume_context(
            session_id,
            context,
        )

        await self._orchestrator.send(
            session_id,
            message,
            session_context,
        )

        async for event in self._stream_session_events(
            session_id,
            session_context,
        ):
            yield event

    async def attach_session(
        self,
        session_id: str,
        context: ExecutionContext,
    ) -> AsyncIterator[AgentEvent]:
        session_context = await self._resume_context(
            session_id,
            context,
        )

        async for event in self._stream_session_events(
            session_id,
            session_context,
        ):
            yield event

    async def _resume_context(
        self,
        session_id: str,
        context: ExecutionContext,
    ) -> ExecutionContext:
        if not session_id.strip():
            raise ValueError("session_id must not be empty")

        session_context = replace(context, session_id=session_id)

        await self._orchestrator.resume_session(
            session_id,
            session_context,
        )

        return session_context

    async def _stream_session_events(
        self,
        session_id: str,
        session_context: ExecutionContext,
    ) -> AsyncIterator[AgentEvent]:
        async for event in self._orchestrator.stream_events(session_id):
            if event.type is not EventType.TOOL_USE:
                yield event
                continue

            yield event

            tool_call_id = event.payload.get("tool_call_id")
            tool_name = event.payload.get("name")
            arguments = event.payload.get("arguments", {})

            if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                raise ValueError("tool_use event requires tool_call_id")
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise ValueError("tool_use event requires tool name")
            if not isinstance(arguments, Mapping):
                raise TypeError("tool_use arguments must be a mapping")

            try:
                exec_params = inspect.signature(self._orchestrator.execute_tool).parameters
                if "publish_waiting_approval" in exec_params:
                    result = await self._orchestrator.execute_tool(
                        tool_name,
                        arguments,
                        session_context,
                        publish_waiting_approval=False,
                    )
                else:
                    result = await self._orchestrator.execute_tool(
                        tool_name,
                        arguments,
                        session_context,
                    )
            except Exception as exc:  # noqa: BLE001
                result = {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                }

            if result.get("status") == "approval_required":
                cache_key = (session_id, tool_call_id)
                existing_cached = self._pending_approvals.get(cache_key)
                if existing_cached is not None:
                    if _bound_operation_signature(*existing_cached) != _bound_operation_signature(
                        tool_name,
                        arguments,
                        session_context,
                    ):
                        raise ValueError(
                            f"Duplicate pending approval for tool_call_id '{tool_call_id}' "
                            "with incompatible operation or scope"
                        )

                raw_args_copy = copy.deepcopy(dict(arguments))
                # Serialize and digest before any side effect so a non-JSON argument
                # cannot leave a half-registered approval behind.
                digest: str | None = None
                try:
                    if "[REDACTED_" not in _canonical_args_json(raw_args_copy):
                        digest = _canonical_payload_digest(
                            tool_name,
                            raw_args_copy,
                            session_context,
                        )
                except (TypeError, ValueError) as exc:
                    result = {
                        "status": "error",
                        "error_type": type(exc).__name__,
                        "message": "tool arguments are not JSON-serializable",
                    }

            if result.get("status") == "approval_required":
                if self._approval_store is not None:
                    approval_rec = {
                        "tool_call_id": tool_call_id,
                        "session_id": session_id,
                        "task_id": session_context.task_id,
                        "project_id": getattr(session_context, "project_id", None),
                        "tool_name": tool_name,
                        "arguments": copy.deepcopy(raw_args_copy),
                        "reason": result.get("reason", ""),
                        "risk_explanation": result.get("risk_explanation", ""),
                        "prompt": result.get("prompt", "May MyAgent perform this sensitive action?"),
                        "status": "PENDING",
                    }
                    if hasattr(self._approval_store, "save"):
                        await self._approval_store.save(approval_rec)
                    elif hasattr(self._approval_store, "_save_sync"):
                        self._approval_store._save_sync(approval_rec)

                if existing_cached is None:
                    self._pending_approvals[cache_key] = (
                        tool_name,
                        raw_args_copy,
                        session_context,
                    )
                    if digest is not None:
                        self._pending_arg_digests[cache_key] = digest

                if hasattr(self._orchestrator, "publish_waiting_approval"):
                    await self._orchestrator.publish_waiting_approval(session_id)

            event_type = (
                EventType.TOOL_CONFIRM
                if result.get("status") == "approval_required"
                else EventType.TOOL_RESULT
            )

            yield AgentEvent(
                type=event_type,
                session_id=session_id,
                agent_id=session_context.agent_id,
                task_id=session_context.task_id,
                payload={
                    "tool_call_id": tool_call_id,
                    "name": tool_name,
                    "result": result,
                },
            )

            if result.get("status") != "approval_required":
                await self._orchestrator.submit_tool_result(
                    session_id,
                    tool_call_id,
                    result,
                    session_context,
                )


    def restore_pending_approvals(
        self,
        session_id: str,
        history: tuple[Mapping[str, object], ...],
        context: ExecutionContext,
    ) -> tuple[str, ...]:
        """Rebuild unresolved approval state.

        Prefers the durable approval store (scoped by session and project,
        filtering out resolved, rejected, and expired approvals).
        Falls back to scanning durable tool history only for backward compatibility
        with legacy pre-hardening sessions.
        """
        if not session_id.strip():
            raise ValueError("session_id must not be empty")

        session_context = replace(context, session_id=session_id)
        pending: dict[
            str,
            tuple[str, Mapping[str, object], ExecutionContext],
        ] = {}

        # 1. Query all durable records for the session (active records and tombstones)
        known_durable_tool_ids: set[str] = set()
        if self._approval_store is not None:
            records = []
            if hasattr(self._approval_store, "_list_by_session_sync"):
                records = self._approval_store._list_by_session_sync(
                    session_id,
                    active_only=False,
                )
            elif hasattr(self._approval_store, "list_by_session_sync"):
                records = self._approval_store.list_by_session_sync(
                    session_id,
                    active_only=False,
                )

            context_project_id = getattr(context, "project_id", None)
            for rec in records:
                tool_call_id = rec.get("tool_call_id")
                if not tool_call_id:
                    continue
                known_durable_tool_ids.add(tool_call_id)

                status = rec.get("status")
                is_exp = (
                    self._approval_store.is_expired(rec)
                    if hasattr(self._approval_store, "is_expired")
                    else False
                )
                rec_project_id = rec.get("project_id")
                scope_mismatch = bool(
                    context_project_id
                    and rec_project_id
                    and rec_project_id != context_project_id
                )

                if status == "PENDING" and not is_exp and not scope_mismatch:
                    name = rec.get("tool_name", "")
                    arguments = rec.get("arguments", {})
                    pending[tool_call_id] = (
                        name,
                        copy.deepcopy(dict(arguments)) if isinstance(arguments, Mapping) else {},
                        session_context,
                    )
                else:
                    # Durable record exists but is expired, approved, rejected, or scope mismatch.
                    # It acts as an authoritative tombstone and MUST NOT be restored.
                    pass

        # 2. History fallback: reconstruct ONLY legacy tool_call_ids for which NO durable row exists
        legacy_pending: dict[
            str,
            tuple[str, Mapping[str, object], ExecutionContext],
        ] = {}
        for item in history:
            metadata = item.get("metadata", {})
            if not isinstance(metadata, Mapping):
                continue

            event_type = metadata.get("event_type")
            tool_call_id = metadata.get("tool_call_id")

            if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                continue

            # If a durable record exists for this tool_call_id, durable store is authoritative
            if tool_call_id in known_durable_tool_ids:
                continue

            if event_type == EventType.TOOL_RESULT.value:
                legacy_pending.pop(tool_call_id, None)
                continue

            if event_type != EventType.TOOL_USE.value:
                continue

            # Provenance validation: only model/assistant messages can initiate tool calls
            msg_role = metadata.get("role") or item.get("role")
            if msg_role not in {"assistant", "model", None}:
                continue

            # Scope validation: cannot adopt tool calls with conflicting session or project metadata
            if metadata.get("session_id") and metadata.get("session_id") != session_id:
                continue
            context_project_id = getattr(context, "project_id", None)
            if (
                context_project_id
                and metadata.get("project_id")
                and metadata.get("project_id") != context_project_id
            ):
                continue

            name = metadata.get("name")
            arguments: object = {}

            content = item.get("content")
            if isinstance(content, str):
                try:
                    payload = json.loads(content)
                except json.JSONDecodeError:
                    payload = None

                if isinstance(payload, Mapping):
                    if not isinstance(name, str) or not name.strip():
                        name = payload.get("name")
                    arguments = payload.get("arguments", {})

            if not isinstance(name, str) or not name.strip():
                continue
            if not isinstance(arguments, Mapping):
                continue

            legacy_pending[tool_call_id] = (
                name,
                copy.deepcopy(dict(arguments)),
                session_context,
            )

        for tool_call_id, val in legacy_pending.items():
            if tool_call_id not in known_durable_tool_ids:
                pending[tool_call_id] = val
                # Bring legacy approval immediately into durable store governance if store is active
                if self._approval_store is not None and hasattr(self._approval_store, "_save_sync"):
                    try:
                        self._approval_store._save_sync({
                            "tool_call_id": tool_call_id,
                            "session_id": session_id,
                            "project_id": getattr(context, "project_id", None),
                            "task_id": getattr(context, "task_id", None),
                            "tool_name": val[0],
                            "arguments": val[1],
                            "status": "PENDING",
                        })
                    except Exception:
                        pass

        for key in tuple(self._pending_approvals):
            if key[0] == session_id:
                self._pending_approvals.pop(key)
        for key in tuple(self._pending_arg_digests):
            if key[0] == session_id:
                self._pending_arg_digests.pop(key)

        for tool_call_id, value in pending.items():
            cache_key = (session_id, tool_call_id)
            self._pending_approvals[cache_key] = value
            if "[REDACTED_" not in _canonical_args_json(value[1]):
                self._pending_arg_digests[cache_key] = _canonical_payload_digest(*value)

        return tuple(pending)

    @staticmethod
    def _verify_store_record_binding(
        tool_call_id: str,
        tool_name: str,
        arguments: Mapping[str, object],
        store_rec: Mapping[str, Any],
        *,
        has_verified_digest: bool,
        require_executable_payload: bool = True,
        expected_task_id: str | None = None,
    ) -> None:
        stored_tool = store_rec.get("tool_name")
        if stored_tool and stored_tool != tool_name:
            raise ValueError(
                f"Approval execution mismatch for {tool_call_id}: "
                f"tool '{stored_tool}' != '{tool_name}'"
            )
        stored_task = store_rec.get("task_id")
        if expected_task_id and stored_task and stored_task != expected_task_id:
            raise ValueError(
                f"Approval execution mismatch for {tool_call_id}: task scope differs"
            )
        cached_json = _canonical_args_json(arguments)
        stored_args = store_rec.get("arguments")
        if "[REDACTED_" in cached_json:
            if require_executable_payload:
                raise ValueError(
                    f"Approval execution failed closed for {tool_call_id}: "
                    "trustworthy original raw arguments are missing (redacted placeholder)"
                )
            # When explicitly rejecting (approved=False) an unrecoverable redacted approval,
            # still enforce structural/unredacted field consistency before marking REJECTED.
            if isinstance(stored_args, Mapping):
                stored_json = _canonical_args_json(stored_args)
                if stored_json != cached_json:
                    raise ValueError(
                        f"Approval rejection payload mismatch for {tool_call_id}"
                    )
            return
        if not isinstance(stored_args, Mapping):
            return
        stored_json = _canonical_args_json(stored_args)
        if "[REDACTED_" in stored_json:
            # Never treat SecretRedactor equivalence as proof of raw payload equality:
            # require the SHA-256 raw operation digest captured at registration time,
            # plus exact match on keys and every unredacted field stored in SQLite.
            if require_executable_payload and not has_verified_digest:
                raise ValueError(
                    f"Approval execution payload unverifiable for redacted record {tool_call_id}"
                )
            if set(arguments.keys()) != set(stored_args.keys()):
                raise ValueError(
                    f"Approval execution payload key mismatch for {tool_call_id}"
                )
            for key_name, stored_val in stored_args.items():
                stored_val_json = json.dumps(stored_val, sort_keys=True)
                if "[REDACTED_" not in stored_val_json:
                    cached_val_json = json.dumps(arguments.get(key_name), sort_keys=True)
                    if cached_val_json != stored_val_json:
                        raise ValueError(
                            f"Approval execution payload mismatch for {tool_call_id}"
                        )
        elif cached_json != stored_json:
            raise ValueError(
                f"Approval execution payload mismatch for {tool_call_id}"
            )

    async def _close_claimed_without_execution(
        self,
        session_id: str,
        tool_call_id: str,
        context: ExecutionContext,
        *,
        approved: bool,
        submit_result: bool,
        error: Exception,
    ) -> None:
        """Settle an approval that was claimed but failed post-claim verification.

        The row is already terminal, so the call cannot be retried. Record that it never
        executed and, when this agent owns the session hand-off, report the failure so the
        session does not stay in WAITING_APPROVAL.
        """
        result: dict[str, object] = {
            "status": "error",
            "error_type": type(error).__name__,
            "message": str(error),
        }
        if (
            approved
            and self._approval_store is not None
            and hasattr(self._approval_store, "record_execution")
        ):
            await self._approval_store.record_execution(
                tool_call_id,
                execution_success=False,
                result=result,
            )
        if submit_result:
            await self._orchestrator.submit_tool_result(
                session_id,
                tool_call_id,
                result,
                context,
            )

    async def resolve_tool_approval(
        self,
        session_id: str,
        tool_call_id: str,
        *,
        approved: bool,
        submit_result: bool = True,
    ) -> AgentEvent:
        key = (session_id, tool_call_id)
        if key in self._resolving_keys or key not in self._pending_approvals:
            raise KeyError(f"no pending approval for tool call: {tool_call_id}")

        self._resolving_keys.add(key)
        try:
            tool_name, arguments, context = self._pending_approvals[key]
            expected_digest = self._pending_arg_digests.get(key)
            has_verified_digest = expected_digest is not None
            # A tampered cache entry must stay rejectable, so the digest gates execution only.
            if approved and expected_digest is not None:
                actual_digest = _canonical_payload_digest(tool_name, arguments, context)
                if not hmac.compare_digest(actual_digest, expected_digest):
                    raise ValueError(
                        f"Approval execution digest mismatch for {tool_call_id}"
                    )

            # Pre-claim binding check BEFORE claim_and_resolve() mutates durable store
            if self._approval_store is not None:
                pre_rec: Mapping[str, Any] | None = None
                if hasattr(self._approval_store, "get"):
                    pre_rec = await self._approval_store.get(tool_call_id)
                elif hasattr(self._approval_store, "_get_sync"):
                    pre_rec = self._approval_store._get_sync(tool_call_id)
                if isinstance(pre_rec, Mapping):
                    self._verify_store_record_binding(
                        tool_call_id,
                        tool_name,
                        arguments,
                        pre_rec,
                        has_verified_digest=has_verified_digest,
                        require_executable_payload=approved,
                        expected_task_id=getattr(context, "task_id", None),
                    )

            # The cache entry stays until the durable claim succeeds, so a failed or
            # interrupted claim leaves the approval retryable instead of lost.
            resolved_rec: Mapping[str, Any] | None = None
            if self._approval_store is not None:
                new_status = "APPROVED" if approved else "REJECTED"
                note = f"Resolved with approved={approved}"
                context_project_id = getattr(context, "project_id", None)
                if hasattr(self._approval_store, "claim_and_resolve"):
                    resolved_rec = await self._approval_store.claim_and_resolve(
                        tool_call_id,
                        status=new_status,
                        session_id=session_id,
                        project_id=context_project_id,
                        note=note,
                    )
                elif hasattr(self._approval_store, "resolve"):
                    resolved_rec = await self._approval_store.resolve(
                        tool_call_id,
                        status=new_status,
                        session_id=session_id,
                        project_id=context_project_id,
                        note=note,
                    )
                elif hasattr(self._approval_store, "_resolve_sync"):
                    resolved_rec = self._approval_store._resolve_sync(
                        tool_call_id,
                        status=new_status,
                        session_id=session_id,
                        project_id=context_project_id,
                        note=note,
                    )

            self._pending_approvals.pop(key, None)
            self._pending_arg_digests.pop(key, None)

            if isinstance(resolved_rec, Mapping):
                try:
                    self._verify_store_record_binding(
                        tool_call_id,
                        tool_name,
                        arguments,
                        resolved_rec,
                        has_verified_digest=has_verified_digest,
                        require_executable_payload=approved,
                        expected_task_id=getattr(context, "task_id", None),
                    )
                except ValueError as exc:
                    await self._close_claimed_without_execution(
                        session_id,
                        tool_call_id,
                        context,
                        approved=approved,
                        submit_result=submit_result,
                        error=exc,
                    )
                    raise
        finally:
            self._resolving_keys.discard(key)

        if approved:
            try:
                result = await self._orchestrator.execute_tool(
                    tool_name,
                    copy.deepcopy(dict(arguments)),
                    context,
                    approved=True,
                )
                exec_success = True if (isinstance(result, dict) and result.get("status") != "error") else False
            except Exception as exc:  # noqa: BLE001
                exec_success = False
                result = {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                }

            if self._approval_store is not None and hasattr(self._approval_store, "record_execution"):
                await self._approval_store.record_execution(
                    tool_call_id,
                    execution_success=exec_success,
                    result=result if isinstance(result, dict) else {},
                )
        else:
            result = {
                "status": "rejected",
                "tool": tool_name,
            }

        if submit_result:
            await self._orchestrator.submit_tool_result(
                session_id,
                tool_call_id,
                result,
                context,
            )

        return AgentEvent(
            type=EventType.TOOL_RESULT,
            session_id=session_id,
            agent_id=context.agent_id,
            task_id=context.task_id,
            payload={
                "tool_call_id": tool_call_id,
                "name": tool_name,
                "result": result,
            },
        )
