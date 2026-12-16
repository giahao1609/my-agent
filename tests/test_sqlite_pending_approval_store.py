from __future__ import annotations

import pytest
from pathlib import Path

from persistence.sqlite_pending_approval_store import SqlitePendingApprovalStore


@pytest.mark.asyncio
async def test_save_and_get(tmp_path: Path) -> None:
    store = SqlitePendingApprovalStore(tmp_path / "approvals.db")
    await store.initialize()

    approval = {
        "tool_call_id": "call-abc",
        "tool_name": "delete_path",
        "arguments": {"path": "cache/", "recursive": True},
        "reason": "Xóa thư mục",
        "risk_explanation": "Sẽ xóa toàn bộ cache",
        "prompt": "Bạn có muốn xóa?",
        "task_id": "task-1",
    }
    await store.save(approval)

    result = await store.get("call-abc")
    assert result is not None
    assert result["tool_call_id"] == "call-abc"
    assert result["tool_name"] == "delete_path"
    assert result["arguments"] == {"path": "cache/", "recursive": True}
    assert result["task_id"] == "task-1"


@pytest.mark.asyncio
async def test_list_by_task(tmp_path: Path) -> None:
    store = SqlitePendingApprovalStore(tmp_path / "approvals.db")
    await store.initialize()

    for i in range(3):
        await store.save({
            "tool_call_id": f"call-{i}",
            "tool_name": "run_command",
            "arguments": {},
            "reason": f"reason-{i}",
            "risk_explanation": "",
            "prompt": "proceed?",
            "task_id": "task-10" if i < 2 else "task-99",
        })

    task10 = await store.list_by_task("task-10")
    assert len(task10) == 2
    assert all(a["task_id"] == "task-10" for a in task10)

    task99 = await store.list_by_task("task-99")
    assert len(task99) == 1


@pytest.mark.asyncio
async def test_delete_removes_record(tmp_path: Path) -> None:
    store = SqlitePendingApprovalStore(tmp_path / "approvals.db")
    await store.initialize()

    await store.save({
        "tool_call_id": "call-del",
        "tool_name": "delete_path",
        "arguments": {},
        "reason": "",
        "risk_explanation": "",
        "prompt": "ok?",
        "task_id": "task-1",
    })

    deleted = await store.delete("call-del")
    assert deleted is not None
    assert deleted["tool_call_id"] == "call-del"

    after = await store.get("call-del")
    assert after is None


@pytest.mark.asyncio
async def test_list_all(tmp_path: Path) -> None:
    store = SqlitePendingApprovalStore(tmp_path / "approvals.db")
    await store.initialize()

    for i in range(5):
        await store.save({
            "tool_call_id": f"call-{i}",
            "tool_name": "run_command",
            "arguments": {},
            "reason": "",
            "risk_explanation": "",
            "prompt": "",
            "task_id": f"task-{i}",
        })

    all_records = await store.list_all()
    assert len(all_records) == 5


@pytest.mark.asyncio
async def test_save_overwrites_existing(tmp_path: Path) -> None:
    """Idempotent re-save with matching scope/operation updates descriptive metadata without duplicating or mutating arguments."""
    store = SqlitePendingApprovalStore(tmp_path / "approvals.db")
    await store.initialize()

    await store.save({
        "tool_call_id": "call-upsert",
        "tool_name": "delete_path",
        "arguments": {"path": "old"},
        "reason": "v1",
        "risk_explanation": "",
        "prompt": "",
        "task_id": "task-1",
    })
    await store.save({
        "tool_call_id": "call-upsert",
        "tool_name": "delete_path",
        "arguments": {"path": "old"},
        "reason": "v2",
        "risk_explanation": "",
        "prompt": "",
        "task_id": "task-1",
    })

    all_records = await store.list_all()
    assert len(all_records) == 1
    assert all_records[0]["reason"] == "v2"
    assert all_records[0]["arguments"] == {"path": "old"}


@pytest.mark.asyncio
async def test_delete_nonexistent_returns_none(tmp_path: Path) -> None:
    store = SqlitePendingApprovalStore(tmp_path / "approvals.db")
    await store.initialize()

    result = await store.delete("call-does-not-exist")
    assert result is None


