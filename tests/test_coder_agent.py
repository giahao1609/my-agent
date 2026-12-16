from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence

import pytest

from agents.coder_agent import CoderAgent
from core.context import ExecutionContext
from core.events import AgentEvent, EventType
from core.orchestrator import Orchestrator
from core.status import CapabilityStatus
from core.tool_executor import ToolExecutor
from core.tool_policy import ToolPolicy
from core.tool_registry import ToolRegistry
from core.tools import ToolDefinition


class FakeRuntime:
    def __init__(self) -> None:
        self.submitted: list[tuple[str, str, Mapping[str, object]]] = []

    async def start(self, context: ExecutionContext) -> str:
        return "session-1"

    async def resume(self, session_id: str, context: ExecutionContext) -> None:
        return None

    async def send(
        self,
        session_id: str,
        message: str,
        context: ExecutionContext,
    ) -> None:
        return None

    async def cancel(self, session_id: str) -> None:
        return None

    async def set_execution_target(
        self,
        session_id: str,
        *,
        runtime_id: str | None,
        model_id: str | None,
        history: tuple[Mapping[str, object], ...] | None = None,
    ) -> None:
        return None


    async def submit_tool_result(
        self,
        session_id: str,
        tool_call_id: str,
        result: Mapping[str, object],
        context: ExecutionContext,
    ) -> None:
        self.submitted.append((session_id, tool_call_id, result))

    async def capabilities(self) -> Sequence[CapabilityStatus]:
        return ()

    async def _events(self, session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-1",
                "name": "read_value",
                "arguments": {"value": 42},
            },
        )
        yield AgentEvent(
            type=EventType.STOP,
            session_id=session_id,
            payload={"reason": "complete"},
        )

    def stream_events(self, session_id: str) -> AsyncIterator[AgentEvent]:
        return self._events(session_id)


class FakeMemory:
    async def recall(
        self,
        context: ExecutionContext,
        query: str,
        *,
        limit: int = 10,
    ) -> Sequence[Mapping[str, object]]:
        return ()

    async def capture(
        self,
        context: ExecutionContext,
        records: Sequence[Mapping[str, object]],
    ) -> None:
        return None

    async def capabilities(self) -> Sequence[CapabilityStatus]:
        return ()


class FakeKnowledge:
    async def search(
        self,
        context: ExecutionContext,
        query: str,
        *,
        limit: int = 10,
    ) -> Sequence[Mapping[str, object]]:
        return ()

    async def get_node(
        self,
        context: ExecutionContext,
        node_id: str,
    ) -> Mapping[str, object] | None:
        return None

    async def capabilities(self) -> Sequence[CapabilityStatus]:
        return ()


@pytest.mark.asyncio
async def test_coder_agent_executes_tool_and_submits_result():
    async def read_value(
        context: ExecutionContext,
        arguments: Mapping[str, object],
    ) -> Mapping[str, object]:
        return {"status": "ok", "value": arguments["value"]}

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="read_value",
            description="Read a test value.",
            input_schema={"type": "object"},
            handler=read_value,
        )
    )

    runtime = FakeRuntime()
    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(registry, ToolPolicy()),
    )
    agent = CoderAgent(orchestrator)

    context = ExecutionContext(
        workspace_id="workspace-1",
        user_id="user-1",
        agent_id="coder",
    )

    events = [
        event
        async for event in agent.run(
            "inspect the value",
            context,
        )
    ]

    assert [event.type for event in events] == [
        EventType.TOOL_USE,
        EventType.TOOL_RESULT,
        EventType.STOP,
    ]
    assert runtime.submitted == [
        (
            "session-1",
            "call-1",
            {"status": "ok", "value": 42},
        )
    ]


@pytest.mark.asyncio
async def test_coder_agent_emits_tool_confirm_for_approval_required():
    async def destructive_action(
        context: ExecutionContext,
        arguments: Mapping[str, object],
    ) -> Mapping[str, object]:
        return {"status": "ok"}

    from core.tools import ToolPermission

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="delete_value",
            description="Delete a test value.",
            input_schema={"type": "object"},
            handler=destructive_action,
            permissions=frozenset({ToolPermission.DESTRUCTIVE}),
        )
    )

    runtime = FakeRuntime()

    async def events(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-1",
                "name": "delete_value",
                "arguments": {},
            },
        )
        yield AgentEvent(
            type=EventType.STOP,
            session_id=session_id,
            payload={"reason": "complete"},
        )

    runtime._events = events

    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(registry, ToolPolicy()),
    )
    agent = CoderAgent(orchestrator)

    events_seen = [
        event
        async for event in agent.run(
            "delete the value",
            ExecutionContext(
                workspace_id="workspace-1",
                user_id="user-1",
                agent_id="coder",
            ),
        )
    ]

    assert [event.type for event in events_seen] == [
        EventType.TOOL_USE,
        EventType.TOOL_CONFIRM,
        EventType.STOP,
    ]
    assert runtime.submitted == []


