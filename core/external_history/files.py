"""Read source transcripts; source-specific protocol data never becomes vBot control data."""

from __future__ import annotations

import hashlib
import io
import json
import os
from collections.abc import Iterable
from itertools import chain
from pathlib import Path
from typing import Any

from core.external_history.errors import ExternalHistoryError
from core.external_history.records import (
    ExternalEntry,
    ExternalSession,
    _message_parts,
    conversation_entry,
    text,
    timestamp,
)
from core.utils.json_text import DuplicateJsonFieldError, checked_json_object
from core.utils.surrogates import replace_lone_surrogates

MAX_SOURCE_BYTES = 256 * 1024 * 1024


def read_source_bytes(path: Path, *, size_error: str) -> bytes:
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > MAX_SOURCE_BYTES:
            raise ExternalHistoryError(size_error)
        # A buffered read can allocate the entire requested size up front.
        # Probe one byte past the reported end in case the source grew.
        content = stream.read(size + 1)
        if size < len(content) <= MAX_SOURCE_BYTES:
            content += stream.read(MAX_SOURCE_BYTES + 1 - len(content))
    if len(content) > MAX_SOURCE_BYTES:
        raise ExternalHistoryError(size_error)
    return content


def _decode_record(payload: str | bytes, *, location: str = "") -> Any:
    """Detect conflicts before either preview or import loses source fields."""
    try:
        return json.loads(payload, object_pairs_hook=checked_json_object)
    except DuplicateJsonFieldError as exc:
        where = f" at {location}" if location else ""
        raise ExternalHistoryError(
            f"Nothing was imported. JSON field {exc.key!r} has conflicting values{where}. "
            "Use a complete export with one value per field."
        ) from None


def read_records(path: Path) -> Any:
    content = read_source_bytes(
        path,
        size_error=f"Source exceeds 256 MiB: {path.as_posix()}. Export a smaller conversation.",
    )
    try:
        with io.TextIOWrapper(io.BytesIO(content), encoding="utf-8-sig") as stream:
            if path.suffix.lower() == ".jsonl":
                records = []
                for number, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    try:
                        record = _decode_record(line, location=f"{path.as_posix()}:{number}")
                    except json.JSONDecodeError as exc:
                        raise ExternalHistoryError(
                            f"Invalid JSON at {path.as_posix()}:{number}. Nothing was imported. "
                            "Wait for the source writer to finish or use a completed export."
                        ) from exc
                    if not isinstance(record, dict):
                        raise ExternalHistoryError(
                            f"Expected an object at {path.as_posix()}:{number}."
                        )
                    records.append(record)
                return records
            return _decode_record(stream.read(), location=path.as_posix())
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ExternalHistoryError(
            f"Cannot decode {path.as_posix()} as a UTF-8 transcript: {exc}."
        ) from exc


