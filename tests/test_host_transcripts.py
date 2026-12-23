from __future__ import annotations

import json

import pytest

from my_agent_mcp import host_transcripts
from persistence.sqlite_conversation_store import SQLiteConversationStore

_AT = "2026-12-01T10:00:00.000Z"


def _write(path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")


def _claude(cwd, text, *, uuid="u1", **extra):
    return {
        "type": "user",
        "uuid": uuid,
        "cwd": str(cwd),
        "timestamp": _AT,
        "message": {"role": "user", "content": text},
        **extra,
    }


def _codex(cwd, session_id, text, thread_source="user"):
    return [
        {
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": str(cwd), "thread_source": thread_source},
        },
        {
            "type": "response_item",
            "timestamp": _AT,
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            },
        },
    ]


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    host_transcripts._imported.clear()
    store = SQLiteConversationStore(tmp_path / "agent.db")
    await store.initialize()
    workspace = tmp_path / "work"
    (workspace / "nested").mkdir(parents=True)
    return store, workspace, tmp_path


@pytest.mark.asyncio
async def test_imports_claude_and_codex_chats_once(env) -> None:
    store, workspace, root = env
    claude = root / "claude/projects/slug/claude-chat-1.jsonl"
    records = [
        _claude(workspace, "<system-reminder>hidden</system-reminder>Fix login"),
        _claude(workspace, "tool output", uuid="u2", toolUseResult={"x": 1}),
        {"type": "custom-title", "customTitle": "Login bug"},
    ]
    _write(claude, records)
    _write(
        root / "codex/sessions/2026/a.jsonl",
        _codex(workspace, "codex-chat-1", "# AGENTS.md instructions for x"),
    )
    _write(root / "codex/sessions/2026/b.jsonl", _codex(workspace, "codex-chat-2", "Add tests"))

    assert await host_transcripts.import_host_chats(store, "p1", str(workspace)) == 2
    host_transcripts._imported.clear()
    assert await host_transcripts.import_host_chats(store, "p1", str(workspace)) == 0

    found = {c.conversation_id: c.title for c in await store.list_for_project("p1")}
    assert found == {"claude-chat-1": "Login bug", "codex-chat-2": None}
    [message] = await store.history("p1", "claude-chat-1")
    assert (message.content, message.metadata["runtime"]) == ("Fix login", "claude")

    records.append(_claude(workspace, "And logout", uuid="u3"))
    _write(claude, records)
    host_transcripts._imported.clear()
    assert await host_transcripts.import_host_chats(store, "p1", str(workspace)) == 1


@pytest.mark.asyncio
async def test_skips_other_workspaces_subagents_and_redacts_secrets(env) -> None:
    store, workspace, root = env
    secret = "ghp_" + "a" * 36
    _write(root / "claude/projects/s/mine.jsonl", [_claude(workspace, f"token {secret}")])
    _write(root / "claude/projects/s/other.jsonl", [_claude(root / "elsewhere", "no")])
    _write(root / "claude/projects/s/nested.jsonl", [_claude(workspace / "nested", "no")])
    _write(
        root / "codex/sessions/g.jsonl",
        _codex(workspace, "guardian-1", "review", thread_source="guardian_review"),
    )

    await host_transcripts.import_host_chats(
        store, "p1", str(workspace), [str(workspace), str(workspace / "nested")]
    )

    [conversation] = await store.list_for_project("p1")
    assert conversation.conversation_id == "mine"
    [message] = await store.history("p1", "mine")
    assert secret not in message.content


@pytest.mark.asyncio
async def test_import_can_be_turned_off(env, monkeypatch) -> None:
    store, workspace, root = env
    _write(root / "claude/projects/s/mine.jsonl", [_claude(workspace, "hello")])
    monkeypatch.setenv("MYAGENT_HOST_CHAT_IMPORT", "0")

    assert await host_transcripts.import_host_chats(store, "p1", str(workspace)) == 0