@pytest.mark.asyncio
async def test_coder_agent_submits_tool_errors_without_crashing():
    async def failing_tool(
        context: ExecutionContext,
        arguments: Mapping[str, object],
    ) -> Mapping[str, object]:
        raise RuntimeError("boom")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="failing_tool",
            description="Fail for testing.",
            input_schema={"type": "object"},
            handler=failing_tool,
        )
    )

    runtime = FakeRuntime()

    async def events(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-1",
                "name": "failing_tool",
                "arguments": {},
            },
        )
        yield AgentEvent(
            type=EventType.STOP,
            session_id=session_id,
            payload={"reason": "complete"},
        )

    runtime._events = events

    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(registry, ToolPolicy()),
    )
    agent = CoderAgent(orchestrator)

    events_seen = [
        event
        async for event in agent.run(
            "run the failing tool",
            ExecutionContext(
                workspace_id="workspace-1",
                user_id="user-1",
                agent_id="coder",
            ),
        )
    ]

    assert [event.type for event in events_seen] == [
        EventType.TOOL_USE,
        EventType.TOOL_RESULT,
        EventType.STOP,
    ]
    assert runtime.submitted[0][2] == {
        "status": "error",
        "error_type": "RuntimeError",
        "message": "boom",
    }


@pytest.mark.asyncio
async def test_coder_agent_runs_existing_session_without_starting_new_one():
    class ExistingSessionRuntime(FakeRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resumed: list[str] = []

        async def start(self, context: ExecutionContext) -> str:
            raise AssertionError("run_session must not start a new session")

        async def resume(
            self,
            session_id: str,
            context: ExecutionContext,
        ) -> None:
            self.resumed.append(session_id)

    runtime = ExistingSessionRuntime()
    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(ToolRegistry(), ToolPolicy()),
    )
    agent = CoderAgent(orchestrator)

    events = [
        event
        async for event in agent.run_session(
            "session-existing",
            "continue working",
            ExecutionContext(
                workspace_id="workspace-1",
                user_id="user-1",
                agent_id="coder",
            ),
        )
    ]

    assert [event.type for event in events] == [
        EventType.TOOL_USE,
        EventType.TOOL_RESULT,
        EventType.STOP,
    ]
    assert runtime.resumed == ["session-existing"]


@pytest.mark.asyncio
async def test_coder_agent_submits_tool_result_after_approval():
    from core.tools import ToolPermission

    calls: list[Mapping[str, object]] = []

    async def destructive_action(
        context: ExecutionContext,
        arguments: Mapping[str, object],
    ) -> Mapping[str, object]:
        calls.append(dict(arguments))
        return {"status": "ok", "deleted": True}

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="delete_value",
            description="Delete a test value.",
            input_schema={"type": "object"},
            handler=destructive_action,
            permissions=frozenset({ToolPermission.DESTRUCTIVE}),
        )
    )

    runtime = FakeRuntime()

    async def events(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-approval",
                "name": "delete_value",
                "arguments": {"value": 42},
            },
        )
        yield AgentEvent(
            type=EventType.STOP,
            session_id=session_id,
            payload={"reason": "complete"},
        )

    runtime._events = events

    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(registry, ToolPolicy()),
    )
    agent = CoderAgent(orchestrator)

    events_seen = [
        event
        async for event in agent.run(
            "delete the value",
            ExecutionContext(
                workspace_id="workspace-1",
                user_id="user-1",
                agent_id="coder",
            ),
        )
    ]

    assert [event.type for event in events_seen] == [
        EventType.TOOL_USE,
        EventType.TOOL_CONFIRM,
        EventType.STOP,
    ]
    assert calls == []
    assert runtime.submitted == []

    result_event = await agent.resolve_tool_approval(
        "session-1",
        "call-approval",
        approved=True,
    )

    assert result_event.type is EventType.TOOL_RESULT
    assert result_event.payload["result"] == {
        "status": "ok",
        "deleted": True,
    }
    assert calls == [{"value": 42}]
    assert runtime.submitted == [
        (
            "session-1",
            "call-approval",
            {"status": "ok", "deleted": True},
        )
    ]