def _working_directory(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ExternalHistoryError(
            "The transcript's working directory must be a string or null. Nothing was imported."
        )
    return value


def read_session(source: str, path: Path) -> ExternalSession:
    data = read_records(path)
    modified = timestamp(path.stat().st_mtime, "1970-01-01T00:00:00.000000Z")
    result = ExternalSession(source, path.stem, path.as_posix(), "", modified)
    if source == "opencode":
        _opencode(result, data)
    elif isinstance(data, list):
        if source == "openclaw":
            _require_linear_openclaw(data)
        elif source == "claude-code":
            _require_linear_claude(data)
        _lines(result, data)
    elif isinstance(data, dict) and isinstance(data.get("messages"), list):
        info = data.get("session", data)
        if source == "openclaw":
            _require_linear_openclaw(chain(({**info, "type": "session"},), data["messages"]))
        elif source == "claude-code":
            _require_linear_claude(data["messages"])
        declared_id = _session_fields(None, data, info)
        # OpenClaw can also carry an internal row id alongside the public id.
        if source != "openclaw" or declared_id is None:
            declared_id = _session_id(declared_id, info.get("id"))
        result.title = str(info.get("title") or "")
        result.cwd = _working_directory(info.get("cwd"))
        for item in data["messages"]:
            if not isinstance(item, dict):
                raise ExternalHistoryError("The transcript contains a non-object message.")
            declared_id = _message_session_id(declared_id, item)
            result.entries.append(conversation_entry(item, modified))
        result.id = declared_id or result.id
    else:
        raise ExternalHistoryError(
            f"Unrecognized {source} transcript at {path.as_posix()}. Use that "
            f"application's conversation export."
        )
    if replace_lone_surrogates(result.id) != result.id:
        raise ExternalHistoryError("The transcript contains an invalid Unicode Session id.")
    result.title = replace_lone_surrogates(result.title)
    result.cwd = replace_lone_surrogates(result.cwd)
    if not result.entries:
        raise ExternalHistoryError(
            f"No conversation entries found in {path.as_posix()}. Nothing was imported."
        )
    if not result.title:
        first = next(
            (e.content for e in result.entries if e.role == "user" and e.kind == "message"),
            result.id,
        )
        result.title = " ".join(first.split())[:160] or result.id
    result.updated_at = result.entries[-1].timestamp
    return result


def _require_linear_openclaw(records: Iterable[dict[str, Any]]) -> None:
    """A branched append-only log is not itself the selected conversation."""
    previous: str | None = None
    seen: set[str] = set()
    for row in records:
        if not isinstance(row, dict):
            raise ExternalHistoryError("The transcript contains a non-object message.")
        kind = row.get("type")
        if kind == "session":
            ambiguous = bool(row.get("inheritedThrough"))
        else:
            ambiguous = (
                kind in {"leaf", "reset", "branch_summary"}
                or row.get("appendMode") == "side"
                or "targetId" in row
                and kind != "label"
            )
            if "parentId" in row:
                identity = row.get("id")
                ambiguous = ambiguous or (
                    not isinstance(identity, str) or identity in seen or row["parentId"] != previous
                )
                if isinstance(identity, str):
                    seen.add(identity)
                    previous = identity
        if ambiguous:
            raise ExternalHistoryError(
                "This OpenClaw log contains branch navigation or inherited paths. "
                "Use a complete export of the selected conversation, or read its "
                "SQLite database with the active-path index. Nothing was imported."
            )


def _require_linear_claude(records: list[dict[str, Any]]) -> None:
    """Never choose a Claude branch by file order. Plain exports lack UUID links."""
    parents: set[str | None] = {None}
    seen: set[str] = set()
    calls: dict[str, set[str]] = {}
    for row in records:
        if not isinstance(row, dict):
            raise ExternalHistoryError("The transcript contains a non-object message.")
        if "uuid" not in row and "parentUuid" not in row:
            continue
        identity = row.get("uuid")
        parent = row.get("parentUuid")
        message = row.get("message", row)
        kind = row.get("type")
        if kind in (None, "message") and isinstance(message, dict):
            kind = message.get("role")
        if kind == "system" and row.get("subtype") == "compact_boundary" and parent is None:
            parent = row.get("logicalParentUuid")
        if kind not in {"user", "assistant"} and not (kind == "system" and row.get("content")):
            # Attachments and progress can bridge two Messages or be skipped by the next link.
            if isinstance(identity, str) and identity not in seen and parent in parents:
                seen.add(identity)
                parents.add(identity)
            continue
        # Parallel Tool Results point to their own Assistant Tool blocks, not
        # necessarily to the previous row. Accept only a matching pending call.
        content = message.get("content") if isinstance(message, dict) else None
        parallel_result = False
        match kind, content:
            case "user", [{"type": "tool_result", "tool_use_id": str(call_id)}]:
                if (
                    isinstance(parent, str)
                    and parent == row.get("sourceToolAssistantUUID")
                    and (pending := calls.get(parent))
                    and call_id in pending
                ):
                    pending.remove(call_id)
                    parallel_result = True
        if (
            not isinstance(identity, str)
            or not identity
            or identity in seen
            or ("parentUuid" in row and parent not in parents and not parallel_result)
        ):
            raise ExternalHistoryError(
                "This Claude Code transcript does not identify a single conversation path. "
                "Use a complete export of the selected conversation. Nothing was imported."
            )
        seen.add(identity)
        parents = {identity}
        if kind == "assistant" and isinstance(content, list):
            # One Assistant Message can interleave text and several calls.
            # Repeated ids cannot establish an unambiguous parallel link.
            ids = [
                block["id"]
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "tool_use"
                and isinstance(block.get("id"), str)
                and block["id"]
            ]
            if ids and len(set(ids)) == len(ids):
                calls[identity] = set(ids)
                continue
        if not parallel_result:
            calls.clear()


def _session_id(declared: str | None, *identities: Any) -> str | None:
    """Use the filename only when the export never identifies its Session."""
    for identity in identities:
        if identity is None:
            continue
        if isinstance(identity, bool) or not isinstance(identity, (str, int)) or identity == "":
            raise ExternalHistoryError(
                "The transcript contains an invalid Session id. Use a complete export "
                "of the selected conversation. Nothing was imported."
            )
        selected = str(identity)
        if declared is not None and declared != selected:
            raise ExternalHistoryError(
                "The transcript contains multiple Session ids. Use a complete export "
                "of the selected conversation. Nothing was imported."
            )
        declared = selected
    return declared


def _session_fields(declared: str | None, *rows: dict[str, Any]) -> str | None:
    """Read explicit Session keys from the selected envelopes, never Tool content."""
    for row in rows:
        declared = _session_id(
            declared, row.get("session_id"), row.get("sessionId"), row.get("sessionID")
        )
    return declared


def _message_session_id(declared: str | None, row: dict[str, Any]) -> str | None:
    message = row.get("message")
    if isinstance(message, dict):
        return _session_fields(declared, row, message)
    return _session_fields(declared, row)


def _lines(result: ExternalSession, records: list[dict[str, Any]]) -> None:
    declared_id: str | None = None
    pending_message: ExternalEntry | None = None

    for row in records:
        kind = row.get("type")
        if result.source == "codex":
            payload = row.get("payload")
            if not isinstance(payload, dict):
                pending_message = None
                if kind in {"session_meta", "response_item", "compacted"}:
                    raise ExternalHistoryError("The transcript contains a non-object message.")
                continue
            # Turn markers and intervening activity separate even identical
            # messages. Only usage updates are transparent to mirror matching.
            if kind == "event_msg" and payload.get("type") == "token_count":
                continue
            previous, pending_message = pending_message, None
            if kind == "session_meta":
                declared_id = _session_id(
                    _session_fields(declared_id, row, payload), payload.get("id")
                )
                result.cwd = _working_directory(payload.get("cwd"))
            elif kind == "response_item":
                declared_id = _session_fields(declared_id, row)
                item_kind = payload.get("type")
                if not isinstance(item_kind, str) or not item_kind:
                    raise ExternalHistoryError("The transcript contains an invalid response item.")
                when = timestamp(row.get("timestamp"), result.updated_at)
                if item_kind == "message":
                    # conversation_entry also accepts a nested message envelope.
                    declared_id = _message_session_id(declared_id, payload)
                    entry = conversation_entry({**payload, "timestamp": when}, when)
                    pending_message = ExternalEntry(
                        entry.role, entry.content, when, row, entry.kind, entry.parts
                    )
                elif item_kind in {
                    "function_call",
                    "custom_tool_call",
                    "function_call_output",
                    "custom_tool_call_output",
                    "web_search_call",
                    "computer_call",
                    "local_shell_call",
                }:
                    result.entries.append(
                        ExternalEntry("tool", text(payload), when, row, "tool_activity")
                    )
                elif item_kind == "reasoning":
                    readable = payload.get("summary") or payload.get("content")
                    if readable:
                        result.entries.append(
                            ExternalEntry("assistant", text(readable), when, row, "reasoning")
                        )
                else:
                    result.entries.append(
                        ExternalEntry("assistant", text(payload), when, row, "source_record")
                    )
            elif kind == "compacted":
                declared_id = _session_fields(declared_id, row, payload)
                result.entries.append(
                    ExternalEntry(
                        "assistant",
                        text(payload.get("message", payload)),
                        timestamp(row.get("timestamp"), result.updated_at),
                        row,
                        "compaction",
                    )
                )
            elif kind == "event_msg" and payload.get("type") in {"user_message", "agent_message"}:
                declared_id = _session_fields(declared_id, row, payload)
                role = "user" if payload["type"] == "user_message" else "assistant"
                when = timestamp(row.get("timestamp"), result.updated_at)
                message = text(payload.get("message"))
                if role == "user" and (images := payload.get("images")):
                    if not isinstance(images, list) or not all(isinstance(i, str) for i in images):
                        raise ExternalHistoryError(
                            "The Codex message contains invalid image references."
                        )
                    # Data URLs belong in provenance, not in the conversation. Keep
                    # distinct references identifiable even when the order changes.
                    parts = [(role, "message", message)] if message else []
                    for image in images:
                        ref = hashlib.sha256(image.encode("utf-8", "surrogatepass")).hexdigest()[
                            :16
                        ]
                        parts.append((role, "source_record", f"Source image: {ref}"))
                    pending_message = ExternalEntry(
                        role,
                        message,
                        when,
                        row,
                        parts=tuple(parts),
                        preview="\n\n".join(value for _, _, value in parts),
                    )
                else:
                    pending_message = ExternalEntry(role, message, when, row)
            if pending_message is not None:
                if previous is not None and _codex_mirror(previous, pending_message):
                    if kind == "response_item":
                        result.entries[-1] = pending_message
                    pending_message = None
                else:
                    result.entries.append(pending_message)
            continue
        if result.source == "claude-code":
            declared_id = _message_session_id(declared_id, row)
            if cwd := _working_directory(row.get("cwd")):
                result.cwd = cwd
            if kind == "custom-title":
                result.title = str(row.get("customTitle") or "")
            if kind in {"user", "assistant"} and not isinstance(row.get("message"), dict):
                raise ExternalHistoryError("The transcript contains a non-object message.")
            if kind in {"user", "assistant"} or kind == "system" and row.get("content"):
                result.entries.append(conversation_entry(row, result.updated_at))
            continue
        if result.source == "openclaw":
            if kind == "session":
                public_id = _session_fields(None, row)
                declared_id = _session_id(declared_id, public_id or row.get("id"))
                result.cwd = _working_directory(row.get("cwd"))
            elif kind == "message":
                declared_id = _message_session_id(declared_id, row)
                if not isinstance(row.get("message"), dict):
                    raise ExternalHistoryError("The transcript contains a non-object message.")
                result.entries.append(conversation_entry(row, result.updated_at))
            elif kind in {"compaction", "branch_summary", "custom_message"}:
                declared_id = _session_fields(declared_id, row)
                result.entries.append(
                    ExternalEntry(
                        "assistant",
                        text(row.get("summary", row.get("content", row))),
                        timestamp(row.get("timestamp"), result.updated_at),
                        row,
                        str(kind),
                    )
                )
            continue
        if "role" in row or isinstance(row.get("message"), dict):
            declared_id = _message_session_id(declared_id, row)
            result.entries.append(conversation_entry(row, result.updated_at))
    result.id = declared_id or result.id


def _codex_mirror(first: ExternalEntry, second: ExternalEntry) -> bool:
    """A response item and message event can describe the same utterance in either order."""
    if (
        first.raw["type"] == second.raw["type"]
        or first.kind != "message"
        or second.kind != "message"
        or first.role != second.role
    ):
        return False
    for key in ("turn_id", "phase"):
        values = [
            row[key]
            for entry in (first, second)
            for row in (entry.raw, entry.raw["payload"])
            if row.get(key) is not None
        ]
        if any(value != values[0] for value in values[1:]):
            return False
    event, response = (first, second) if first.raw["type"] == "event_msg" else (second, first)
    # The event keeps its text and images separate. The response item retains
    # both in source order, with any image serialized in the preview.
    if images := event.raw["payload"].get("images"):
        blocks = response.raw["payload"].get("content")
        if not isinstance(blocks, list) or images != [
            block.get("image_url")
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "input_image"
        ]:
            return False
    authored = response.content
    if response.parts:
        authored = "\n\n".join(value for _, kind, value in response.parts if kind == "message")
    return authored == event.content


def _opencode_message_error() -> ExternalHistoryError:
    return ExternalHistoryError(
        "An OpenCode message cannot be matched to its parts. Use a complete export "
        "of the selected conversation. Nothing was imported."
    )


def _opencode(result: ExternalSession, data: Any) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ExternalHistoryError(
            "OpenCode imports require its JSON session export (info and messages)."
        )
    info = data.get("info", {})
    _opencode_entries(
        result, info, ((row, row) for row in data["messages"]), _session_fields(None, data, info)
    )


def _opencode_entries(
    result: ExternalSession,
    info: dict[str, Any],
    messages: Iterable[tuple[dict[str, Any], dict[str, Any]]],
    declared_id: str | None = None,
) -> None:
    """Read the conversation projection and keep the original record for provenance."""
    declared_id = _session_id(declared_id, info.get("id"))
    result.title = str(info.get("title") or result.title)
    result.cwd = _working_directory(info.get("directory"))
    for row, raw in messages:
        if not isinstance(row, dict):
            raise ExternalHistoryError(
                "OpenCode export contains a non-object message. Nothing was imported."
            )
        # v1 exports wrap info/parts; v2 exports typed messages with content.
        message = row.get("info", row)
        declared_id = _session_fields(declared_id, row, message)
        message_id = message.get("id")
        role = str(message.get("role", message.get("type", "assistant")))
        parts = row.get("parts", message.get("content", []))
        fragments: list[str] = []
        part_kinds: list[str] = []
        if "text" in message:
            fragments.append(text(message["text"]))
            part_kinds.append("message" if isinstance(message["text"], str) else "source_record")
        kind = "message"
        for part in parts if isinstance(parts, list) else [parts]:
            if isinstance(part, dict):
                declared_id = _session_fields(declared_id, part)
                for owner in (part.get("messageID"), part.get("message_id")):
                    if owner is None:
                        continue
                    if message_id is not None and str(message_id) != str(owner):
                        raise _opencode_message_error()
                    message_id = owner
            part_kind = "message"
            if isinstance(part, dict) and part.get("type") in {"text", "reasoning"}:
                if part.get("type") == "reasoning":
                    part_kind = "reasoning"
                elif part.get("synthetic") or not isinstance(part.get("text"), str):
                    part_kind = "source_record"
                fragments.append(text(part.get("text")))
            else:
                fragments.append(text(part))
                if isinstance(part, dict) and part.get("type") == "tool":
                    kind = "tool_activity"
                    part_kind = "tool_activity"
                elif not isinstance(part, str):
                    part_kind = "source_record"
            part_kinds.append(part_kind)
        if role not in {"user", "assistant"}:
            kind = "context"
            if not fragments:
                fragments.append(text(message))
        if message.get("files"):
            fragments.append("Source attachments: " + text(message["files"]))
            part_kinds.append("source_record")
        when = timestamp((message.get("time") or {}).get("created"), result.updated_at)
        result.entries.append(
            ExternalEntry(
                role,
                "\n\n".join(fragments),
                when,
                raw,
                kind,
                _message_parts(role, kind, part_kinds, fragments),
            )
        )
    result.id = declared_id or result.id