@pytest.mark.asyncio
async def test_persistence_across_instances(tmp_path: Path) -> None:
    """Data saved by one store instance should be readable by a new instance on the same DB."""
    db_path = tmp_path / "approvals.db"
    store1 = SqlitePendingApprovalStore(db_path)
    await store1.initialize()
    await store1.save({
        "tool_call_id": "call-persist",
        "tool_name": "run_command",
        "arguments": {},
        "reason": "durability test",
        "risk_explanation": "",
        "prompt": "",
        "task_id": "task-1",
    })

    # Simulate restart by creating a fresh instance
    store2 = SqlitePendingApprovalStore(db_path)
    await store2.initialize()
    result = await store2.get("call-persist")
    assert result is not None
    assert result["reason"] == "durability test"


@pytest.mark.asyncio
async def test_f1_terminal_approval_stays_immutable_after_ttl_expiry(tmp_path: Path) -> None:
    """F1: APPROVED/REJECTED/EXPIRED approvals must remain terminal even after expires_at elapses."""
    from datetime import UTC, datetime, timedelta

    store = SqlitePendingApprovalStore(tmp_path / "f1.db")
    await store.initialize()
    past_iso = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    for call_id, target_status in (("call-f1-app", "APPROVED"), ("call-f1-rej", "REJECTED")):
        await store.save({
            "tool_call_id": call_id,
            "task_id": "task-1",
            "project_id": "proj-1",
            "session_id": "sess-1",
            "tool_name": "run_command",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        })
        resolved = await store.claim_and_resolve(
            call_id,
            status=target_status,
            task_id="task-1",
            project_id="proj-1",
            note=f"initial-{target_status.lower()}",
        )
        assert resolved["status"] == target_status

        # Simulate time passing beyond TTL on the already-terminal row
        with store._connect() as conn:
            conn.execute(
                "UPDATE pending_approvals SET expires_at = ? WHERE tool_call_id = ?",
                (past_iso, call_id),
            )

        before = await store.get(call_id)
        assert before is not None
        with pytest.raises(ValueError, match="non-pending state"):
            await store.claim_and_resolve(
                call_id,
                status="REJECTED" if target_status == "APPROVED" else "APPROVED",
                task_id="task-1",
                project_id="proj-1",
                note="replay-after-ttl",
            )
        after = await store.get(call_id)
        assert after == before
        assert after["status"] == target_status
        assert after["resolution_note"] == f"initial-{target_status.lower()}"


@pytest.mark.asyncio
async def test_f3_sqlite_task_scope_collision_and_legacy_missing_task_fail_closed(tmp_path: Path) -> None:
    """F3: Same tool_call_id within same project/session/tool cannot be reassigned or adopted by another task."""
    import asyncio

    store = SqlitePendingApprovalStore(tmp_path / "f3.db")
    await store.initialize()

    await store.save({
        "tool_call_id": "call-task-collide",
        "task_id": "task-1",
        "session_id": "sess-1",
        "project_id": "proj-1",
        "tool_name": "bash",
        "reason": "original",
    })

    # Same project/session/tool, different task_id -> must fail closed without mutation
    with pytest.raises(ValueError, match="task"):
        await store.save({
            "tool_call_id": "call-task-collide",
            "task_id": "task-2",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "tool_name": "bash",
            "reason": "hijacked",
        })
    rec = await store.get("call-task-collide")
    assert rec is not None
    assert rec["task_id"] == "task-1"
    assert rec["reason"] == "original"

    # Legacy missing task_id record cannot silently adopt a new task_id
    await store.save({
        "tool_call_id": "call-legacy-no-task",
        "session_id": "sess-1",
        "project_id": "proj-1",
        "tool_name": "bash",
        "reason": "legacy-v1",
    })
    # Legacy unowned idempotent re-save without task_id still works
    await store.save({
        "tool_call_id": "call-legacy-no-task",
        "session_id": "sess-1",
        "project_id": "proj-1",
        "tool_name": "bash",
        "reason": "legacy-v2",
    })
    legacy_ok = await store.get("call-legacy-no-task")
    assert legacy_ok is not None and legacy_ok["task_id"] is None and legacy_ok["reason"] == "legacy-v2"

    # Attempting to adopt legacy unowned approval into task-intruder fails closed
    with pytest.raises(ValueError, match="task"):
        await store.save({
            "tool_call_id": "call-legacy-no-task",
            "task_id": "task-intruder",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "tool_name": "bash",
            "reason": "adopted",
        })
    legacy_after = await store.get("call-legacy-no-task")
    assert legacy_after is not None and legacy_after["task_id"] is None and legacy_after["reason"] == "legacy-v2"

    # Concurrent conflicting registration on brand-new ID: 1 winner, 1 clean ValueError, no IntegrityError
    outcomes = await asyncio.gather(
        store.save({
            "tool_call_id": "call-concurrent-task",
            "task_id": "task-a",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "tool_name": "bash",
        }),
        store.save({
            "tool_call_id": "call-concurrent-task",
            "task_id": "task-b",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "tool_name": "bash",
        }),
        return_exceptions=True,
    )
    ok_count = sum(1 for r in outcomes if r is None)
    err_list = [r for r in outcomes if isinstance(r, Exception)]
    assert ok_count == 1
    assert len(err_list) == 1 and isinstance(err_list[0], ValueError)