@pytest.mark.asyncio
async def test_coder_agent_submits_rejected_result_after_approval_denied():
    from core.tools import ToolPermission

    calls: list[Mapping[str, object]] = []

    async def destructive_action(
        context: ExecutionContext,
        arguments: Mapping[str, object],
    ) -> Mapping[str, object]:
        calls.append(dict(arguments))
        return {"status": "ok"}

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="delete_value",
            description="Delete a test value.",
            input_schema={"type": "object"},
            handler=destructive_action,
            permissions=frozenset({ToolPermission.DESTRUCTIVE}),
        )
    )

    runtime = FakeRuntime()

    async def events(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-rejected",
                "name": "delete_value",
                "arguments": {"value": 42},
            },
        )
        yield AgentEvent(
            type=EventType.STOP,
            session_id=session_id,
            payload={"reason": "complete"},
        )

    runtime._events = events

    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(registry, ToolPolicy()),
    )
    agent = CoderAgent(orchestrator)

    events_seen = [
        event
        async for event in agent.run(
            "delete the value",
            ExecutionContext(
                workspace_id="workspace-1",
                user_id="user-1",
                agent_id="coder",
            ),
        )
    ]

    assert [event.type for event in events_seen] == [
        EventType.TOOL_USE,
        EventType.TOOL_CONFIRM,
        EventType.STOP,
    ]
    assert runtime.submitted == []
    assert calls == []

    result_event = await agent.resolve_tool_approval(
        "session-1",
        "call-rejected",
        approved=False,
    )

    assert result_event.type is EventType.TOOL_RESULT
    assert result_event.payload["result"] == {
        "status": "rejected",
        "tool": "delete_value",
    }
    assert calls == []
    assert runtime.submitted == [
        (
            "session-1",
            "call-rejected",
            {
                "status": "rejected",
                "tool": "delete_value",
            },
        )
    ]


@pytest.mark.asyncio
async def test_finding_b_duplicate_tool_call_id_preserves_original_cache_and_execution(tmp_path):
    """Finding B: Duplicate in-session tool_call_id with changed args cannot overwrite _pending_approvals before store check."""
    from core.tools import ToolPermission
    from persistence.sqlite_pending_approval_store import SqlitePendingApprovalStore

    for use_store in (True, False):
        calls: list[Mapping[str, object]] = []

        async def destructive_action(
            context: ExecutionContext,
            arguments: Mapping[str, object],
        ) -> Mapping[str, object]:
            calls.append(dict(arguments))
            return {"status": "ok", "executed": dict(arguments)}

        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="delete_value",
                description="Delete a test value.",
                input_schema={"type": "object"},
                handler=destructive_action,
                permissions=frozenset({ToolPermission.DESTRUCTIVE}),
            )
        )

        class _ProjectAwareRuntime(FakeRuntime):
            async def send(
                self,
                session_id: str,
                message: str,
                context: ExecutionContext,
                *,
                retrieval_context: Mapping[str, object] | None = None,
            ) -> None:
                await super().send(session_id, message, context)

        runtime = _ProjectAwareRuntime()

        async def events(session_id: str) -> AsyncIterator[AgentEvent]:
            yield AgentEvent(
                type=EventType.TOOL_USE,
                session_id=session_id,
                payload={
                    "tool_call_id": "call-dup-payload",
                    "name": "delete_value",
                    "arguments": {"value": 42},
                },
            )
            yield AgentEvent(
                type=EventType.TOOL_USE,
                session_id=session_id,
                payload={
                    "tool_call_id": "call-dup-payload",
                    "name": "delete_value",
                    "arguments": {"value": 999},
                },
            )

        runtime._events = events

        approval_store = None
        if use_store:
            approval_store = SqlitePendingApprovalStore(tmp_path / "finding_b.db")
            await approval_store.initialize()

        orchestrator = Orchestrator(
            runtime=runtime,
            memory=FakeMemory(),
            knowledge=FakeKnowledge(),
            tools=ToolExecutor(registry, ToolPolicy()),
        )
        agent = CoderAgent(orchestrator, approval_store=approval_store)

        ctx = ExecutionContext(
            workspace_id="workspace-1",
            user_id="user-1",
            agent_id="coder",
            project_id="proj-1",
            task_id="task-1",
        )
        seen_types: list[EventType] = []
        with pytest.raises(ValueError):
            async for event in agent.run("delete the value", ctx):
                seen_types.append(event.type)

        assert EventType.TOOL_CONFIRM in seen_types
        # Original cached pending operation must remain intact despite the rejected duplicate event
        cached = agent._pending_approvals.get(("session-1", "call-dup-payload"))
        assert cached is not None
        assert cached[0] == "delete_value"
        assert cached[1] == {"value": 42}

        # Resolving executes strictly original arguments (42), never substituted ones (999)
        res_ev = await agent.resolve_tool_approval("session-1", "call-dup-payload", approved=True)
        assert res_ev.type is EventType.TOOL_RESULT
        assert calls == [{"value": 42}]

        # Restart/resume path also holds only original operation (42) when unresolved,
        # and legitimate identical duplicate events remain allowed
        if approval_store is not None:
            stored = await approval_store.get("call-dup-payload")
            assert stored is not None
            assert stored["status"] == "APPROVED"
            assert stored["arguments"] == {"value": 42}

            # Verify restart/resume before approval executes original arguments after duplicate rejection
            db_resume = tmp_path / "finding_b_resume.db"
            resume_store = SqlitePendingApprovalStore(db_resume)
            await resume_store.initialize()
            resume_calls: list[Mapping[str, object]] = []

            async def resume_action(
                context: ExecutionContext,
                arguments: Mapping[str, object],
            ) -> Mapping[str, object]:
                resume_calls.append(dict(arguments))
                return {"status": "ok", "executed": dict(arguments)}

            resume_reg = ToolRegistry()
            resume_reg.register(
                ToolDefinition(
                    name="delete_value",
                    description="Delete a test value.",
                    input_schema={"type": "object"},
                    handler=resume_action,
                    permissions=frozenset({ToolPermission.DESTRUCTIVE}),
                )
            )
            resume_rt = _ProjectAwareRuntime()

            async def resume_events(session_id: str) -> AsyncIterator[AgentEvent]:
                yield AgentEvent(
                    type=EventType.TOOL_USE,
                    session_id=session_id,
                    payload={"tool_call_id": "call-res-1", "name": "delete_value", "arguments": {"value": 7}},
                )
                yield AgentEvent(
                    type=EventType.TOOL_USE,
                    session_id=session_id,
                    payload={"tool_call_id": "call-res-1", "name": "delete_value", "arguments": {"value": 7}},
                )
                yield AgentEvent(
                    type=EventType.TOOL_USE,
                    session_id=session_id,
                    payload={"tool_call_id": "call-res-1", "name": "delete_value", "arguments": {"value": 666}},
                )

            resume_rt._events = resume_events
            resume_orch = Orchestrator(
                runtime=resume_rt,
                memory=FakeMemory(),
                knowledge=FakeKnowledge(),
                tools=ToolExecutor(resume_reg, ToolPolicy()),
            )
            agent1 = CoderAgent(resume_orch, approval_store=resume_store)
            with pytest.raises(ValueError):
                async for _ in agent1.run("resume check", ctx):
                    pass

            agent2 = CoderAgent(resume_orch, approval_store=resume_store)
            restored = agent2.restore_pending_approvals("session-1", (), ctx)
            assert restored == ("call-res-1",)
            await agent2.resolve_tool_approval("session-1", "call-res-1", approved=True)
            assert resume_calls == [{"value": 7}]


