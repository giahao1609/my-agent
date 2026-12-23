from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from core.conversation import ConversationRecord, make_title, match_conversations
from core.message import MessageRecord, MessageRole
from core.project import ProjectRecord
from my_agent_mcp import server, transcript_sync
from persistence.sqlite_conversation_store import SQLiteConversationStore
from persistence.sqlite_project_store import SQLiteProjectStore

_START = datetime(2026, 12, 1, tzinfo=UTC)
_AG_ID = "355a01bb-bdf7-4d19-8330-a272c3c40ef1"
_CODER_ID = "runtime-4542a2e916024fae883b3fc0cd2a5c2c"


async def _add(store, conversation_id, content, *, minutes, runtime=None, title=None):
    at = _START + timedelta(minutes=minutes)
    await store.create(
        ConversationRecord(
            conversation_id=conversation_id,
            project_id="p1",
            title=title,
            created_at=at,
            updated_at=at,
        )
    )
    await store.add_message(
        MessageRecord(
            message_id=f"m-{conversation_id}",
            project_id="p1",
            conversation_id=conversation_id,
            role=MessageRole.USER,
            content=content,
            metadata={"runtime": runtime} if runtime else {},
            created_at=at,
        )
    )


@pytest.fixture
async def store(tmp_path, monkeypatch):
    store = SQLiteConversationStore(tmp_path / "agent.db")
    await store.initialize()
    await _add(store, _AG_ID, "Sửa lỗi\n  đăng nhập", minutes=0, runtime="antigravity")
    await _add(store, _CODER_ID, "Dựng background 3D", minutes=5, title="Dựng background 3D")

    project = ProjectRecord(project_id="p1", name="P", workspace_path=str(tmp_path))

    async def initialize() -> None:
        return None

    async def bound_project(project_id=None):
        return project

    monkeypatch.setattr(server, "_initialize", initialize)
    monkeypatch.setattr(server, "_require_bound_project", bound_project)
    monkeypatch.setattr(server, "_resolve_project", bound_project)
    monkeypatch.setattr(server, "conversations", store)
    return store


def test_make_title_collapses_whitespace_and_truncates() -> None:
    assert make_title("  a\n\n b  ") == "a b"
    assert make_title(" \n ") is None
    assert len(make_title("x" * 500)) == 120


def test_match_by_id_prefix_requires_eight_characters() -> None:
    records = (ConversationRecord(conversation_id=_CODER_ID, project_id="p1"),)
    assert match_conversations(records, "4542a2e9") == records
    assert match_conversations(records, "4542a2e") == ()
    assert match_conversations(records, "  ") == ()


@pytest.mark.asyncio
async def test_backfill_titles_keeps_existing_titles_and_order(store) -> None:
    assert await store.backfill_titles("p1") == 1
    assert await store.backfill_titles("p1") == 0

    newest, oldest = await store.list_for_project("p1")
    assert (newest.conversation_id, newest.title) == (_CODER_ID, "Dựng background 3D")
    assert (oldest.title, oldest.updated_at) == ("Sửa lỗi đăng nhập", _START)


@pytest.mark.asyncio
async def test_list_conversations_returns_title_source_and_date(store) -> None:
    result = await server.list_conversations()

    assert result["total"] == 2
    assert [(c["title"], c["source"]) for c in result["conversations"]] == [
        ("Dựng background 3D", "coder_session"),
        ("Sửa lỗi đăng nhập", "antigravity"),
    ]
    assert result["conversations"][1]["updated_at"] == _START.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [_AG_ID, "355a01bb", "ĐĂNG NHẬP"])
async def test_history_and_resume_accept_name_or_short_id(store, reference) -> None:
    history = await server.get_coder_history(reference)
    assert history["session_id"] == _AG_ID
    assert len(history["history"]) == 1

    found, _ = await server._find_conversation("p1", reference)
    assert found.conversation_id == _AG_ID


@pytest.mark.asyncio
async def test_ambiguous_name_returns_candidates_without_history(store) -> None:
    await _add(store, "aaaaaaaa-1", "Sửa lỗi thanh toán", minutes=9)

    result = await server.get_coder_history("sửa lỗi")

    assert result["status"] == "ambiguous_conversation"
    assert result["history"] == []
    assert len(result["candidates"]) == 2


@pytest.mark.asyncio
async def test_transcript_sync_titles_new_conversation(tmp_path) -> None:
    database = tmp_path / "sync.db"
    projects = SQLiteProjectStore(database)
    await projects.initialize()
    await projects.create(
        ProjectRecord(project_id="p1", name="P", workspace_path=str(tmp_path))
    )
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        '{"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", '
        '"content": "<USER_REQUEST>Fix login</USER_REQUEST>"}\n',
        encoding="utf-8",
    )

    await transcript_sync.sync(
        {
            "conversationId": _AG_ID,
            "transcriptPath": str(transcript),
            "workspacePaths": [str(tmp_path)],
        },
        db_path=database,
    )

    synced = SQLiteConversationStore(database)
    assert (await synced.get("p1", _AG_ID)).title == "Fix login"
