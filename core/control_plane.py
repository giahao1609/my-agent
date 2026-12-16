from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import inspect
import uuid
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .user_model_engine import UserModelEngine

from .agent_handoff_context import AgentHandoffContextBuilder
from .agent_run_service import AgentRunService
from .decision import DecisionOption, DecisionRecord, DecisionSeverity
from .decision_service import DecisionService
from .front_agent import (
    FrontAgentProgress,
    FrontAgentProgressStep,
    FrontAgentRequest,
    FrontAgentResultSummary,
    ResponseKind,
)
from .plan import PlanRecord, PlanStepState
from .plan_service import PlanService
from .plan_step_execution_coordinator import PlanStepExecutionCoordinator
from .plan_store import PlanStore
from .planning_coordinator import PlanningCoordinator
from .security_authorization import SecurityAuthorizationError
from .specialist_execution import (
    SpecialistExecutionResult,
    SpecialistRouter,
)
from .task import TaskRecord, TaskState
from .task_service import TaskService
from .task_store import TaskStore


DEFAULT_APPROVAL_MAX_AGE_SECONDS: float = 86400.0


def _normalize_optional_id(value: Any) -> str | None:
    if value is None:
        return None
    text = value.strip() if isinstance(value, str) else str(value).strip()
    return text or None


def _canonical_arguments_json(arguments: Any) -> str:
    if arguments is None:
        normalized: dict[str, Any] = {}
    elif isinstance(arguments, Mapping):
        normalized = dict(arguments)
    else:
        raise ValueError("approval arguments must be a mapping.")
    return json.dumps(normalized, sort_keys=True)


def _is_approval_expired(
    approval: Mapping[str, Any],
    *,
    now: datetime | None = None,
    default_max_age_seconds: float = DEFAULT_APPROVAL_MAX_AGE_SECONDS,
) -> bool:
    """Checks expires_at / created_at TTL against UTC now using SqlitePendingApprovalStore semantics."""
    ref_now = now or datetime.now(UTC)
    expires_at_str = approval.get("expires_at")
    if expires_at_str:
        try:
            exp_dt = datetime.fromisoformat(str(expires_at_str))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=UTC)
            return ref_now >= exp_dt
        except (ValueError, TypeError):
            pass

    created_at_str = approval.get("created_at")
    if created_at_str:
        try:
            created_dt = datetime.fromisoformat(str(created_at_str))
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=UTC)
            return (ref_now - created_dt).total_seconds() >= default_max_age_seconds
        except (ValueError, TypeError):
            pass
    return False


def validate_approval_response_payload(approval_response: Mapping[str, Any]) -> tuple[str, bool]:
    """Validates tool_call_id and strict boolean 'approved' without truthiness coercion."""
    if not isinstance(approval_response, Mapping):
        raise ValueError("approval_response must be a mapping.")
    raw_call_id = approval_response.get("tool_call_id")
    call_id = raw_call_id.strip() if isinstance(raw_call_id, str) else ""
    if not call_id:
        raise ValueError("approval_response must include a non-empty tool_call_id.")
    raw_approved = approval_response.get("approved")
    if not isinstance(raw_approved, bool):
        raise ValueError("approval_response['approved'] must be an explicit boolean.")
    return call_id, raw_approved


class PendingApprovalStore(Protocol):
    """Async store interface for durable pending tool approval requests."""

    async def save(self, approval: dict[str, Any]) -> None: ...
    async def get(self, tool_call_id: str) -> dict[str, Any] | None: ...
    async def list_by_task(self, task_id: str) -> list[dict[str, Any]]: ...
    async def list_all(self) -> list[dict[str, Any]]: ...
    async def delete(self, tool_call_id: str) -> dict[str, Any] | None: ...