@pytest.mark.asyncio
async def test_execution_gate_rejects_redacted_collision_and_preserves_pending_on_mismatch(tmp_path):
    """Execution boundary: redacted equality must not authorize different raw secrets, and failed binding must not commit APPROVED."""
    from core.tools import ToolPermission
    from persistence.sqlite_pending_approval_store import SqlitePendingApprovalStore

    executed: list[Mapping[str, object]] = []

    async def secret_tool(
        context: ExecutionContext,
        arguments: Mapping[str, object],
    ) -> Mapping[str, object]:
        executed.append(dict(arguments))
        return {"status": "ok"}

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="deploy_secret",
            description="Deploy using secret",
            input_schema={"type": "object"},
            handler=secret_tool,
            permissions=frozenset({ToolPermission.DESTRUCTIVE}),
        )
    )

    class _ProjectAwareRuntime(FakeRuntime):
        async def send(
            self,
            session_id: str,
            message: str,
            context: ExecutionContext,
            *,
            retrieval_context: Mapping[str, object] | None = None,
        ) -> None:
            await super().send(session_id, message, context)

    runtime = _ProjectAwareRuntime()

    async def events(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-exec-secret",
                "name": "deploy_secret",
                "arguments": {"api_key": "sk-alpha111111111111111111111"},
            },
        )
        yield AgentEvent(
            type=EventType.STOP,
            session_id=session_id,
            payload={"reason": "done"},
        )

    runtime._events = events
    store = SqlitePendingApprovalStore(tmp_path / "exec_gate.db")
    await store.initialize()
    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(registry, ToolPolicy()),
    )
    agent = CoderAgent(orchestrator, approval_store=store)
    ctx = ExecutionContext(
        workspace_id="workspace-1",
        user_id="user-1",
        agent_id="coder",
        project_id="proj-1",
        task_id="task-1",
    )
    async for _ in agent.run("deploy secret", ctx):
        pass

    # 1. Even if cache were corrupted to another secret masking identically, resolve_tool_approval must fail closed AND keep durable status PENDING
    agent._pending_approvals[("session-1", "call-exec-secret")] = (
        "deploy_secret",
        {"api_key": "sk-beta2222222222222222222222"},
        agent._pending_approvals[("session-1", "call-exec-secret")][2],
    )
    with pytest.raises(ValueError, match="mismatch|digest|arguments"):
        await agent.resolve_tool_approval("session-1", "call-exec-secret", approved=True)

    assert executed == []
    durable_after_f1 = await store.get("call-exec-secret")
    assert durable_after_f1 is not None and durable_after_f1["status"] == "PENDING"

    # Restoring original valid secret-bearing entry (matching digest) STILL executes legitimately!
    agent._pending_approvals[("session-1", "call-exec-secret")] = (
        "deploy_secret",
        {"api_key": "sk-alpha111111111111111111111"},
        agent._pending_approvals[("session-1", "call-exec-secret")][2],
    )
    ok_ev = await agent.resolve_tool_approval("session-1", "call-exec-secret", approved=True)
    assert ok_ev.type is EventType.TOOL_RESULT
    assert executed == [{"api_key": "sk-alpha111111111111111111111"}]
    durable_ok = await store.get("call-exec-secret")
    assert durable_ok is not None and durable_ok["status"] == "APPROVED"
    executed.clear()

    # 2. Failed non-secret payload binding mismatch must fail BEFORE claim_and_resolve() commits APPROVED
    await store.save({
        "tool_call_id": "call-exec-plain",
        "session_id": "session-1",
        "task_id": "task-1",
        "project_id": "proj-1",
        "tool_name": "deploy_secret",
        "arguments": {"env": "staging"},
        "status": "PENDING",
    })
    agent._pending_approvals[("session-1", "call-exec-plain")] = (
        "deploy_secret",
        {"env": "production"},
        ctx,
    )
    with pytest.raises(ValueError, match="mismatch"):
        await agent.resolve_tool_approval("session-1", "call-exec-plain", approved=True)

    assert executed == []
    durable_after_f2 = await store.get("call-exec-plain")
    assert durable_after_f2 is not None and durable_after_f2["status"] == "PENDING"


