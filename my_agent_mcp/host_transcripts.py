"""Import native Claude Code and Codex chats into MyAgent conversation history.

Antigravity pushes its transcript through a hook (`transcript_sync`). Claude Code
and Codex chats are instead read from their local files when conversations are
listed or looked up. Set MYAGENT_HOST_CHAT_IMPORT=0 to turn this off.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from core.conversation import ConversationRecord, make_title
from core.message import MessageRecord, MessageRole
from core.security_scanner import SecretRedactor
from persistence.sqlite_conversation_store import SQLiteConversationStore

logger = logging.getLogger(__name__)

_INJECTED_BLOCK = re.compile(
    r"<(system-reminder|environment_context|task-notification|local-command-caveat|"
    r"local-command-stdout|command-name|command-message|ide_opened_file|ide_selection)\b[^>]*>"
    r".*?</\1>",
    re.DOTALL,
)
_PASTE_TAG = re.compile(r"</?(?:pasted_content|command-args)\b[^>]*>")
# Whole messages that a host writes on the user's behalf.
_HOST_AUTHORED = ("<", "# AGENTS.md instructions", "[Request interrupted", "Caveat:")
_CODEX_REQUEST_MARKER = "## My request for Codex:"

# Path -> (mtime, project ID) of files already imported by this process.
_imported: dict[tuple[str, str], float] = {}


@dataclass(slots=True)
class HostChat:
    conversation_id: str
    runtime: str
    cwd: str
    title: str | None = None
    # (record key, role, text, timestamp)
    messages: list[tuple[str, MessageRole, str, datetime]] = field(default_factory=list)


def _records(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield record


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") in {"text", "input_text", "output_text"}
    )


def _clean(text: str, role: MessageRole) -> str:
    if role is MessageRole.USER:
        text = _INJECTED_BLOCK.sub("", text)
        text = _PASTE_TAG.sub("", text).strip()
        if _CODEX_REQUEST_MARKER in text:
            text = text.split(_CODEX_REQUEST_MARKER, 1)[1].strip()
        if text.startswith(_HOST_AUTHORED):
            return ""
    return SecretRedactor.redact(text.strip())


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _append(chat: HostChat, key: str, role_name: object, content: object, at: object) -> None:
    if role_name not in {"user", "assistant"}:
        return
    role = MessageRole.USER if role_name == "user" else MessageRole.ASSISTANT
    text = _clean(_text(content), role)
    timestamp = _timestamp(at)
    if text and timestamp:
        chat.messages.append((key, role, text, timestamp))


def read_claude_chat(path: Path) -> HostChat | None:
    chat = HostChat(conversation_id=path.stem, runtime="claude", cwd="")
    custom_title = ai_title = None
    for index, record in enumerate(_records(path)):
        kind = record.get("type")
        if kind == "custom-title":
            custom_title = record.get("customTitle") or custom_title
        elif kind == "ai-title":
            ai_title = record.get("aiTitle") or ai_title
        if kind not in {"user", "assistant"} or any(
            record.get(flag)
            for flag in ("isMeta", "isSidechain", "isCompactSummary", "toolUseResult")
        ):
            continue
        chat.cwd = chat.cwd or str(record.get("cwd") or "")
        message = record.get("message")
        if isinstance(message, dict):
            key = str(record.get("uuid") or index)
            _append(chat, key, message.get("role"), message.get("content"), record.get("timestamp"))
    chat.title = custom_title or ai_title
    return chat


def read_codex_chat(path: Path) -> HostChat | None:
    chat: HostChat | None = None
    for index, record in enumerate(_records(path)):
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if record.get("type") == "session_meta" and chat is None:
            # Guardian reviews and spawned sub-agents are not chats the user held.
            if payload.get("thread_source") not in {None, "user"} or not payload.get("id"):
                return None
            chat = HostChat(str(payload["id"]), "codex", str(payload.get("cwd") or ""))
        elif chat and record.get("type") == "response_item" and payload.get("type") == "message":
            _append(
                chat, str(index), payload.get("role"), payload.get("content"), record.get("timestamp")
            )
    return chat


def _peek_cwd(path: Path) -> str:
    for index, record in enumerate(_records(path)):
        payload = record.get("payload")
        cwd = record.get("cwd") or (payload.get("cwd") if isinstance(payload, dict) else None)
        if cwd:
            return str(cwd)
        if index >= 200:
            break
    return ""


def _resolve(value: str) -> Path:
    return Path(value).expanduser().resolve()


def _belongs(cwd: str, workspace: Path, other_workspaces: Sequence[Path]) -> bool:
    if not cwd:
        return False
    location = _resolve(cwd)
    if not location.is_relative_to(workspace):
        return False
    # A project registered deeper inside this workspace owns its own chats.
    return not any(
        other != workspace and other.is_relative_to(workspace) and location.is_relative_to(other)
        for other in other_workspaces
    )


def _codex_titles(codex_home: Path) -> dict[str, str]:
    index = codex_home / "session_index.jsonl"
    if not index.is_file():
        return {}
    return {
        str(record["id"]): str(record["thread_name"])
        for record in _records(index)
        if record.get("id") and record.get("thread_name")
    }


async def import_host_chats(
    store: SQLiteConversationStore,
    project_id: str,
    workspace_path: str,
    other_workspaces: Sequence[str] = (),
) -> int:
    """Import new Claude Code and Codex messages for one project; return how many."""
    if os.environ.get("MYAGENT_HOST_CHAT_IMPORT", "").strip() == "0":
        return 0

    claude_home = _resolve(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
    codex_home = _resolve(os.environ.get("CODEX_HOME") or "~/.codex")
    workspace = _resolve(workspace_path)
    others = [_resolve(path) for path in other_workspaces]
    titles = _codex_titles(codex_home)
    sources = (
        (read_claude_chat, claude_home.glob("projects/*/*.jsonl")),
        (read_codex_chat, codex_home.glob("sessions/**/*.jsonl")),
    )

    added = 0
    for reader, paths in sources:
        for path in paths:
            try:
                key = (str(path), project_id)
                mtime = path.stat().st_mtime
                if _imported.get(key) == mtime:
                    continue
                if not _belongs(_peek_cwd(path), workspace, others):
                    continue
                chat = reader(path)
                if chat is not None and chat.messages:
                    added += await _store_chat(store, project_id, chat, titles)
                _imported[key] = mtime
            except Exception:  # one unreadable chat must not hide the rest
                logger.warning("Could not import host chat %s", path, exc_info=True)
    return added


async def _store_chat(
    store: SQLiteConversationStore,
    project_id: str,
    chat: HostChat,
    codex_titles: dict[str, str],
) -> int:
    host_title = chat.title or codex_titles.get(chat.conversation_id)
    times = [at for _, _, _, at in chat.messages]
    record = ConversationRecord(
        conversation_id=chat.conversation_id,
        project_id=project_id,
        title=make_title(SecretRedactor.redact(host_title)) if host_title else None,
        created_at=min(times),
        updated_at=max(times),
    )
    messages = []
    for record_key, role, text, at in chat.messages:
        identity = f"{chat.runtime}\0{project_id}\0{chat.conversation_id}\0{record_key}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        messages.append(
            MessageRecord(
                message_id=f"{chat.runtime}-{digest}",
                project_id=project_id,
                conversation_id=chat.conversation_id,
                role=role,
                content=text,
                metadata={"runtime": chat.runtime},
                created_at=at,
            )
        )
    return await store.import_conversation(record, messages)