@pytest.mark.asyncio
async def test_f4_pending_approval_arguments_immutable_and_coder_resume_safe(tmp_path: Path) -> None:
    """F4: Existing PENDING approval cannot change arguments or adopt missing scope fields on re-save, nor execute substituted args on Coder resume."""
    from agents.coder_stack import build_coder_agent_stack
    from core.context import ExecutionContext
    from core.session import SessionRecord, SessionState
    from core.tools import ToolDefinition, ToolPermission

    db_path = tmp_path / "f4_payload.db"
    stack = await build_coder_agent_stack(db_path)
    store = stack.approval_store
    assert store is not None

    await store.save({
        "tool_call_id": "call-exec-safe",
        "task_id": "task-1",
        "session_id": "sess-1",
        "project_id": "proj-1",
        "tool_name": "run_shell",
        "arguments": {"cmd": "echo safe"},
        "reason": "Run safe command",
        "status": "PENDING",
    })
    orig = await store.get("call-exec-safe")
    assert orig is not None

    # 1. Duplicate save with matching scope/tool_name but substituted arguments MUST fail closed
    with pytest.raises(ValueError, match="arguments"):
        await store.save({
            "tool_call_id": "call-exec-safe",
            "task_id": "task-1",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "tool_name": "run_shell",
            "arguments": {"cmd": "rm -rf /"},
            "reason": "Run safe command",
            "status": "PENDING",
        })
    # Also test clearing arguments to empty dict
    with pytest.raises(ValueError, match="arguments"):
        await store.save({
            "tool_call_id": "call-exec-safe",
            "task_id": "task-1",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "tool_name": "run_shell",
            "arguments": {},
            "status": "PENDING",
        })

    # Original record & TTL preserved verbatim
    after_attack = await store.get("call-exec-safe")
    assert after_attack == orig
    assert after_attack["arguments"] == {"cmd": "echo safe"}

    # 2. Legacy record with missing project_id/session_id cannot silently adopt scope
    await store.save({
        "tool_call_id": "call-legacy-noscope",
        "task_id": "task-1",
        "tool_name": "run_shell",
        "arguments": {"cmd": "ls"},
    })
    with pytest.raises(ValueError):
        await store.save({
            "tool_call_id": "call-legacy-noscope",
            "task_id": "task-1",
            "project_id": "proj-intruder",
            "session_id": "sess-intruder",
            "tool_name": "run_shell",
            "arguments": {"cmd": "ls"},
        })
    legacy_row = await store.get("call-legacy-noscope")
    assert legacy_row is not None and legacy_row["project_id"] is None and legacy_row["session_id"] is None

    # 3. Coder resume path executes ONLY original approved arguments, never substituted ones
    executed_args: list[dict] = []

    async def run_shell_handler(ctx: ExecutionContext, args: dict) -> dict:
        executed_args.append(dict(args))
        return {"status": "ok", "cmd": args.get("cmd")}

    ctx = ExecutionContext(workspace_id="ws-1", session_id="sess-1", project_id="proj-1", task_id="task-1")
    await stack.session_store.save(
        SessionRecord(
            session_id="sess-1",
            context=ctx,
            state=SessionState.WAITING_APPROVAL,
        )
    )
    resumed_stack = await build_coder_agent_stack(db_path)
    resumed_stack.tool_registry.register(
        ToolDefinition(
            name="run_shell",
            description="shell",
            input_schema={"type": "object"},
            handler=run_shell_handler,
            permissions=frozenset({ToolPermission.DESTRUCTIVE}),
        )
    )
    restored = resumed_stack.agent.restore_pending_approvals("sess-1", (), ctx)
    assert restored == ("call-exec-safe",)

    await resumed_stack.agent.resolve_tool_approval("sess-1", "call-exec-safe", approved=True, submit_result=False)
    assert executed_args == [{"cmd": "echo safe"}]