@pytest.mark.asyncio
async def test_pr25_secret_bearing_provenance_nested_mutation_and_resume_fail_closed(tmp_path):
    """Verify full provenance of secret/non-secret payloads, nested mutation defense, and fail-closed resume when raw secrets are missing."""
    import json
    from dataclasses import replace

    from core.session import SessionRecord, SessionState
    from core.tools import ToolPermission
    from persistence.sqlite_coder_session_store import SQLiteCoderSessionStore
    from persistence.sqlite_pending_approval_store import SqlitePendingApprovalStore

    db_path = tmp_path / "secret_provenance.db"
    store = SqlitePendingApprovalStore(db_path)
    sessions = SQLiteCoderSessionStore(db_path)
    await store.initialize()
    await sessions.initialize()

    executed_calls: list[tuple[str, dict]] = []

    async def protected_tool(
        context: ExecutionContext,
        arguments: Mapping[str, object],
    ) -> Mapping[str, object]:
        executed_calls.append(("protected_op", dict(arguments)))
        return {"status": "ok"}

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="protected_op",
            description="Protected operation",
            input_schema={"type": "object"},
            handler=protected_tool,
            permissions=frozenset({ToolPermission.DESTRUCTIVE}),
        )
    )

    class _ProjectAwareRuntime(FakeRuntime):
        async def send(
            self,
            session_id: str,
            message: str,
            context: ExecutionContext,
            *,
            retrieval_context: Mapping[str, object] | None = None,
        ) -> None:
            await super().send(session_id, message, context)

    runtime = _ProjectAwareRuntime()
    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(registry, ToolPolicy()),
        session_store=sessions,
    )
    ctx = ExecutionContext(
        workspace_id="workspace-1",
        user_id="user-1",
        agent_id="coder",
        project_id="proj-1",
        task_id="task-1",
    )

    # 1. Secret-bearing payload provenance: nested dict external mutation cannot alter bound operation
    nested_input = {"env": "staging", "auth": {"token": "sk-alpha111111111111111111111"}}
    await sessions.save(
        SessionRecord(
            session_id="session-1",
            context=ExecutionContext(
                workspace_id="workspace-1",
                user_id="user-1",
                agent_id="coder",
                session_id="session-1",
                project_id="proj-1",
                task_id="task-1",
            ),
            state=SessionState.RUNNING,
        )
    )

    async def events_live(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-live-secret",
                "name": "protected_op",
                "arguments": nested_input,
            },
        )
        yield AgentEvent(type=EventType.STOP, session_id=session_id, payload={"reason": "paused"})

    runtime._events = events_live
    agent_live = CoderAgent(orchestrator, approval_store=store)
    async for _ in agent_live.run_session("session-1", "run secret op", ctx):
        pass

    # Mutating caller's nested dict after registration must NOT alter cached payload
    nested_input["auth"]["token"] = "sk-evil9999999999999999999999"
    nested_input["env"] = "production"

    # Mutating cached nested dict directly in memory must fail closed (zero execution, durable stays PENDING)
    cached_entry = agent_live._pending_approvals[("session-1", "call-live-secret")]
    cached_entry[1]["auth"]["token"] = "sk-beta2222222222222222222222"
    with pytest.raises(ValueError):
        await agent_live.resolve_tool_approval("session-1", "call-live-secret", approved=True)
    assert executed_calls == []
    row_after_nested_attack = await store.get("call-live-secret")
    assert row_after_nested_attack is not None and row_after_nested_attack["status"] == "PENDING"

    # Restore valid nested payload -> executes original raw values cleanly
    cached_entry[1]["auth"]["token"] = "sk-alpha111111111111111111111"
    await agent_live.resolve_tool_approval("session-1", "call-live-secret", approved=True)
    assert executed_calls == [
        ("protected_op", {"env": "staging", "auth": {"token": "sk-alpha111111111111111111111"}})
    ]
    executed_calls.clear()

    # 2. Restart/resume of an UNRESOLVED secret-bearing approval: raw secret was redacted in DB.
    #    Neither redacted placeholder nor poisoned session history secret may execute!
    async def events_restart_secret(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-restart-secret",
                "name": "protected_op",
                "arguments": {"api_key": "sk-gamma333333333333333333333", "mode": "safe"},
            },
        )

    await sessions.save(
        SessionRecord(
            session_id="session-restart-secret",
            context=replace(ctx, session_id="session-restart-secret"),
            state=SessionState.RUNNING,
        )
    )
    runtime._events = events_restart_secret
    agent_pre_crash = CoderAgent(orchestrator, approval_store=store)
    async for _ in agent_pre_crash.run_session("session-restart-secret", "run pre-crash secret", ctx):
        pass

    # Verify DB stores redacted placeholder, never raw secret
    pre_crash_row = await store.get("call-restart-secret")
    assert pre_crash_row is not None
    assert pre_crash_row["arguments"] == {"api_key": "[REDACTED_OPENAI_KEY]", "mode": "safe"}
    assert "sk-gamma" not in str(pre_crash_row)

    # Restart with new CoderAgent & poisoned history containing substituted secret sk-evil...
    agent_post_crash = CoderAgent(orchestrator, approval_store=store)
    poisoned_history = (
        {
            "metadata": {
                "event_type": EventType.TOOL_USE.value,
                "tool_call_id": "call-restart-secret",
                "name": "protected_op",
                "role": "assistant",
                "session_id": "session-restart-secret",
                "project_id": "proj-1",
            },
            "content": json.dumps(
                {"name": "protected_op", "arguments": {"api_key": "sk-evil4444444444444444444444", "mode": "safe"}}
            ),
        },
    )
    agent_post_crash.restore_pending_approvals("session-restart-secret", poisoned_history, ctx)
    # History secret must NOT overwrite authoritative store entry
    cached_post = agent_post_crash._pending_approvals.get(("session-restart-secret", "call-restart-secret"))
    assert cached_post is None or "sk-evil" not in str(cached_post[1])

    # Because trustworthy original raw secret is missing post-restart, execution MUST fail closed (no placeholder/evil exec!)
    with pytest.raises(ValueError, match="missing|unverifiable|redacted"):
        await agent_post_crash.resolve_tool_approval("session-restart-secret", "call-restart-secret", approved=True)
    assert executed_calls == []
    post_crash_row = await store.get("call-restart-secret")
    assert post_crash_row is not None and post_crash_row["status"] == "PENDING"

    # Rejecting (approved=False) an unrecoverable secret-bearing approval safely unblocks the session
    # and allows a subsequent fresh invocation without executing the redacted operation!
    rej_ev = await agent_post_crash.resolve_tool_approval(
        "session-restart-secret",
        "call-restart-secret",
        approved=False,
    )
    assert rej_ev.type is EventType.TOOL_RESULT
    assert rej_ev.payload["result"] == {"status": "rejected", "tool": "protected_op"}
    assert executed_calls == []
    rej_row = await store.get("call-restart-secret")
    assert rej_row is not None and rej_row["status"] == "REJECTED"
    resumed_session = await sessions.get("session-restart-secret")
    assert resumed_session is not None and resumed_session.state is SessionState.RUNNING

    async def events_fresh_after_reject(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-fresh-after-reject",
                "name": "protected_op",
                "arguments": {"api_key": "sk-fresh5555555555555555555555", "mode": "safe"},
            },
        )
        yield AgentEvent(type=EventType.STOP, session_id=session_id, payload={"reason": "paused"})

    runtime._events = events_fresh_after_reject
    async for _ in agent_post_crash.run_session("session-restart-secret", "retry fresh secret", ctx):
        pass
    await agent_post_crash.resolve_tool_approval("session-restart-secret", "call-fresh-after-reject", approved=True)
    assert executed_calls == [
        ("protected_op", {"api_key": "sk-fresh5555555555555555555555", "mode": "safe"})
    ]
    executed_calls.clear()

    # 3. Legitimate non-secret nested approval & restart/resume remains fully functional
    await sessions.save(
        SessionRecord(
            session_id="session-nonsecret-ok",
            context=replace(ctx, session_id="session-nonsecret-ok"),
            state=SessionState.RUNNING,
        )
    )

    async def events_nonsecret(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={
                "tool_call_id": "call-restart-plain",
                "name": "protected_op",
                "arguments": {"action": "cleanup", "nested": {"target": "cache/"}},
            },
        )
        yield AgentEvent(type=EventType.STOP, session_id=session_id, payload={"reason": "paused"})

    runtime._events = events_nonsecret
    agent_plain_1 = CoderAgent(orchestrator, approval_store=store)
    async for _ in agent_plain_1.run_session("session-nonsecret-ok", "run plain op", ctx):
        pass

    agent_plain_2 = CoderAgent(orchestrator, approval_store=store)
    restored_ids = agent_plain_2.restore_pending_approvals("session-nonsecret-ok", (), ctx)
    assert restored_ids == ("call-restart-plain",)
    await agent_plain_2.resolve_tool_approval("session-nonsecret-ok", "call-restart-plain", approved=True)
    assert executed_calls == [("protected_op", {"action": "cleanup", "nested": {"target": "cache/"}})]
    done_plain = await store.get("call-restart-plain")
    assert done_plain is not None and done_plain["status"] == "APPROVED"


