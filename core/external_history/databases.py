"""Snapshot reads of the external SQLite formats; no source migrations or writes."""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.external_history.errors import ExternalHistoryError
from core.external_history.files import (
    _decode_record,
    _lines,
    _opencode_entries,
    _opencode_message_error,
    _require_linear_openclaw,
)
from core.external_history.records import ExternalSession, conversation_entry, timestamp
from core.utils.surrogates import replace_lone_surrogates


@contextmanager
def opened(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        yield connection
    finally:
        connection.close()


def tables(db: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db: sqlite3.Connection, table: str, *, alias: str = "") -> str:
    """Name the source's visible columns, preserving unknown fields in raw provenance."""
    prefix = f'"{alias}".' if alias else ""
    return ", ".join(
        prefix + '"' + row[0].replace('"', '""') + '"'
        for row in db.execute(
            "SELECT name FROM pragma_table_xinfo(?) WHERE hidden != 1 ORDER BY cid", (table,)
        )
    )


def _table(source: str, names: set[str]) -> str:
    choices = {
        "hermes": ("sessions",),
        "opencode": ("session_v2", "session"),
        "openclaw": ("session_windows",),
    }
    for table in choices.get(source, ()):
        if table not in names:
            continue
        if source == "opencode":
            required = (
                {"session_message", "session_part"}
                if table == "session_v2"
                else {"message", "part"}
            )
            if not required <= names:
                break
        return table
    raise _unsupported_schema(source)


def _unsupported_schema(source: str) -> ExternalHistoryError:
    return ExternalHistoryError(
        f"Unsupported {source} database schema. Use a JSON/JSONL conversation export; no "
        f"source was changed."
    )


def _session_updated_at(row: dict[str, Any], fallback: str) -> str:
    # Session metadata can change after the last displayed Message.
    for field in ("time_updated", "ended_at", "updated_at", "started_at", "time_created"):
        if updated := timestamp(row.get(field), ""):
            return updated
    return fallback


def list_database(source: str, path: Path, problems: list[str]) -> list[dict[str, Any]]:
    with opened(path) as db:
        table = _table(source, tables(db))
        # sqlite3's default TEXT decoder would abort iteration for every
        # Session on encountering one non-UTF-8 row in this foreign database.
        db.text_factory = lambda value: value.decode("utf-8", errors="surrogateescape")
        fallback = timestamp(path.stat().st_mtime, "1970-01-01T00:00:00.000000Z")
        result: dict[str, dict[str, Any] | None] = {}
        for item in db.execute(f'SELECT {_columns(db, table)} FROM "{table}"'):
            row = dict(item)
            key = row["session_id" if source == "openclaw" else "id"]
            if not isinstance(key, (str, int)) or key == "":
                problems.append(
                    f"{path.as_posix()}: skipped a Session with an empty or invalid id."
                )
                continue
            identity = str(key)
            if identity in result:
                result[identity] = None
                problems.append(f"{path.as_posix()}: skipped Sessions with a duplicate id.")
                continue
            if any(
                isinstance(value, str) and replace_lone_surrogates(value) != value
                for value in row.values()
            ):
                result[identity] = None
                problems.append(f"{path.as_posix()}: skipped a Session with unreadable metadata.")
                continue
            count = row.get("message_count")
            result[identity] = {
                "source": source,
                "id": identity,
                "path": path.as_posix(),
                "title": str(row.get("title") or row.get("display_name") or identity),
                "cwd": str(row.get("directory") or ""),
                "updated_at": _session_updated_at(row, fallback),
                "entry_count": count if isinstance(count, int) and count >= 0 else None,
                "warnings": [],
            }
        return [item for item in result.values() if item is not None]


def _id_match(column: str, parameter: str = "id") -> str:
    # Look up text and integer keys using the source index, then check the
    # spelling from the listing so "01" cannot select a numeric 1.
    return (
        f"{column} COLLATE BINARY IN (:{parameter}, CAST(:{parameter} AS INTEGER)) "
        f"AND CAST({column} AS TEXT) COLLATE BINARY = :{parameter}"
    )


def _session_row(
    db: sqlite3.Connection, source: str, table: str, session_id: str
) -> sqlite3.Row | None:
    identity = "session_id" if source == "openclaw" else "id"
    matches: list[sqlite3.Row] = db.execute(
        f'SELECT {_columns(db, table)} FROM "{table}" WHERE {_id_match(identity)}',
        {"id": session_id},
    ).fetchmany(2)
    if len(matches) > 1:
        raise ExternalHistoryError(
            f"Session id {session_id!r} is not unique in this {source} database. "
            "Use a JSON or JSONL export of the intended conversation alone."
        )
    if not matches or not session_id or not isinstance(matches[0][identity], (str, int)):
        return None
    return matches[0]


def read_database(source: str, path: Path, session_id: str) -> ExternalSession:
    with opened(path) as db:
        names = tables(db)
        table = _table(source, names)
        found = _session_row(db, source, table, session_id)
        if found is None:
            raise ExternalHistoryError(
                f"Session {session_id!r} was not found in {path.as_posix()}. List sessions "
                f"to select an existing id."
            )
        info = dict(found)
        file_time = timestamp(path.stat().st_mtime, "1970-01-01T00:00:00.000000Z")
        fallback = timestamp(
            info.get("started_at", info.get("time_created")),
            file_time,
        )
        result = ExternalSession(
            source,
            session_id,
            path.as_posix(),
            str(info.get("title") or info.get("display_name") or session_id),
            fallback,
            str(info.get("directory") or ""),
        )
        if source == "hermes":
            for row in _hermes_display_rows(db, info):
                raw = {k: _value(v) for k, v in row.items()}
                if isinstance(raw.get("content"), dict):
                    raise ExternalHistoryError(
                        "Hermes contains binary message content. Export the complete "
                        "conversation with Hermes before importing."
                    )
                if isinstance(raw.get("tool_calls"), str):
                    raw["tool_calls"] = _decode_record(raw["tool_calls"])
                if isinstance(raw.get("content"), str) and raw["content"].lstrip().startswith("["):
                    try:
                        blocks = json.loads(raw["content"])
                        if isinstance(blocks, list) and blocks and all(map(_hermes_block, blocks)):
                            # Only block arrays are protocol data. Literal JSON stays intact.
                            raw["content"] = _decode_record(raw["content"])
                    except json.JSONDecodeError:
                        pass
                result.entries.append(conversation_entry(raw, fallback))
        elif source == "opencode":
            modern = table == "session_v2"
            if info.get("fork_session_id") not in (None, ""):
                raise ExternalHistoryError(
                    "This OpenCode Session inherits history from a fork. "
                    "Export it with OpenCode and import the complete JSON export."
                )
            messages = _opencode_messages(db, session_id, modern=modern)
            _opencode_entries(result, info, messages)
        elif source == "openclaw":
            if "transcript_events" not in names:
                raise ExternalHistoryError(
                    "This OpenClaw database has no readable transcript events. Use a "
                    "transcript export."
                )
            records = []
            # The active path keeps original pre-Compaction entries, but excludes
            # abandoned branches. Never replace missing cold payloads with a summary.
            columns = _columns(db, "transcript_events", alias="event")
            has_active_path = "session_transcript_active_events" in names
            if has_active_path:
                query = (
                    f"SELECT active.active_position, {columns} "
                    "FROM session_transcript_active_events AS active "
                    "LEFT JOIN transcript_events AS event ON "
                    f"{_id_match('event.session_id')} AND active.event_seq = event.seq "
                    f"WHERE {_id_match('active.session_id')} ORDER BY active.active_position"
                )
            else:
                query = (
                    f"SELECT {columns} FROM transcript_events AS event "
                    f"WHERE {_id_match('event.session_id')} ORDER BY event.seq"
                )
            sequences: set[Any] = set()
            last_position = None
            for row in db.execute(query, {"id": session_id}):
                raw = dict(row)
                payload = raw.get("event_json")
                if payload is None and raw.get("event_zstd") is not None:
                    from compression import zstd

                    try:
                        payload = zstd.decompress(raw["event_zstd"]).decode("utf-8")
                    except zstd.ZstdError as exc:
                        raise _damaged_openclaw() from exc
                if payload is None:
                    raise ExternalHistoryError(
                        "Part of this OpenClaw transcript is unavailable. Export "
                        "the complete transcript with OpenClaw, then import that file. "
                        "Nothing was imported."
                    )
                # The ordered path must identify exactly one event per position.
                seq = raw["seq"]
                position = row["active_position"] if has_active_path else seq
                if seq is None or seq in sequences or position is None or position == last_position:
                    raise _damaged_openclaw()
                sequences.add(seq)
                last_position = position
                records.append(_decode_record(payload))
            if not has_active_path:
                _require_linear_openclaw(records)
            _lines(result, records)
        if not result.entries:
            raise ExternalHistoryError(
                "The selected source has no readable conversation entries. Nothing was imported."
            )
        result.updated_at = _session_updated_at(info, file_time)
        return result


def _damaged_openclaw() -> ExternalHistoryError:
    return ExternalHistoryError(
        "Part of this OpenClaw transcript is damaged. Export the complete transcript with OpenClaw."
    )


def _opencode_record(row: sqlite3.Row) -> dict[str, Any]:
    """Keep native columns separate from identically named JSON fields."""
    record = {k: _value(v) for k, v in dict(row).items() if k.lower() != "data"}
    record["data"] = _decode_record(row["data"])
    return record


def _opencode_messages(
    db: sqlite3.Connection, session_id: str, *, modern: bool
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    message_table = "session_message" if modern else "message"
    part_table = "session_part" if modern else "part"
    order = "seq" if modern else "time_created, id"
    part_order = "ordinal" if modern else "id"
    scoped = db.execute(
        "SELECT 1 FROM pragma_table_xinfo(?) WHERE name = 'session_id' COLLATE NOCASE",
        (part_table,),
    ).fetchone()
    scope = f" AND (session_id IS NULL OR {_id_match('session_id', 'session')})" if scoped else ""
    part_query = (
        f'SELECT {_columns(db, part_table)} FROM "{part_table}" '
        f"WHERE {_id_match('message_id')}{scope} ORDER BY {part_order}"
    )

    seen: set[str] = set()
    matched_parts = 0
    previous_seq = None
    for row in db.execute(
        f'SELECT {_columns(db, message_table)} FROM "{message_table}" '
        f"WHERE {_id_match('session_id')} ORDER BY {order}",
        {"id": session_id},
    ):
        if modern:
            seq = row["seq"]
            if not isinstance(seq, int) or seq == previous_seq:
                raise ExternalHistoryError(
                    f"Nothing was imported. OpenCode Session {session_id!r} lacks a unique "
                    "integer position for each message. Use a complete export of the "
                    "selected conversation."
                )
            previous_seq = seq
        record = _opencode_record(row)
        data = record["data"].copy()
        message_id = row["id"]
        if (
            not isinstance(message_id, (str, int))
            or message_id == ""
            or str(message_id) in seen
            or str(data.get("id", message_id)) != str(message_id)
        ):
            raise _opencode_message_error()
        seen.add(str(message_id))
        keys = {"id": str(message_id), "session": session_id}
        raw_parts = []
        unscoped = False
        previous_ordinal = None
        for part in db.execute(part_query, keys):
            if modern:
                ordinal = part["ordinal"]
                if not isinstance(ordinal, int) or ordinal == previous_ordinal:
                    raise ExternalHistoryError(
                        f"Nothing was imported. OpenCode Session {session_id!r}, "
                        f"message {message_id!r} lacks a unique integer position for each "
                        "part. Use a complete export of the selected conversation."
                    )
                previous_ordinal = ordinal
            if not scoped or part["session_id"] is None:
                unscoped = True
            else:
                matched_parts += 1
            raw_parts.append(_opencode_record(part))
        # A part without a Session key requires a globally unique Message id.
        if (
            unscoped
            and db.execute(
                f'SELECT 1 FROM "{message_table}" WHERE {_id_match("id")} LIMIT 1 OFFSET 1',
                keys,
            ).fetchone()
        ):
            raise _opencode_message_error()
        data.setdefault("id", message_id)
        data.setdefault("time", {"created": row["time_created"]})
        raw = {"message": record, "parts": raw_parts}
        parts = [part["data"] for part in raw_parts]
        if modern:
            data.setdefault("type", row["type"])
            if parts:
                data["content"] = parts
            yield data, raw
        else:
            yield {"info": data, "parts": parts}, raw

    # A part explicitly owned by the selected Session can outlive its
    # Message. Per-Message reads alone would silently omit that content.
    if scoped:
        (expected_parts,) = db.execute(
            f'SELECT COUNT(*) FROM "{part_table}" WHERE {_id_match("session_id")}',
            {"id": session_id},
        ).fetchone()
        if matched_parts != expected_parts:
            raise _opencode_message_error()


def _hermes_block(value: Any) -> bool:
    """Distinguish serialized content blocks from literal JSON in a conversation."""
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    if not isinstance(kind, str) or not kind:
        return False
    if kind in {"text", "input_text", "output_text"}:
        return isinstance(value.get("text"), str)
    if kind in {"thinking", "reasoning"}:
        return isinstance(value.get("thinking", value.get("text")), str)
    return kind in {
        "image",
        "input_image",
        "image_url",
        "audio",
        "input_audio",
        "file",
        "tool_use",
        "toolCall",
        "tool_result",
        "toolResult",
    }


def _value(value: Any) -> Any:
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeError:
            return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    return value


def _hermes_display_rows(db: sqlite3.Connection, info: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the selected display generation, never resurrect a reset or withdrawn turn."""
    parent_id = info.get("parent_session_id")
    config = info.get("model_config") or {}
    if isinstance(config, str):
        config = _decode_record(config)
    explicit_child = info.get("source") == "tool" or (
        isinstance(config, dict)
        and parent_id
        in [config.get(key) for key in ("_branched_from", "_delegate_from", "_reset_from")]
    )
    if parent_id not in (None, "") and not explicit_child:
        parent = _session_row(db, "hermes", "sessions", str(parent_id))
        # Cross-segment compression also has copied tails, summary carriers and
        # withdrawal identities. A raw parent walk cannot reconstruct that display.
        if (
            parent is None
            or "end_reason" not in dict(parent)
            or parent["end_reason"] == "compression"
        ):
            raise ExternalHistoryError(
                "This Hermes Session has inherited compression history that needs a complete "
                "Hermes conversation export. Import that JSON export; nothing was imported."
            )
    rows = [
        dict(row)
        for row in db.execute(
            f"SELECT {_columns(db, 'messages')} FROM messages "
            f"WHERE {_id_match('session_id')} ORDER BY id",
            {"id": str(info["id"])},
        )
    ]
    visible = []
    for row in rows:
        if not row.get("active", 1) and not row.get("compacted", 0):
            continue
        metadata = row.get("display_metadata") or {}
        if isinstance(metadata, str):
            metadata = _decode_record(metadata)
        if isinstance(metadata, dict) and metadata.get("model_only"):
            continue
        visible.append(row)
    if not visible:
        return []
    if any(row.get("compacted") for row in visible) and any(
        row.get("display_order") is None for row in visible
    ):
        raise ExternalHistoryError(
            "Hermes compacted history has no complete display order. Export the complete "
            "conversation with Hermes and import that JSON file."
        )
    if all(row.get("display_order") is not None for row in visible):
        # Hermes displays the original archived Tool Result instead of its later
        # shortened copy. The same-slot live generation still wins.
        first_tool_slot: dict[tuple[Any, Any], int] = {}
        for row in visible:
            if row.get("role") == "tool" and row.get("message_uid") and not row.get("active", 1):
                key = (row["message_uid"], row.get("timestamp"))
                first_tool_slot[key] = min(
                    first_tool_slot.get(key, row["display_order"]), row["display_order"]
                )
        slots: dict[int, dict[str, Any]] = {}
        for row in visible:
            slot = row["display_order"]
            if (
                row.get("role") == "tool"
                and first_tool_slot.get((row.get("message_uid"), row.get("timestamp")), slot) < slot
            ):
                continue
            previous = slots.get(slot)
            if previous is None or (row.get("active", 1), row["id"]) > (
                previous.get("active", 1),
                previous["id"],
            ):
                slots[slot] = row
        return [slots[slot] for slot in sorted(slots)]
    return visible
