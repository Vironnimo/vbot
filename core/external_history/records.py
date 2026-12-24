"""Lossless source records and their inert, portable conversation projection."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import groupby
from typing import Any, Literal

from core.chat.messages import ChatMessage
from core.external_history.errors import ExternalHistoryError
from core.utils.ids import new_id
from core.utils.surrogates import replace_lone_surrogates
from core.utils.timestamps import canonical_timestamp

SOURCES = {
    "codex": "Codex",
    "claude-code": "Claude Code",
    "opencode": "OpenCode",
    "hermes": "Hermes",
    "openclaw": "OpenClaw",
}


def text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return replace_lone_surrogates(value)
    return replace_lone_surrogates(json.dumps(value, ensure_ascii=False, indent=2))


def timestamp(value: Any, fallback: str) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return fallback
    try:
        if isinstance(value, str):
            return canonical_timestamp(value)
        date = datetime.fromtimestamp(value / 1000 if value > 10**11 else value, UTC)
        return canonical_timestamp(date)
    except ValueError, OverflowError, OSError:
        return fallback


@dataclass(frozen=True)
class ExternalEntry:
    role: str
    content: str
    timestamp: str
    raw: dict[str, Any]
    kind: str = "message"
    # A source can store authored text and activity in the same User or Assistant row.
    # The source digest and fallback title still use the original content.
    parts: tuple[tuple[str, str, str], ...] = ()
    # Source records such as standalone images can add context to the preview
    # without changing the identity of a previously imported row.
    preview: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "kind": self.kind,
            "content": self.content,
            "timestamp": self.timestamp,
            "raw": self.raw,
        }

    def message(self, source: str, session_id: str, ordinal: int) -> ChatMessage:
        # Foreign calls are ordinary Assistant text: no call id, ToolCall, Run,
        # executable Tool grant, opaque reasoning, Usage or System role is imported.
        role: Literal["user", "assistant"] = "user" if self.role == "user" else "assistant"
        content = self.content
        if self.kind != "message" or self.role not in {"user", "assistant"}:
            content = (
                f"Historical {self.kind.replace('_', ' ')} from {SOURCES[source]} "
                f"({self.role}):\n{content}"
            )
        return ChatMessage(
            id=new_id("msg"),
            timestamp=self.timestamp,
            role=role,
            content=content,
            external_history={
                "source": source,
                "session_id": session_id,
                "ordinal": ordinal,
                "role": self.role,
                "kind": self.kind,
                "raw": self.raw,
            },
        )


@dataclass
class ExternalSession:
    source: str
    id: str
    path: str
    title: str
    updated_at: str
    cwd: str = ""
    entries: list[ExternalEntry] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "id": self.id,
            "path": self.path,
            "title": self.title,
            "updated_at": self.updated_at,
            "cwd": self.cwd,
            "entry_count": len(self.entries),
            "warnings": list(self.warnings),
        }

    def messages(self) -> list[ChatMessage]:
        messages = []
        for ordinal, entry in enumerate(self.entries):
            if not entry.parts:
                messages.append(entry.message(self.source, self.id, ordinal))
                continue
            first_id = None
            for (role, kind), group in groupby(entry.parts, key=lambda part: part[:2]):
                segment = "\n\n".join(value for _, _, value in group)
                part = replace(entry, role=role, kind=kind, content=segment)
                message = part.message(self.source, self.id, ordinal)
                if first_id is None:
                    first_id = message.id
                else:
                    # Keep one exact raw source record even for large mixed rows.
                    assert message.external_history is not None
                    del message.external_history["raw"]
                    message.external_history["source_message_id"] = first_id
                messages.append(message)
        return messages


def conversation_entry(raw: dict[str, Any], fallback: str) -> ExternalEntry:
    """Read the common role/content envelope used by Claude, Hermes and OpenClaw."""
    nested = raw.get("message")
    message = nested if isinstance(nested, dict) else raw
    if "content" not in message and not message.get("tool_calls"):
        raise ExternalHistoryError("The transcript contains a message without content.")
    role = str(message.get("role", raw.get("type", "assistant")))
    content = message.get("content", "")
    fragments: list[str] = []
    part_kinds: list[str] = []
    kinds: set[str] = set()
    if isinstance(content, list):
        for block in content:
            part_kind = "message"
            if not isinstance(block, dict):
                fragments.append(text(block))
                part_kinds.append("message" if isinstance(block, str) else "source_record")
                continue
            kind = block.get("type", "")
            if kind in {"text", "input_text", "output_text"}:
                if not isinstance(block.get("text"), str):
                    part_kind = "source_record"
                fragments.append(text(block.get("text")))
            elif kind in {"tool_use", "toolCall"}:
                kinds.add("tool_call")
                part_kind = "tool_activity"
                fragments.append("Tool call: " + text(block))
            elif kind in {"tool_result", "toolResult"}:
                kinds.add("tool_result")
                part_kind = "tool_activity"
                fragments.append("Tool result: " + text(block))
            elif kind in {"thinking", "reasoning"}:
                part_kind = "reasoning"
                fragments.append(text(block.get("thinking", block.get("text", ""))))
            else:
                part_kind = "source_record"
                fragments.append("Source content block: " + text(block))
            part_kinds.append(part_kind)
    else:
        fragments.append(text(content))
        part_kinds.append("message" if isinstance(content, str) else "source_record")
    calls = message.get("tool_calls")
    if calls:
        kinds.add("tool_call")
        fragments.append("Tool calls: " + text(calls))
        part_kinds.append("tool_activity")
    if role in {"tool", "toolResult"}:
        kinds.add("tool_result")
        fragments.insert(
            0,
            "Tool: "
            + text(message.get("name", message.get("tool_name", message.get("toolName", "")))),
        )
        role = "tool"
    kind = "tool_activity" if kinds else "message"
    if role not in {"user", "assistant", "tool"}:
        kind = "context"
    parts = _message_parts(role, kind, part_kinds, fragments)
    # Claude puts Tool Results in User envelopes. Preserve the source row's
    # historical classification for previews and imports, even when a separate
    # text part in that row is an actual User follow-up.
    if role == "user" and "tool_result" in kinds:
        role = "tool"
    return ExternalEntry(
        role,
        "\n\n".join(fragments),
        timestamp(raw.get("timestamp", message.get("timestamp")), fallback),
        raw,
        kind,
        parts,
    )


def _message_parts(
    role: str, kind: str, part_kinds: list[str], fragments: list[str]
) -> tuple[tuple[str, str, str], ...]:
    if role not in {"user", "assistant"} or all(part_kind == kind for part_kind in part_kinds):
        return ()
    return tuple(
        ("tool" if role == "user" and typ == "tool_activity" else role, typ, value)
        for typ, value in zip(part_kinds, fragments, strict=True)
        if value
    )