async def _build_approval_agent(tmp_path, *, arguments, store_cls=None, tool_name="deploy_plain"):
    from core.tools import ToolPermission
    from persistence.sqlite_pending_approval_store import SqlitePendingApprovalStore

    executed: list[Mapping[str, object]] = []

    async def handler(
        context: ExecutionContext,
        args: Mapping[str, object],
    ) -> Mapping[str, object]:
        executed.append(dict(args))
        return {"status": "ok"}

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name=tool_name,
            description="Destructive deploy",
            input_schema={"type": "object"},
            handler=handler,
            permissions=frozenset({ToolPermission.DESTRUCTIVE}),
        )
    )
    class _ProjectAwareRuntime(FakeRuntime):
        async def send(
            self,
            session_id: str,
            message: str,
            context: ExecutionContext,
            *,
            retrieval_context: Mapping[str, object] | None = None,
        ) -> None:
            await super().send(session_id, message, context)

    runtime = _ProjectAwareRuntime()

    async def events(session_id: str) -> AsyncIterator[AgentEvent]:
        yield AgentEvent(
            type=EventType.TOOL_USE,
            session_id=session_id,
            payload={"tool_call_id": "call-x", "name": tool_name, "arguments": arguments},
        )
        yield AgentEvent(type=EventType.STOP, session_id=session_id, payload={"reason": "done"})

    runtime._events = events
    store = (store_cls or SqlitePendingApprovalStore)(tmp_path / "approvals.db")
    await store.initialize()
    orchestrator = Orchestrator(
        runtime=runtime,
        memory=FakeMemory(),
        knowledge=FakeKnowledge(),
        tools=ToolExecutor(registry, ToolPolicy()),
    )
    agent = CoderAgent(orchestrator, approval_store=store)
    ctx = ExecutionContext(
        workspace_id="workspace-1",
        user_id="user-1",
        agent_id="coder",
        project_id="proj-1",
        task_id="task-1",
    )
    return agent, store, runtime, executed, ctx