@pytest.mark.asyncio
async def test_finding_a_redacted_secret_collision_fails_closed(tmp_path: Path) -> None:
    """Finding A: Different raw secrets masking to identical redacted JSON must fail closed without storing raw secrets."""
    store = SqlitePendingApprovalStore(tmp_path / "finding_a.db")
    await store.initialize()

    await store.save({
        "tool_call_id": "call-secret-1",
        "task_id": "task-1",
        "session_id": "sess-1",
        "project_id": "proj-1",
        "tool_name": "deploy_token",
        "arguments": {"api_key": "sk-alpha111111111111111111111"},
        "reason": "v1",
    })
    stored = await store.get("call-secret-1")
    assert stored is not None
    # Privacy preserved: raw secret must NEVER be persisted in SQLite
    assert stored["arguments"] == {"api_key": "[REDACTED_OPENAI_KEY]"}
    assert "sk-alpha" not in str(stored)

    # Duplicate save with a DIFFERENT raw secret that redacts to identical JSON must fail closed
    with pytest.raises(ValueError, match="arguments"):
        await store.save({
            "tool_call_id": "call-secret-1",
            "task_id": "task-1",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "tool_name": "deploy_token",
            "arguments": {"api_key": "sk-beta2222222222222222222222"},
            "reason": "v1",
        })

    # Submitting pre-masked sentinel directly must also fail closed since original equivalence cannot be proven
    with pytest.raises(ValueError, match="arguments"):
        await store.save({
            "tool_call_id": "call-secret-1",
            "task_id": "task-1",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "tool_name": "deploy_token",
            "arguments": {"api_key": "[REDACTED_OPENAI_KEY]"},
            "reason": "v1",
        })
    assert await store.get("call-secret-1") == stored

    # Legitimate non-secret idempotent registration remains safely verifiable and preserved
    await store.save({
        "tool_call_id": "call-nonsecret-ok",
        "task_id": "task-1",
        "session_id": "sess-1",
        "project_id": "proj-1",
        "tool_name": "read_file",
        "arguments": {"path": "README.md"},
        "reason": "v1",
    })
    orig_ns = await store.get("call-nonsecret-ok")
    assert orig_ns is not None
    await store.save({
        "tool_call_id": "call-nonsecret-ok",
        "task_id": "task-1",
        "session_id": "sess-1",
        "project_id": "proj-1",
        "tool_name": "read_file",
        "arguments": {"path": "README.md"},
        "reason": "v2",
    })
    updated_ns = await store.get("call-nonsecret-ok")
    assert updated_ns is not None and updated_ns["reason"] == "v2" and updated_ns["expires_at"] == orig_ns["expires_at"]


@pytest.mark.asyncio
async def test_secret_dict_keys_are_never_stored_in_plaintext(tmp_path) -> None:
    import json
    import sqlite3

    store = SqlitePendingApprovalStore(tmp_path / "redaction.db")
    await store.initialize()
    await store.save({
        "tool_call_id": "call-pw",
        "session_id": "s1",
        "project_id": "p1",
        "tool_name": "deploy",
        "arguments": {"command": "deploy", "password": "hunter2secret"},
        "status": "PENDING",
    })
    await store.save({
        "tool_call_id": "call-ok",
        "session_id": "s1",
        "project_id": "p1",
        "tool_name": "deploy",
        "arguments": {"a": "password=", "b": "x"},
        "status": "PENDING",
    })

    with sqlite3.connect(tmp_path / "redaction.db") as conn:
        rows = dict(conn.execute("SELECT tool_call_id, arguments_json FROM pending_approvals"))
    assert "hunter2secret" not in rows["call-pw"]
    assert json.loads(rows["call-pw"])["command"] == "deploy"
    assert json.loads(rows["call-ok"])["b"] == "x"
    assert (await store.get("call-ok")) is not None
