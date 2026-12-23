from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime


def utc_now() -> datetime:
    return datetime.now(UTC)


TITLE_MAX_LENGTH = 120
MIN_ID_PREFIX_LENGTH = 8
_RUNTIME_ID_PREFIX = 'runtime-'


def make_title(text: str) -> str | None:
    """One-line conversation title taken from a message."""
    collapsed = ' '.join(unicodedata.normalize('NFC', text).split())
    return collapsed[:TITLE_MAX_LENGTH].rstrip() or None


def match_conversations(
    conversations: Sequence[ConversationRecord],
    reference: str,
) -> tuple[ConversationRecord, ...]:
    """Find conversations by exact ID, else ID prefix, else part of the title."""
    wanted = reference.strip()
    if not wanted:
        return ()

    exact = tuple(c for c in conversations if c.conversation_id == wanted)
    if exact:
        return exact

    if len(wanted) >= MIN_ID_PREFIX_LENGTH:
        by_id = tuple(
            c for c in conversations
            if c.conversation_id.startswith(wanted)
            or c.conversation_id.removeprefix(_RUNTIME_ID_PREFIX).startswith(wanted)
        )
        if by_id:
            return by_id

    needle = (make_title(wanted) or '').casefold()
    return tuple(
        c for c in conversations
        if c.title and needle in unicodedata.normalize('NFC', c.title).casefold()
    )


@dataclass(slots=True)
class ConversationRecord:
    conversation_id: str
    project_id: str
    title: str | None = None
    summary: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.conversation_id.strip():
            raise ValueError('conversation_id must not be empty')
        if not self.project_id.strip():
            raise ValueError('project_id must not be empty')

    def touch(self) -> None:
        self.updated_at = utc_now()