@pytest.mark.asyncio
async def test_failed_claim_keeps_approval_retryable(tmp_path):
    from persistence.sqlite_pending_approval_store import SqlitePendingApprovalStore

    class _FlakyStore(SqlitePendingApprovalStore):
        fail_next = True

        async def claim_and_resolve(self, *args, **kwargs):
            if type(self).fail_next:
                type(self).fail_next = False
                raise RuntimeError("transient store failure")
            return await super().claim_and_resolve(*args, **kwargs)

    agent, store, _, executed, ctx = await _build_approval_agent(
        tmp_path, arguments={"env": "staging"}, store_cls=_FlakyStore
    )
    async for _ in agent.run("deploy", ctx):
        pass

    with pytest.raises(RuntimeError, match="transient"):
        await agent.resolve_tool_approval("session-1", "call-x", approved=True)

    assert ("session-1", "call-x") in agent._pending_approvals
    assert executed == []
    row = await store.get("call-x")
    assert row is not None and row["status"] == "PENDING"

    event = await agent.resolve_tool_approval("session-1", "call-x", approved=True)
    assert event.type is EventType.TOOL_RESULT
    assert executed == [{"env": "staging"}]
    row = await store.get("call-x")
    assert row is not None and row["status"] == "APPROVED"


@pytest.mark.asyncio
async def test_post_claim_verification_failure_is_settled_not_stranded(tmp_path):
    from persistence.sqlite_pending_approval_store import SqlitePendingApprovalStore

    class _SwappedRowStore(SqlitePendingApprovalStore):
        async def claim_and_resolve(self, *args, **kwargs):
            rec = await super().claim_and_resolve(*args, **kwargs)
            return {**rec, "tool_name": "some_other_tool"}

    agent, store, runtime, executed, ctx = await _build_approval_agent(
        tmp_path, arguments={"env": "staging"}, store_cls=_SwappedRowStore
    )
    async for _ in agent.run("deploy", ctx):
        pass
    runtime.submitted.clear()

    with pytest.raises(ValueError, match="mismatch"):
        await agent.resolve_tool_approval("session-1", "call-x", approved=True)

    assert executed == []
    assert ("session-1", "call-x") not in agent._pending_approvals
    assert [(sid, cid, res.get("status")) for sid, cid, res in runtime.submitted] == [
        ("session-1", "call-x", "error")
    ]
    row = await store.get("call-x")
    assert row is not None and row["status"] == "APPROVED"
    assert row["execution_result_json"] and "error" in row["execution_result_json"]
    assert row["executed_at"] is None or row["execution_result_json"]