class InMemoryPendingApprovalStore:
    """Default in-memory fallback (non-durable) for backwards compatibility.

    Production deployments should inject a SqlitePendingApprovalStore so that
    pending approvals survive process restarts and host switches.
    """

    def __init__(self, *, default_max_age_seconds: float = DEFAULT_APPROVAL_MAX_AGE_SECONDS) -> None:
        self._store: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._default_max_age_seconds = default_max_age_seconds

    def is_expired(self, approval: Mapping[str, Any], now: datetime | None = None) -> bool:
        """Determines whether an approval record has exceeded its expiration TTL."""
        return _is_approval_expired(
            approval,
            now=now,
            default_max_age_seconds=self._default_max_age_seconds,
        )

    async def save(self, approval: dict[str, Any]) -> None:
        async with self._lock:
            now_dt = datetime.now(UTC)
            tool_call_id = approval["tool_call_id"]
            incoming_session = _normalize_optional_id(approval.get("session_id"))
            incoming_project = _normalize_optional_id(approval.get("project_id"))
            incoming_tool = _normalize_optional_id(approval.get("tool_name"))
            incoming_task = _normalize_optional_id(approval.get("task_id"))
            existing = self._store.get(tool_call_id)

            if existing is not None:
                for field, label, incoming_val in (
                    ("session_id", "sessions", incoming_session),
                    ("project_id", "projects", incoming_project),
                    ("task_id", "tasks", incoming_task),
                    ("tool_name", "tool_name", incoming_tool),
                ):
                    existing_val = _normalize_optional_id(existing.get(field))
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

                existing_status = existing.get("status", "PENDING")
                is_curr_expired = existing_status == "EXPIRED" or (
                    existing_status == "PENDING" and self.is_expired(existing, now_dt)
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

                if "arguments" in approval:
                    existing_args_json = _canonical_arguments_json(existing.get("arguments"))
                    incoming_args_json = _canonical_arguments_json(approval.get("arguments"))
                    if existing_args_json != incoming_args_json:
                        raise ValueError(
                            f"Cannot modify arguments of existing PENDING approval {tool_call_id}"
                        )

                for mutable_field in ("reason", "risk_explanation", "prompt"):
                    if mutable_field in approval:
                        existing[mutable_field] = approval[mutable_field]
                return

            created_at = approval.get("created_at") or now_dt.isoformat()
            expires_at = approval.get("expires_at")
            if not expires_at:
                try:
                    c_dt = datetime.fromisoformat(str(created_at))
                    if c_dt.tzinfo is None:
                        c_dt = c_dt.replace(tzinfo=UTC)
                except (ValueError, TypeError):
                    c_dt = now_dt
                expires_at = (c_dt + timedelta(seconds=self._default_max_age_seconds)).isoformat()

            record = copy.deepcopy(approval)
            record["tool_call_id"] = tool_call_id
            record["task_id"] = incoming_task
            record["session_id"] = incoming_session
            record["project_id"] = incoming_project
            record["tool_name"] = incoming_tool or ""
            record["arguments"] = copy.deepcopy(approval.get("arguments") or {})
            record["status"] = approval.get("status", "PENDING")
            record["created_at"] = created_at
            record["expires_at"] = expires_at
            self._store[tool_call_id] = record

    async def get(self, tool_call_id: str) -> dict[str, Any] | None:
        async with self._lock:
            rec = self._store.get(tool_call_id)
            return copy.deepcopy(rec) if rec is not None else None

    async def list_by_task(self, task_id: str, *, active_only: bool = False) -> list[dict[str, Any]]:
        async with self._lock:
            now_dt = datetime.now(UTC)
            matches = [
                copy.deepcopy(app)
                for app in self._store.values()
                if isinstance(app.get("task_id"), str) and app.get("task_id") == task_id
            ]
            if active_only:
                matches = [
                    app for app in matches
                    if app.get("status", "PENDING") == "PENDING"
                    and not self.is_expired(app, now_dt)
                ]
            return matches

    async def list_all(self) -> list[dict[str, Any]]:
        async with self._lock:
            return [copy.deepcopy(app) for app in self._store.values()]

    async def delete(self, tool_call_id: str) -> dict[str, Any] | None:
        async with self._lock:
            return self._store.pop(tool_call_id, None)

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
        """Atomically validates scope/TTL/PENDING state and transitions approval status in place."""
        if status not in {"APPROVED", "REJECTED"}:
            raise ValueError(f"invalid resolution status: {status}")
        async with self._lock:
            rec = self._store.get(tool_call_id)
            if rec is None:
                raise KeyError(f"no pending approval for tool call: {tool_call_id}")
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

            now_dt = datetime.now(UTC)
            now_iso = now_dt.isoformat()
            curr_status = rec.get("status", "PENDING")
            # Terminal state check MUST run before TTL expiration so terminal records stay immutable.
            if curr_status in {"APPROVED", "REJECTED", "EXPIRED"} or curr_status != "PENDING":
                raise ValueError(
                    f"Approval for tool call {tool_call_id} is in non-pending state: {curr_status}"
                )
            if self.is_expired(rec, now_dt):
                rec["status"] = "EXPIRED"
                rec["resolved_at"] = now_iso
                rec["resolution_note"] = "Approval TTL expired prior to execution"
                raise PermissionError(
                    f"Approval for tool call {tool_call_id} has expired (TTL elapsed)"
                )

            rec["status"] = status
            rec["resolved_at"] = now_iso
            rec["resolution_note"] = note
            return copy.deepcopy(rec)


class MyAgentControlPlane:
    """Layer 2 Deterministic Control Plane & Facade for MyAgent.

    Owns internal agent topology, state mutations, policy enforcement, and lifecycle state.
    Provides a normalized, model-agnostic facade for the Front Agent.
    """

    def __init__(
        self,
        *,
        task_store: TaskStore,
        task_service: TaskService,
        plan_store: PlanStore,
        plan_service: PlanService,
        decision_service: DecisionService,
        agent_run_service: AgentRunService | None = None,
        agent_handoff_builder: AgentHandoffContextBuilder | None = None,
        planning_coordinator: PlanningCoordinator | None = None,
        execution_coordinator: PlanStepExecutionCoordinator | None = None,
        specialist_router: SpecialistRouter | None = None,
        approval_store: PendingApprovalStore | None = None,
        user_model_engine: UserModelEngine | None = None,
    ) -> None:
        self._task_store = task_store
        self._task_service = task_service
        self._plan_store = plan_store
        self._plan_service = plan_service
        self._decision_service = decision_service
        self._agent_run_service = agent_run_service
        self._agent_handoff_builder = agent_handoff_builder
        self._planning_coordinator = planning_coordinator
        self._execution_coordinator = execution_coordinator
        self._specialist_router = specialist_router or SpecialistRouter()
        # Durable approval store — defaults to in-memory for backwards compat.
        # Inject SqlitePendingApprovalStore in production for restart-survival.
        self._approval_store: PendingApprovalStore = approval_store or InMemoryPendingApprovalStore()
        self._user_model_engine = user_model_engine

    @property
    def user_model_engine(self) -> UserModelEngine | None:
        return self._user_model_engine

    async def _authorize_task_id(
        self,
        task_id: str | None,
        project_id: str,
    ) -> tuple[str | None, TaskRecord | None]:
        """Verifies caller-supplied task_id belongs to project_id without existence disclosure."""
        if task_id is None:
            return None, None
        trimmed = task_id.strip()
        if not trimmed:
            raise ValueError("task_id must not be blank.")
        task = await self._task_store.get(trimmed)
        if task is None or task.project_id != project_id:
            raise SecurityAuthorizationError(
                f"TASK_ACCESS_DENIED: Requested task is not accessible in authorized project '{project_id}'.",
                authorized_project_id=project_id,
                violation_type="UNAUTHORIZED_ACCESS",
            )
        return trimmed, task

    async def _authorize_decision_selection(
        self,
        selected_decision: dict[str, str],
        project_id: str,
        expected_task_id: str | None,
    ) -> tuple[str, str]:
        """Verifies decision ownership against project_id without existence disclosure."""
        raw_dec_id = selected_decision.get("decision_id")
        raw_opt_id = selected_decision.get("option_id")
        dec_id = raw_dec_id.strip() if isinstance(raw_dec_id, str) else ""
        opt_id = raw_opt_id.strip() if isinstance(raw_opt_id, str) else ""
        if not dec_id or not opt_id:
            raise ValueError("selected_decision must include non-empty decision_id and option_id.")

        decision = await self._decision_service.get_decision(dec_id)
        dec_task = await self._task_store.get(decision.task_id) if decision is not None else None
        if (
            decision is None
            or dec_task is None
            or dec_task.project_id != project_id
            or (expected_task_id is not None and decision.task_id != expected_task_id)
        ):
            raise SecurityAuthorizationError(
                f"DECISION_ACCESS_DENIED: Requested decision is not accessible in authorized project '{project_id}'.",
                authorized_project_id=project_id,
                violation_type="UNAUTHORIZED_ACCESS",
            )
        return dec_id, opt_id

    async def _authorize_approval_response(
        self,
        approval_response: dict[str, Any],
        project_id: str,
        expected_task_id: str | None,
    ) -> tuple[str, bool, str | None]:
        """Validates approval payload and ownership against project_id without existence disclosure."""
        call_id, approved_flag = validate_approval_response_payload(approval_response)

        approval = await self._approval_store.get(call_id)
        app_project_id = approval.get("project_id") if approval is not None else None
        app_task_id = approval.get("task_id") if approval is not None else None
        app_task = (
            await self._task_store.get(app_task_id)
            if isinstance(app_task_id, str) and app_task_id.strip()
            else None
        )
        has_anchor = bool(app_project_id) or bool(app_task_id)
        project_matches = not app_project_id or app_project_id == project_id
        task_matches = not app_task_id or (app_task is not None and app_task.project_id == project_id)
        expected_task_matches = expected_task_id is None or app_task_id == expected_task_id
        if approval is None or not (has_anchor and project_matches and task_matches and expected_task_matches):
            raise SecurityAuthorizationError(
                f"APPROVAL_ACCESS_DENIED: Requested approval is not accessible in authorized project '{project_id}'.",
                authorized_project_id=project_id,
                violation_type="UNAUTHORIZED_ACCESS",
            )
        scoped_task_id = app_task_id if isinstance(app_task_id, str) and app_task_id.strip() else None
        return call_id, approved_flag, scoped_task_id

    async def _list_active_approvals_for_task(self, task_id: str) -> list[dict[str, Any]]:
        """Returns only task-scoped, PENDING, non-expired approvals for presentation."""
        list_fn = self._approval_store.list_by_task
        supports_active_only = "active_only" in inspect.signature(list_fn).parameters
        records = (
            await list_fn(task_id, active_only=True)
            if supports_active_only
            else await list_fn(task_id)
        )
        store_is_expired = getattr(self._approval_store, "is_expired", None)
        now_dt = datetime.now(UTC)
        active: list[dict[str, Any]] = []
        for app in records:
            if not isinstance(app, Mapping):
                continue
            if app.get("task_id") != task_id:
                continue
            if app.get("status", "PENDING") != "PENDING":
                continue
            expired = (
                bool(store_is_expired(app, now_dt))
                if callable(store_is_expired)
                else _is_approval_expired(app, now=now_dt)
            )
            if not expired:
                active.append(dict(app))
        return active

    async def submit_user_request(
        self,
        request: FrontAgentRequest,
    ) -> tuple[ResponseKind, str, FrontAgentProgress | None, DecisionRecord | None, dict[str, Any] | None, FrontAgentResultSummary | None]:
        """Unified entry point for user requests from the Front Agent."""
        # 0. Enforce task ownership before any decision/approval mutation or lookup
        task_id, task = await self._authorize_task_id(request.task_id, request.project_id)

        # 1. Handle user decision resolution if present
        if request.selected_decision is not None:
            dec_id, opt_id = await self._authorize_decision_selection(
                request.selected_decision,
                request.project_id,
                task_id,
            )
            resolved_dec = await self.resolve_user_decision(
                decision_id=dec_id,
                option_id=opt_id,
                rationale=request.user_input,
            )
            progress = await self.get_progress(resolved_dec.task_id)
            msg = f"Đã ghi nhận lựa chọn '{opt_id}' cho quyết định '{dec_id}'. Tiếp tục tiến trình."
            return ResponseKind.PROGRESS, msg, progress, None, None, None

        # 2. Handle user approval resolution if present
        if request.approval_response is not None:
            call_id, approved, scoped_task_id = await self._authorize_approval_response(
                request.approval_response,
                request.project_id,
                task_id,
            )
            await self.resolve_user_approval(
                tool_call_id=call_id,
                approved=approved,
                rationale=request.user_input,
                project_id=request.project_id,
                task_id=task_id or scoped_task_id,
            )
            status_txt = "phê duyệt" if approved else "từ chối"
            msg = f"Đã {status_txt} thao tác '{call_id}'."
            progress = await self.get_progress(task_id) if task_id else None
            return ResponseKind.PROGRESS, msg, progress, None, None, None

        # 3. Create Task only when no task_id was provided
        if task is None:
            new_task_id = f"task-{uuid.uuid4().hex[:8]}"
            task = await self._task_service.create_task(
                project_id=request.project_id,
                task_id=new_task_id,
                objective=request.user_input,
            )
            task_id = task.task_id

        # 4. Check for any OPEN decisions on this task
        open_decisions = await self._decision_service.list_open_decisions(task_id)
        if open_decisions:
            open_dec = open_decisions[0]
            progress = await self.get_progress(task_id)
            msg = f"Tác vụ đang tạm dừng chờ bạn chọn phương án giải quyết cho: '{open_dec.prompt}'"
            return ResponseKind.DECISION_REQUIRED, msg, progress, open_dec, None, None

        # 4b. Check for any active PENDING non-expired approvals on this task
        task_approvals = await self._list_active_approvals_for_task(task_id)
        if task_approvals:
            app = task_approvals[0]
            progress = await self.get_progress(task_id)
            msg = f"Tác vụ đang tạm dừng chờ bạn phê duyệt cho thao tác: '{app.get('tool_name')}'"
            return ResponseKind.APPROVAL_REQUIRED, msg, progress, None, app, None

        # 5. Check if task is completed
        progress = await self.get_progress(task_id)
        if task.state == TaskState.COMPLETED:
            res_summary = await self.get_result(task_id)
            msg = f"Tác vụ '{task.objective}' đã hoàn tất."
            return ResponseKind.COMPLETED, msg, progress, None, None, res_summary

        if task.state == TaskState.FAILED:
            res_summary = await self.get_result(task_id)
            msg = f"Tác vụ '{task.objective}' gặp sự cố và đã dừng."
            return ResponseKind.FAILED, msg, progress, None, None, res_summary

        # 6. Default in-progress or newly accepted task
        msg = f"Đã tiếp nhận yêu cầu cho tác vụ '{task.objective}'."
        return ResponseKind.MESSAGE, msg, progress, None, None, None

    # Backward-compatible alias for existing tests
    async def process_user_intent(
        self,
        request: FrontAgentRequest,
    ) -> tuple[str, FrontAgentProgress | None, DecisionRecord | None, FrontAgentResultSummary | None]:
        kind, msg, prog, dec, _app, res = await self.submit_user_request(request)
        return msg, prog, dec, res

    async def get_current_task_state(self, task_id: str) -> dict[str, Any]:
        """Returns structured dictionary of task state."""
        task = await self._task_store.get(task_id)
        if task is None:
            raise KeyError(f"task not found: {task_id}")
        progress = await self.get_progress(task_id)
        return {
            "task_id": task.task_id,
            "project_id": task.project_id,
            "objective": task.objective,
            "state": task.state.value if hasattr(task.state, "value") else str(task.state),
            "active_plan_id": task.active_plan_id,
            "progress": progress.to_dict(),
        }

    async def get_progress(self, task_id: str) -> FrontAgentProgress:
        """Constructs detailed progress snapshot from durable Task/Plan/Step stores."""
        task = await self._task_store.get(task_id)
        if task is None:
            raise KeyError(f"task not found: {task_id}")

        plan: PlanRecord | None = None
        if task.active_plan_id:
            plan = await self._plan_store.get_plan(task.active_plan_id)

        steps: list[FrontAgentProgressStep] = []
        active_role: str | None = None
        current_phase = "lập kế hoạch" if not plan else "thực thi"
        total_steps = 0
        completed_steps = 0

        if plan:
            plan_steps = await self._plan_store.list_steps(plan.plan_id)
            total_steps = len(plan_steps)
            for s in plan_steps:
                state_str = s.state.value if hasattr(s.state, "value") else str(s.state)
                if s.state == PlanStepState.COMPLETED:
                    completed_steps += 1
                elif s.state == PlanStepState.RUNNING:
                    active_role = s.assigned_role.value if hasattr(s.assigned_role, "value") else str(s.assigned_role)
                    current_phase = f"bước '{s.title}' ({active_role})"

                steps.append(
                    FrontAgentProgressStep(
                        step_id=s.step_id,
                        title=s.title,
                        role=s.assigned_role.value if hasattr(s.assigned_role, "value") else str(s.assigned_role),
                        state=state_str,
                    )
                )

        return FrontAgentProgress(
            task_id=task.task_id,
            objective=task.objective,
            task_state=task.state.value if hasattr(task.state, "value") else str(task.state),
            plan_id=plan.plan_id if plan else None,
            steps=tuple(steps),
            active_role=active_role,
            current_phase=current_phase,
            total_steps=total_steps,
            completed_steps=completed_steps,
        )

    async def register_pending_approval(
        self,
        tool_call_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        reason: str = "",
        risk_explanation: str = "",
        prompt: str = "May MyAgent perform this sensitive action?",
        task_id: str | None = None,
    ) -> None:
        """Registers a pending tool approval requirement durably."""
        await self._approval_store.save({
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "arguments": arguments or {},
            "reason": reason,
            "risk_explanation": risk_explanation,
            "prompt": prompt,
            "task_id": task_id,
        })

    async def get_pending_interaction(self, task_id: str) -> dict[str, Any] | None:
        """Returns any pending Decision or Approval required from user."""
        open_decisions = await self._decision_service.list_open_decisions(task_id)
        if open_decisions:
            dec = open_decisions[0]
            return {
                "type": "decision",
                "decision": dec.to_dict(),
            }
        for app in await self._list_active_approvals_for_task(task_id):
            return {
                "type": "approval",
                "approval": app,
            }
        return None

    async def resolve_user_decision(
        self,
        decision_id: str,
        option_id: str,
        rationale: str = "",
    ) -> DecisionRecord:
        """Resolves an open Decision with explicit user selection."""
        return await self._decision_service.resolve_decision(
            decision_id,
            selected_option_id=option_id,
            rationale=rationale,
        )

    async def resolve_user_approval(
        self,
        tool_call_id: str,
        approved: bool,
        rationale: str = "",
        *,
        project_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically resolves a PENDING non-expired approval while preserving durable history."""
        if not isinstance(approved, bool):
            raise ValueError("approved must be an explicit boolean.")
        call_id = tool_call_id.strip() if isinstance(tool_call_id, str) else ""
        if not call_id:
            raise ValueError("tool_call_id must not be blank.")

        target_status = "APPROVED" if approved else "REJECTED"
        claim_fn = getattr(self._approval_store, "claim_and_resolve", None)
        if callable(claim_fn):
            claim_params = inspect.signature(claim_fn).parameters
            kwargs: dict[str, Any] = {
                "status": target_status,
                "project_id": project_id,
                "note": rationale,
            }
            if "task_id" in claim_params:
                kwargs["task_id"] = task_id
            elif task_id:
                existing = await self._approval_store.get(call_id)
                if existing is not None and existing.get("task_id") != task_id:
                    raise ValueError(f"Approval task mismatch: {existing.get('task_id')} != {task_id}")
            resolved = await claim_fn(call_id, **kwargs)
            if not isinstance(resolved, Mapping) or resolved.get("status") != target_status:
                raise ValueError(f"Approval {call_id} failed valid transition to {target_status}")
            return {
                "tool_call_id": call_id,
                "approved": approved,
                "rationale": rationale,
                "status": "resolved",
                "resolution_status": target_status,
                "approval": dict(resolved),
            }

        # Fallback for minimal custom PendingApprovalStore test doubles lacking claim_and_resolve.
        existing = await self._approval_store.get(call_id)
        if existing is None:
            raise KeyError(f"no pending approval for tool call: {call_id}")
        if project_id and existing.get("project_id") and existing.get("project_id") != project_id:
            raise ValueError(f"Approval project mismatch: {existing.get('project_id')} != {project_id}")
        if task_id and existing.get("task_id") != task_id:
            raise ValueError(f"Approval task mismatch: {existing.get('task_id')} != {task_id}")
        if existing.get("status", "PENDING") != "PENDING":
            raise ValueError(
                f"Approval for tool call {call_id} is in non-pending state: {existing.get('status')}"
            )
        if _is_approval_expired(existing):
            raise PermissionError(f"Approval for tool call {call_id} has expired (TTL elapsed)")
        updated = {
            **existing,
            "status": target_status,
            "resolved_at": datetime.now(UTC).isoformat(),
            "resolution_note": rationale,
        }
        await self._approval_store.save(updated)
        return {
            "tool_call_id": call_id,
            "approved": approved,
            "rationale": rationale,
            "status": "resolved",
            "resolution_status": target_status,
            "approval": updated,
        }

    async def get_result(self, task_id: str) -> FrontAgentResultSummary | None:
        """Summarizes completed work from durable agent runs and steps."""
        task = await self._task_store.get(task_id)
        if task is None:
            return None

        changed_files: set[str] = set()
        artifacts: list[str] = []
        summary = f"Kết quả cho tác vụ {task.objective}"

        if self._agent_run_service is not None:
            runs = await self._agent_run_service.list_runs_for_task(task_id)
            for r in runs:
                if r.result:
                    if r.result.summary:
                        summary = r.result.summary
                    for f in r.result.changed_files:
                        changed_files.add(f.path)
                    for a in r.result.artifacts:
                        artifacts.append(a)

        return FrontAgentResultSummary(
            task_id=task_id,
            status=task.state.value if hasattr(task.state, "value") else str(task.state),
            summary=summary,
            modified_files=tuple(sorted(changed_files)),
            artifacts=tuple(artifacts),
            tests_passed=True if task.state == TaskState.COMPLETED else None,
            security_passed=True if task.state == TaskState.COMPLETED else None,
        )

    async def reconstruct_work_context(self, task_id: str) -> dict[str, Any]:
        """Reconstructs full durable context after restart or model switch."""
        task = await self._task_store.get(task_id)
        if task is None:
            raise KeyError(f"task not found: {task_id}")

        progress = await self.get_progress(task_id)
        pending = await self.get_pending_interaction(task_id)
        result = await self.get_result(task_id)

        return {
            "task": task.to_dict(),
            "progress": progress.to_dict(),
            "pending_interaction": pending,
            "result_summary": result.to_dict() if result else None,
        }

    async def handle_specialist_result(
        self,
        task_id: str,
        step_id: str,
        result: SpecialistExecutionResult,
    ) -> DecisionRecord | None:
        """Processes typed output from a specialist agent, transitioning lifecycle deterministically."""
        if result.is_decision_required and result.decision:
            sec_req = result.decision
            sev = DecisionSeverity.MEDIUM
            try:
                sev = DecisionSeverity(sec_req.severity.lower())
            except Exception:
                sev = DecisionSeverity.MEDIUM

            converted_opts = [
                DecisionOption(
                    option_id=opt.option_id,
                    title=opt.title,
                    description=opt.description,
                    trade_offs=opt.trade_offs,
                    impact=opt.impact,
                    recommended=opt.recommended,
                )
                for opt in sec_req.options
            ]

            decision = await self._decision_service.create_decision(
                task_id=task_id,
                step_id=step_id,
                prompt=sec_req.prompt,
                severity=sev,
                options=converted_opts,
            )
            return decision

        if result.is_success:
            await self._plan_service.complete_step(step_id)
        else:
            await self._plan_service.fail_step(step_id)

        return None
