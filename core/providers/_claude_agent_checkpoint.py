"""Locate a verified SDK resume boundary in a private Claude Code transcript."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

from core.utils.file_status import is_file_strict


def _result_ids(content: Any) -> list[str] | None:
    """Live MCP handoffs contain only Results. Steering is a separate attachment."""
    if not isinstance(content, list) or not content:
        return None
    ids = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            return None
        call_id = block.get("tool_use_id")
        if not isinstance(call_id, str):
            return None
        ids.append(call_id)
    return ids


def _records(path: Path, session_id: str) -> Iterator[dict[str, Any]]:
    """Read one SDK conversation, retaining only ids across large media records."""
    if not is_file_strict(path, follow_symlinks=False):
        return
    parent = None
    seen: set[str] = set()
    tools: dict[str, str] = {}
    with path.open("rb") as stream:
        # Bound malformed records like an individual SDK message.
        while line := stream.readline(64 * 1024 * 1024):
            if not line.endswith(b"\n"):
                raise ValueError
            row = json.loads(line)
            del line
            if not isinstance(row, dict) or not isinstance(row.get("type"), str):
                raise ValueError
            kind = row["type"]
            if kind not in ("user", "assistant", "attachment"):
                if "uuid" in row:
                    raise ValueError
                if kind == "api-request" and row.get("querySource") == "sdk":
                    if row.get("sessionId") != session_id:
                        raise ValueError
                    tools.clear()
                    yield row
                continue
            key = row.get("uuid")
            if (
                row.get("sessionId") != session_id
                or row.get("isSidechain") is not False
                or "parentUuid" not in row
                or not isinstance(key, str)
                or str(UUID(key)) != key
                or key in seen
            ):
                raise ValueError
            if kind == "attachment":
                attachment = row.get("attachment")
                if not isinstance(attachment, dict) or not isinstance(attachment.get("type"), str):
                    raise ValueError
            else:
                message = row.get("message")
                if not isinstance(message, dict) or message.get("role") != kind:
                    raise ValueError
                content = message.get("content")
                if not isinstance(content, list | str):
                    raise ValueError
            if kind == "user" and (source := row.get("sourceToolAssistantUUID")):
                # Parallel MCP Results each point back to their own Assistant
                # ToolUseBlock, not the immediately preceding transcript row.
                if (
                    not isinstance(source, str)
                    or source != row["parentUuid"]
                    or source not in tools
                    or _result_ids(content) != [tools.pop(source)]
                ):
                    raise ValueError
            elif row["parentUuid"] != parent:
                raise ValueError
            elif kind == "assistant":
                match content:
                    case [{"type": "tool_use", "id": str(call_id)}]:
                        tools[key] = call_id
            else:
                tools.clear()
            seen.add(key)
            parent = key
            yield row


def input_checkpoint(
    path: Path,
    *,
    session_id: str,
    assistant_uuid: str,
    result_ids: tuple[str, ...],
    prompt_uuid: str | None,
) -> str | None:
    """Select the complete input *before* the first Assistant in the retained Tail.

    The SDK emits one Assistant UUID per block. The last confirmed block
    identifies the response, but none of its siblings belong in the summary.
    Only an SDK request boundary can include all Results and queued steering.
    """
    head = boundary = target = None
    results: list[str] = []
    queued: list[str] = []
    direct = False
    try:
        for row in _records(path, session_id):
            kind = row["type"]
            if kind == "api-request":
                valid = (
                    sorted(results) == sorted(result_ids)
                    and direct == (not result_ids)
                    and queued == ([prompt_uuid] if prompt_uuid else [])
                )
                boundary = head if valid else None
                continue
            head = row["uuid"]
            if kind == "assistant":
                if head == assistant_uuid:
                    target = boundary
                results.clear()
                queued.clear()
                direct = False
            else:
                boundary = None
                if kind == "user":
                    ids = _result_ids(row["message"]["content"])
                    if ids:
                        results.extend(ids)
                    else:
                        direct = True
                else:
                    attachment = row["attachment"]
                    if attachment.get("type") == "queued_command":
                        queued.append(attachment.get("source_uuid", ""))
    except OSError, ValueError, RecursionError:
        return None
    return target


def checkpoint(
    path: Path,
    *,
    session_id: str,
    assistant_uuid: str | None = None,
    prompt_uuid: str | None = None,
    result_ids: tuple[str, ...] = (),
) -> str | None:
    """Return the inclusive resume_session_at UUID or fall back to canonical history.

    For a settled step use the final SDK AssistantMessage, even if interrupting
    a parked Tool subsequently produced synthetic Results. For a retry bind the
    request to the exact input handed off by vBot. Never use Claude Code's
    trailing interruption message or a partially generated response.
    """
    if not session_id or not assistant_uuid:
        return None
    if len(set(result_ids)) != len(result_ids):
        return None
    target: str | None = None
    head: str | None = None
    queued: list[str] = []
    results: list[str] | None = None
    try:
        for row in _records(path, session_id):
            kind = row["type"]
            if kind == "api-request":
                # The SDK writes this after all input attachments, even if
                # the connection drops before the first AssistantMessage.
                if result_ids:
                    matched = (
                        results is not None
                        and sorted(results) == sorted(result_ids)
                        and queued == ([prompt_uuid] if prompt_uuid else [])
                    )
                    target = head if matched else None
                continue
            head = row["uuid"]
            if kind == "attachment":
                attachment = row["attachment"]
                if attachment.get("type") == "queued_command":
                    queued.append(attachment.get("source_uuid", ""))
                continue
            if kind == "assistant":
                if head == assistant_uuid and not result_ids:
                    target = head
                # A later turn can reuse the same Tool Call ids. Accept only
                # Results following the Assistant block we actually parked.
                results = [] if head == assistant_uuid else None
                queued.clear()
            elif result_ids and results is not None:
                ids = _result_ids(row["message"]["content"])
                results = None if ids is None else [*results, *ids]
    except OSError, ValueError, RecursionError:
        return None
    return target