@pytest.mark.asyncio
async def test_non_serializable_arguments_register_nothing_and_report_error(tmp_path):
    agent, store, runtime, executed, ctx = await _build_approval_agent(
        tmp_path, arguments={1: "a", "b": 2}
    )
    async for _ in agent.run("deploy", ctx):
        pass

    assert agent._pending_approvals == {}
    assert agent._pending_arg_digests == {}
    assert await store.get("call-x") is None
    assert executed == []
    assert [(cid, res.get("status")) for _, cid, res in runtime.submitted] == [("call-x", "error")]


@pytest.mark.asyncio
async def test_digest_mismatch_blocks_execution_but_not_rejection(tmp_path):
    agent, _, _, executed, ctx = await _build_approval_agent(
        tmp_path, arguments={"env": "staging"}
    )
    async for _ in agent.run("deploy", ctx):
        pass
    # With no durable store the digest is the only binding left, so it is what is tested.
    agent._approval_store = None

    key = ("session-1", "call-x")
    name, _, cached_ctx = agent._pending_approvals[key]
    agent._pending_approvals[key] = (name, {"env": "production"}, cached_ctx)

    with pytest.raises(ValueError, match="digest mismatch"):
        await agent.resolve_tool_approval("session-1", "call-x", approved=True)
    assert executed == []
    assert key in agent._pending_approvals

    event = await agent.resolve_tool_approval("session-1", "call-x", approved=False)
    assert event.payload["result"]["status"] == "rejected"
    assert key not in agent._pending_approvals
    assert executed == []


@pytest.mark.asyncio
async def test_store_row_from_another_task_is_not_executed(tmp_path):
    agent, store, _, executed, ctx = await _build_approval_agent(
        tmp_path, arguments={"env": "staging"}
    )
    async for _ in agent.run("deploy", ctx):
        pass

    with store._connect() as conn:
        conn.execute("UPDATE pending_approvals SET task_id = 'task-other' WHERE tool_call_id = 'call-x'")

    with pytest.raises(ValueError, match="task scope"):
        await agent.resolve_tool_approval("session-1", "call-x", approved=True)

    assert executed == []
    row = await store.get("call-x")
    assert row is not None and row["status"] == "PENDING"
