"""Canonical Session history stores fewer bytes without changing its messages."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from core.chat import ChatMessage
from core.chat.content_blocks import FileBlock, MediaBlock
from core.chat.messages import ToolCall, ToolCallRejection
from core.database import DatabaseFormatError, open_database
from core.sessions import (
    IMPORT_REMINDER_PREFIX,
    ChatSessionManager,
    RunHistoryPrefix,
    ToolResultFacts,
    ToolResultPayload,
    _store_codec,
    _store_history,
)
from core.sessions import _store_compression as compression
from core.sessions._store_attachments import snapshot_references
from core.sessions._store_compression import (
    CompressionCursor,
    compress_legacy_batch,
    decode_payload,
    pack_payload,
    register_session_text,
    session_payload_sql_errors,
)
from core.sessions._store_schema import session_database_spec
from core.sessions.errors import SessionStoreCorruptError

_LARGE = "Wiederholbarer Text für ein Tool 🚀\n" * 1400
_MIGRATION = "sessions.0029_zstd_payloads"


@pytest.mark.asyncio
async def test_compressed_payloads_keep_history_and_materialized_forks_exact(
    manager: ChatSessionManager,
) -> None:
    session = manager.create("coder")
    assistant = ChatMessage.assistant(
        model="fixture",
        content="Answer",
        reasoning=_LARGE,
        reasoning_summary=[_LARGE],
        reasoning_meta={"summary": _LARGE, "blocks": [{"text": _LARGE}, {"text": _LARGE + "!"}]},
        tool_calls=[
            ToolCall(
                "call_a",
                "read",
                {"body": _LARGE},
                rejection=ToolCallRejection("denied", _LARGE, "fingerprint"),
            )
        ],
    )
    tool = ChatMessage.tool(
        tool_call_id="call_a",
        name="read",
        content=_LARGE,
        timing={
            "started_at": "2026-08-31T12:00:00.000000Z",
            "completed_at": "2026-08-31T12:00:00.003000Z",
            "duration_ms": 3,
            "label": _LARGE,
        },
        tool_display={"summary": _LARGE},
        tool_media=[
            {"attachment_id": "att_sample123", "filename": _LARGE, "media_type": "image/png"}
        ],
    )
    session.append(assistant)
    session.assistant_message_id = assistant.id
    session.append_many(
        [tool],
        tool_results={
            "call_a": ToolResultFacts(
                "failed",
                ok=False,
                payloads=(ToolResultPayload("res_a", "fixture", '{"field":"value"}'),),
            )
        },
    )
    assert session.load() == [assistant, tool]
    history = await session.load_run_history_async()
    assert history.messages == [assistant, tool]
    assert history.cursor.last_message_id == tool.id
    inspection = manager.inspection_page(session.address)
    assert inspection["entries"][-1]["arguments"].startswith('{"body":"Wiederholbarer Text')
    with closing(sqlite3.connect(manager._store.path)) as connection:
        assert (
            connection.execute(
                "SELECT content, length(content_zstd) FROM entry_text "
                "WHERE content_zstd IS NOT NULL"
            ).fetchone()[0]
            is None
        )
        assert connection.execute(
            "SELECT reasoning IS NULL, summary_json IS NULL, meta_json IS NULL, "
            "reasoning_zstd IS NOT NULL, summary_json_zstd IS NOT NULL, meta_json_zstd IS NOT NULL "
            "FROM assistant_reasoning"
        ).fetchone() == (1, 1, 1, 1, 1, 1)
        assert connection.execute(
            "SELECT arguments_json, rejection_message, display_json, "
            "timing_extra_json, media_json, "
            "arguments_json_zstd IS NOT NULL, rejection_message_zstd IS NOT NULL, "
            "display_json_zstd IS NOT NULL, timing_extra_json_zstd IS NOT NULL, "
            "media_json_zstd IS NOT NULL FROM tool_call_payloads"
        ).fetchone() == ("{}", None, None, None, None, 1, 1, 1, 1, 1)
        stored_json, ciphertext = connection.execute(
            "SELECT payload_json, sealed_payload FROM tool_result_payloads"
        ).fetchone()
        assert stored_json == "null" and ciphertext.startswith("sealed:1:")
        connection.execute("BEGIN")
        connection.execute("DROP TABLE session_attachment_refs")
        assert snapshot_references(connection) == {"att_sample123"}
        connection.rollback()
    fork = manager.get((await manager.fork(session.address)).address)
    manager.delete(session.address)
    assert fork.load_active() == [assistant, tool]


@pytest.mark.asyncio
async def test_run_history_keeps_only_context_and_prefix_facts_across_forks(
    manager: ChatSessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = manager.create("coder")
    original = ChatMessage.user("Original")
    imported = replace(ChatMessage.user("old"), external_history={"source": "external"})
    image = MediaBlock("media", "att_original", "one.png", "image/png", image_reference=2**64 + 7)
    project = ChatMessage.assistant(
        model="model",
        content=None,
        reasoning=_LARGE,
        tool_calls=[ToolCall("project", "project", {}), ToolCall("invalid", "project", {})],
    )
    session.append_many(
        [
            original,
            imported,
            ChatMessage.note(IMPORT_REMINDER_PREFIX + "seen"),
            ChatMessage.user([image, FileBlock("file", "att_file", "two.png", "image/png")]),
            project,
        ]
    )
    session.assistant_message_id = project.id
    loaded = {"status": "loaded", "project_id": "shop", "context": _LARGE}
    window = ChatMessage.assistant(
        model="model",
        content="old answer",
        usage={"input_tokens": 8, "context_usage": {"context_window": 1234}},
    )
    carrier = ChatMessage.assistant(
        model="model", content=None, tool_calls=[ToolCall("read", "read", {})]
    )
    session.append_many(
        [
            ChatMessage.tool(
                tool_call_id="project",
                name="project",
                content=json.dumps({"ok": True, "data": loaded}),
            ),
            ChatMessage.tool(tool_call_id="invalid", name="project", content='{"ok":false}'),
            window,
            ChatMessage.note("elided"),
            carrier,
        ]
    )
    session.assistant_message_id = carrier.id
    result = ChatMessage.tool(tool_call_id="read", name="read", content="pending")
    first = ChatMessage.compaction_checkpoint(
        summary="old",
        projection=[],
        compacted_token_count=42,
        context_tokens_before=100,
        context_tokens_after=15,
    )
    newer = replace(ChatMessage.user([image]), external_history={"source": "retained"})
    latest = replace(first, id="second")
    session.append_many([result, first, newer, latest])
    fork = manager.get((await manager.fork(session.address)).address)
    session.apply_edit(original.id, [ChatMessage.user("Replaced")])
    tail = ChatMessage.note("after fork")
    fork.append(tail)

    def decode_project(text: str | None, frame: bytes | None) -> str | None:
        # The Session read scope must end before decompressing omitted Tool Results.
        assert compression._SQL_READ.get() is None
        return decode_payload(text, frame)

    monkeypatch.setattr(_store_history, "decode_payload", decode_project)
    history = await fork.load_run_history_async()
    assert history.messages == [window, carrier, result, newer, latest, tail]
    assert history.prefix == RunHistoryPrefix(
        checkpoints=1,
        image_count=1,
        highest_image_reference=2**64 + 7,
        project_id="shop",
        import_sources=frozenset({"external"}),
        transition_seen=True,
    )
    assert history.usage["input_tokens"] == 0
    complete = await fork.load_run_history_async(full=True)
    assert complete.cursor == history.cursor
    assert complete.messages == fork.load_active()
    assert complete.prefix == RunHistoryPrefix()
    assert [complete.messages[i] for i in history.sequences] == history.messages
    manager.delete(session.address)
    detached = await fork.load_run_history_async()
    assert detached.messages == history.messages
    assert detached.prefix == history.prefix
    # Without a post-Compaction size, Usage still needs the preceding anchor
    # and every subsequent entry, even the Note before this new checkpoint.
    unsized = ChatMessage.compaction_checkpoint(
        summary="old format", projection=[], compacted_token_count=40
    )
    fork.append(unsized)
    assert (await fork.load_run_history_async()).messages == [*history.messages, unsized]


@pytest.mark.asyncio
@pytest.mark.parametrize("ordinary", [True, False])
async def test_run_history_omits_programmatic_output_but_keeps_project_order(
    manager: ChatSessionManager,
    ordinary: bool,
) -> None:
    session = manager.create("coder")
    before = [ChatMessage.assistant(model="model", content="answer")] if ordinary else []
    child = replace(
        ChatMessage.assistant(
            model="model",
            content=None,
            tool_calls=[ToolCall("read", "read", {}), ToolCall("load", "project", {})],
        ),
        programmatic=True,
        parent_tool_call_id="outer",
    )
    session.append_many([*before, ChatMessage.user("old"), child])
    session.assistant_message_id = child.id
    output = replace(
        ChatMessage.tool(tool_call_id="read", name="read", content=_LARGE),
        programmatic=True,
        parent_tool_call_id="outer",
    )
    project = replace(
        output,
        tool_call_id="load",
        name="project",
        content='{"ok":true,"data":{"status":"loaded","project_id":"shop"}}',
    )
    fresh = ChatMessage.user("new")
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="after", projection=[], compacted_token_count=2
    )
    session.append_many([output, project, fresh, checkpoint])
    history = await session.load_run_history_async()
    assert history.messages == [*before, child, *([project] if ordinary else []), fresh, checkpoint]
    assert history.prefix.project_id == (None if ordinary else "shop")


@pytest.mark.usefixtures("current_format_data_directory")
def test_legacy_rows_are_readable_and_offline_conversion_is_bounded_and_repeatable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "sessions.db"
    with (
        monkeypatch.context() as patched,
        closing(ChatSessionManager(tmp_path, maintain_search=False)) as manager,
    ):
        patched.setattr(_store_codec, "pack_payload", lambda text, **_kw: (text, None))
        session = manager.create("coder")
        assistant = ChatMessage.assistant(model="fixture", content="Answer", reasoning=_LARGE)
        session.append(assistant)
        session.append(ChatMessage.assistant(model="fixture", content="Follow-up", reasoning=""))
        address = session.address
    with closing(sqlite3.connect(database)) as connection:
        for (trigger,) in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'trigger' AND tbl_name = 'entry_text'"
        ).fetchall():
            connection.execute(f'DROP TRIGGER "{trigger}"')
        for table, columns in (
            ("entry_text", ("content",)),
            ("assistant_reasoning", ("reasoning", "summary_json", "meta_json")),
            (
                "tool_call_payloads",
                (
                    "arguments_json",
                    "rejection_message",
                    "display_json",
                    "timing_extra_json",
                    "media_json",
                ),
            ),
        ):
            for column in columns:
                connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}_zstd")
        connection.execute(
            "DELETE FROM kernel_migrations WHERE name IN (?, ?)",
            (_MIGRATION, "sessions.0030_external_search_index"),
        )
        connection.commit()
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as manager:
        before = manager.get(address).load()
        assert before[0] == assistant and before[1].reasoning == ""
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute(
                "SELECT reasoning, reasoning_zstd FROM assistant_reasoning ORDER BY entry_key"
            ).fetchall() == [(_LARGE, None), ("", None)]

    def convert() -> int:
        with closing(sqlite3.connect(database)) as connection:
            cursor: CompressionCursor | None = None
            total = 0
            while True:
                connection.execute("BEGIN")
                cursor, changed = compress_legacy_batch(connection, cursor, limit=1)
                assert changed <= 1
                total += changed
                connection.commit()
                if cursor is None:
                    return total

    _, different_frame = pack_payload(_LARGE + "different")
    assert different_frame is not None
    with monkeypatch.context() as patched:
        patched.setattr(compression, "pack_payload", lambda *_a, **_kw: (None, different_frame))
        with pytest.raises(SessionStoreCorruptError):
            convert()
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT reasoning, reasoning_zstd FROM assistant_reasoning ORDER BY entry_key LIMIT 1"
        ).fetchone() == (_LARGE, None)
    assert convert() == 1
    assert convert() == 0
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as manager:
        assert manager.get(address).load() == before
    spec = session_database_spec(database)
    old = replace(
        spec, migrations=tuple(item for item in spec.migrations if item.name != _MIGRATION)
    )
    with pytest.raises(DatabaseFormatError, match=_MIGRATION):
        open_database(old)


def test_compressed_frames_reject_truncation_corruption_and_trailing_frames() -> None:
    assert pack_payload(None) == (None, None)
    assert pack_payload("") == ("", None)
    assert pack_payload("small") == ("small", None)
    value = (_LARGE + "\x00") * 32
    plain, frame = pack_payload(value)
    assert plain is None and frame is not None
    assert decode_payload(plain, frame) == value
    for damaged in (frame[:-1], frame + frame, frame[:-1] + bytes([frame[-1] ^ 1])):
        with pytest.raises(SessionStoreCorruptError):
            decode_payload(None, damaged)


def test_pack_never_writes_a_frame_that_exceeds_the_reader_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(compression, "_MAX_TEXT_BYTES", 2048)
    for larger in ("x" * 2049, "é" * 1025):
        assert pack_payload(larger) == (larger, None)
    text = "é" * 1024
    plain, frame = pack_payload(text)
    assert frame is not None
    assert decode_payload(plain, frame) == text


def test_sql_payload_error_scopes_the_failure_to_its_connection() -> None:
    with (
        closing(sqlite3.connect(":memory:")) as first,
        closing(sqlite3.connect(":memory:")) as other,
    ):
        register_session_text(first)
        register_session_text(other)
        with pytest.raises(sqlite3.OperationalError), session_payload_sql_errors(first):
            other.execute("SELECT session_text(NULL, X'00')").fetchone()
        with pytest.raises(SessionStoreCorruptError), session_payload_sql_errors(first):
            first.execute("SELECT session_text(NULL, X'00')").fetchone()
        with pytest.raises(sqlite3.OperationalError), session_payload_sql_errors(first):
            first.execute("SELECT no_such_function()").fetchone()


@pytest.mark.parametrize(
    ("table", "column", "damage"),
    [
        ("entry_text", "content", "frame"),
        ("entry_text", "content", "placeholder"),
        ("assistant_reasoning", "reasoning", "frame"),
        ("tool_call_payloads", "arguments_json", "frame"),
        ("tool_call_payloads", "display_json", "frame"),
    ],
)
def test_damaged_payloads_fail_public_session_reads_as_canonical_corruption(
    manager: ChatSessionManager, table: str, column: str, damage: str
) -> None:
    session = manager.create("coder")
    assistant = ChatMessage.assistant(
        model="fixture",
        content="Answer",
        reasoning=_LARGE,
        tool_calls=[ToolCall("call_a", "read", {"body": _LARGE})],
    )
    session.append(assistant)
    session.assistant_message_id = assistant.id
    session.append(
        ChatMessage.tool(
            tool_call_id="call_a",
            name="read",
            content=_LARGE,
            tool_display={"summary": _LARGE},
        )
    )
    with closing(sqlite3.connect(manager._store.path)) as connection:
        compressed = f"{column}_zstd"
        if damage == "frame":
            (frame,) = connection.execute(
                f"SELECT {compressed} FROM {table} WHERE {compressed} IS NOT NULL"
            ).fetchone()
            connection.execute(
                f"UPDATE {table} SET {compressed} = ? WHERE {compressed} IS NOT NULL",
                (frame[:-1],),
            )
        else:
            connection.execute(
                f"UPDATE {table} SET {column} = ? WHERE {compressed} IS NOT NULL", ("{}",)
            )
        connection.commit()
    with pytest.raises(SessionStoreCorruptError) as failure:
        session.load()
    assert _LARGE[:28] not in str(failure.value)
    with pytest.raises(SessionStoreCorruptError):
        session.load_since(None)
    if table == "entry_text":
        with pytest.raises(SessionStoreCorruptError):
            manager.inspection_page(session.address)
        with pytest.raises(SessionStoreCorruptError):
            manager.search_messages(
                "Wiederholbarer",
                project_id=None,
                agent_id="coder",
                roles=("tool",),
                use_fts=False,
            )
