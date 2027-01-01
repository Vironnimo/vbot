"""External formats stay read-only and become inert conversation history."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.chat.imported_history import import_transition_note
from core.external_history import ExternalHistory, ExternalHistoryError
from core.external_history import files as transcript_files
from core.external_history.history import import_metadata
from core.sessions.search_content import message_is_searchable


@pytest.mark.parametrize("source", ["codex", "claude-code", "opencode", "hermes", "openclaw"])
def test_export_preserves_text_and_foreign_tool_payloads(tmp_path: Path, source: str) -> None:
    data: Any
    user = {"role": "user", "content": "Continue Zürich 東京"}
    call = {
        "role": "assistant",
        "content": [],
        "tool_calls": [
            {
                "id": "foreign-call",
                "function": {"name": "old_shell", "arguments": '{"cmd":"echo hi"}'},
            }
        ],
    }
    result = {
        "role": "tool",
        "name": "old_shell",
        "tool_call_id": "foreign-call",
        "content": "test-output",
    }
    if source == "codex":
        data = [
            {"type": "session_meta", "payload": {"id": "s", "cwd": "/old"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": user["content"]}},
            {"type": "response_item", "payload": {"type": "message", **user}},
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "old_shell",
                    "call_id": "foreign-call",
                    "arguments": '{"cmd":"echo hi","session_id":"other"}',
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "foreign-call",
                    "output": {"sessionID": "other", "text": "test-output"},
                },
            },
        ]
    elif source == "claude-code":
        data = [
            {"type": "user", "sessionId": "s", "message": user, "cwd": "/repo"},
            {
                "type": "assistant",
                "sessionId": "s",
                "cwd": "",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "old_shell",
                            "id": "foreign-call",
                            "input": {"cmd": "echo hi"},
                        }
                    ],
                },
            },
            {
                "type": "user",
                "sessionId": "s",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "foreign-call",
                            "content": "test-output",
                        }
                    ],
                },
            },
        ]
    elif source == "openclaw":
        data = [
            {"type": "session", "id": 42, "session_id": "s"},
            *[{"type": "message", "message": message} for message in [user, call, result]],
        ]
    elif source == "opencode":
        data = {
            "info": {"id": "s"},
            "messages": [
                {"info": {"role": "user"}, "parts": [{"type": "text", "text": user["content"]}]},
                {
                    "info": {"role": "assistant"},
                    "parts": [
                        {
                            "type": "tool",
                            "tool": "old_shell",
                            "callID": "foreign-call",
                            "state": {"input": {"cmd": "echo hi"}, "output": "test-output"},
                        }
                    ],
                },
            ],
        }
    else:
        data = {"session": {"id": "s"}, "messages": [user, call, result]}
    path = tmp_path / ("source.jsonl" if isinstance(data, list) else "source.json")
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in data)
        if isinstance(data, list)
        else json.dumps(data, ensure_ascii=False),
        encoding="utf-8",
    )
    before = path.read_bytes()
    reader = ExternalHistory()
    assert reader.list(source, path=str(path))["items"][0]["id"] == "s"
    session = reader.read(source, "s", path=str(path))
    if source == "claude-code":
        assert session.cwd == "/repo"
    messages = session.messages()
    assert "Zürich 東京" in str(messages[0].content)
    assert sum(message.role == "user" for message in messages) == 1
    assert "test-output" in "\n".join(str(m.content) for m in messages)
    assert "old_shell" in "\n".join(str(m.content) for m in messages)
    assert all(
        m.role in {"user", "assistant"} and not m.tool_calls and not m.tool_call_id
        for m in messages
    )
    assert messages[-1].role == "assistant"
    assert all(m.external_history and m.external_history["raw"] for m in messages)
    assert import_transition_note(messages) is not None
    assert path.read_bytes() == before


def test_codex_keeps_unmirrored_messages_in_file_order(tmp_path: Path) -> None:
    event = {"type": "event_msg", "payload": {"type": "agent_message", "message": "OK"}}
    response: dict[str, Any] = {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "OK"}],
        },
    }
    rows = [
        {"type": "event_msg", "payload": {"type": "user_message", "message": "question"}},
        {"type": "response_item", "payload": {"type": "reasoning", "summary": "summary"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "reply"}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "question"}},
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "question"},
        },
        event,
        {"type": "response_item", "payload": {"type": "function_call", "call_id": "call"}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "call"}},
        response,
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}},
        {**event, "turn_id": "t2"},
        {**response, "payload": {**response["payload"], "turn_id": "t3"}},
        {"type": "event_msg", "payload": {"type": "token_count"}},
        {**event, "turn_id": "t3"},
    ]
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    entries = ExternalHistory().read("codex", "s", path=str(path)).entries
    assert [entry.raw for entry in entries] == [*rows[:3], *rows[4:9], rows[10], rows[11]]


def test_codex_event_images_are_ordered_source_records_not_user_text(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    a, b = "data:image/png;base64,QQ==", "data:image/png;base64,Qg=="
    rows = [
        {
            "type": "event_msg",
            "payload": {"type": "user_message", "images": images, "message": words},
        }
        for images, words in [([a], ""), ([b], ""), ([a, b], "question"), ([b, a], "question")]
    ]
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    reader = ExternalHistory()
    first, second, both, reverse = [
        item["content"] for item in reader.show("codex", "s", path=str(path))["items"]
    ]
    assert first and second and first != second and "base64" not in first + second
    assert both.split("\n\n") == ["question", first, second]
    assert reverse.split("\n\n") == ["question", second, first]
    session = reader.read("codex", "s", path=str(path))
    # The same export imported before image hints reuses the same Session.
    assert session.title == "s"
    assert import_metadata(session)["digest"] == (
        "5c169f15f5c7f0eb217351c0bad71346b83b0b5fc4830909015587beebafc63c"
    )
    messages = session.messages()
    assert [m.content for m in messages if message_is_searchable(m)] == ["question", "question"]
    assert [
        m.external_history["raw"]
        for m in messages
        if m.external_history and "raw" in m.external_history
    ] == rows
    assert all("base64" not in str(m.content) for m in messages)
    assert str(messages[-1].content).endswith(f"{second}\n\n{first}")


@pytest.mark.parametrize(
    ("source", "variant"),
    [("hermes", ""), ("opencode", "v2"), ("opencode", "v1"), ("openclaw", "")],
)
def test_sqlite_sources_read_a_snapshot_without_writing(
    tmp_path: Path, source: str, variant: str
) -> None:
    path = tmp_path / ("openclaw-agent.sqlite" if source == "openclaw" else "source.DB")
    with closing(sqlite3.connect(path)) as db, db:
        if source == "hermes":
            db.executescript(
                "CREATE TABLE sessions (id TEXT, parent_session_id TEXT, title TEXT); "
                "CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT, "
                "content TEXT, display_identity BLOB);"
            )
            db.execute("INSERT INTO sessions VALUES ('s', NULL, 'title')")
            db.execute(
                "INSERT INTO sessions VALUES ('bad-title', NULL, CAST(? AS TEXT))", (b"\xff",)
            )
            db.execute("ALTER TABLE sessions ADD COLUMN message_count INTEGER")
            db.execute("ALTER TABLE sessions ADD COLUMN ended_at INTEGER DEFAULT 259200")
            db.execute("UPDATE sessions SET message_count = ? WHERE id = 's'", (b"unknown",))
            db.execute("INSERT INTO messages VALUES (1, 's', 'user', 'hello', ?)", (b"\xff\x00",))
            db.executemany(
                "INSERT INTO messages VALUES (?, 's', ?, ?, NULL)",
                [
                    (2, "assistant", "[]"),
                    (3, "user", '["one", "two"]'),
                    (4, "tool", '[{"id": 12}]'),
                    (5, "assistant", '[{"type":"text","text":"block"}]'),
                    (6, "user", '[{"type":"text","price":3}]'),
                    (7, "assistant", '[{"type":"reasoning","price":4}]'),
                ],
            )
            db.execute('ALTER TABLE messages ADD COLUMN "source""extra" TEXT DEFAULT \'kept\'')
            db.execute("ALTER TABLE messages ADD COLUMN timestamp INTEGER DEFAULT 86400")
            db.execute(
                "ALTER TABLE messages ADD COLUMN derived TEXT "
                "GENERATED ALWAYS AS (content || '!') VIRTUAL"
            )
        elif variant == "v2":
            db.executescript(
                "CREATE TABLE session_v2 (id TEXT, title TEXT); "
                "CREATE TABLE session_message (id TEXT, session_id TEXT COLLATE NOCASE, type TEXT, "
                "seq INTEGER, time_created INTEGER, data TEXT); "
                "CREATE TABLE session_part (message_id TEXT, session_id TEXT COLLATE NOCASE, "
                "ordinal INTEGER, data TEXT);"
            )
            db.execute("INSERT INTO session_v2 VALUES ('s','title')")
            db.executemany(
                "INSERT INTO session_message VALUES ('m',?,'user',1,1700000000000,'{}')",
                [("s",), ("S",)],
            )
            db.executemany(
                "INSERT INTO session_part VALUES ('m',?,0,?)",
                [("s", '{"type":"text","text":"hello"}'), ("S", '{"type":"text","text":"other"}')],
            )
        elif variant == "v1":
            db.executescript(
                "CREATE TABLE session (id TEXT, title TEXT); "
                "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT); "
                "CREATE TABLE part (id TEXT, message_id TEXT COLLATE NOCASE, data TEXT); "
                "INSERT INTO session VALUES ('s','title');"
            )
            db.execute("INSERT INTO message VALUES ('m','s',1700000000000,?)", ('{"role":"user"}',))
            db.execute("INSERT INTO part VALUES ('p','m',?)", ('{"type":"text","text":"hello"}',))
            db.execute("INSERT INTO part VALUES ('q','M',?)", ('{"type":"text","text":"other"}',))
        else:
            db.executescript(
                "CREATE TABLE session_windows (id INTEGER PRIMARY KEY, session_id TEXT, "
                "display_name TEXT); "
                "CREATE TABLE transcript_events (session_id TEXT COLLATE NOCASE, seq INTEGER, "
                "event_json TEXT); "
                "CREATE TABLE session_transcript_active_events "
                "(session_id TEXT COLLATE NOCASE, event_seq INTEGER, active_position INTEGER);"
            )
            db.execute(
                "INSERT INTO session_windows (session_id, display_name) "
                "VALUES ('s','OpenClaw display title')"
            )
            db.execute(
                "INSERT INTO transcript_events VALUES ('s',1,?)",
                (json.dumps({"type": "message", "message": {"role": "user", "content": "hello"}}),),
            )
            db.execute("INSERT INTO transcript_events VALUES ('S',1,NULL)")
            db.execute("INSERT INTO session_transcript_active_events VALUES ('s',1,0), ('S',1,0)")
    before = path.read_bytes()
    reader = ExternalHistory()
    page = reader.list(source, path=str(path))
    assert [row["id"] for row in page["items"]] == ["s"]
    session = reader.read(source, "s", path=str(path))
    assert session.updated_at == page["items"][0]["updated_at"]
    entry = session.entries[0]
    assert entry.content == "hello"
    if source != "hermes":
        assert len(session.entries) == 1
    if source == "hermes":
        assert session.updated_at == "1970-01-04T00:00:00.000000Z"
        assert session.entries[-1].timestamp == "1970-01-02T00:00:00.000000Z"
        assert page["warnings"] and page["items"][0]["entry_count"] is None
        json.dumps(page, allow_nan=False).encode("utf-8")
        assert entry.raw['source"extra'] == "kept"
        assert entry.raw["derived"] == "hello!"
        assert [row.content for row in session.entries[1:3]] == ["[]", '["one", "two"]']
        assert session.entries[3].content.endswith('[{"id": 12}]')
        assert session.entries[3].raw["content"] == '[{"id": 12}]'
        assert session.entries[4].content == "block"
        assert session.entries[5].content == '[{"type":"text","price":3}]'
        assert session.entries[6].content == '[{"type":"reasoning","price":4}]'
    if source == "openclaw":
        directory = reader.list(source, path=str(tmp_path))
        assert directory["total"] == 1
        assert directory["items"][0]["title"] == session.title == "OpenClaw display title"
    assert path.read_bytes() == before
    if source == "opencode":
        assert entry.raw["message"]["id"] == "m"
        assert entry.raw["message"]["data"] == ({} if variant == "v2" else {"role": "user"})
        part = entry.raw["parts"][0]
        assert part["data"] == {"type": "text", "text": "hello"}
        if variant == "v2":
            assert part["ordinal"] == 0 and entry.raw["message"]["seq"] == 1
        if variant == "v1":
            assert part["id"] == "p"
            # An optional, unpopulated Session key still allows a unique Message match.
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("ALTER TABLE part ADD COLUMN session_id TEXT")
            assert reader.read(source, "s", path=str(path)).entries[0].content == "hello"
            # Once the stray part belongs to this Session, its case-mismatched
            # Message id must not silently remove it from the import.
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE part SET session_id = 's' WHERE id = 'q'")
            with pytest.raises(ExternalHistoryError):
                reader.read(source, "s", path=str(path), for_import=True)
            # No Session key on parts: a repeated Message id has no unique owner.
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE part SET session_id = NULL WHERE id = 'q'")
                db.execute("INSERT INTO message VALUES ('m','S',1700000000001,'{}')")
            with pytest.raises(ExternalHistoryError):
                reader.read(source, "s", path=str(path))
        else:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "UPDATE session_part SET data = ? WHERE session_id COLLATE BINARY = 's'",
                    (r'{"type":"text","text":"other","te\u0078t":"hello"}',),
                )
            with pytest.raises(ExternalHistoryError):
                reader.read(source, "s", path=str(path), for_import=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE session_part SET data = ?", (json.dumps(part["data"]),))
                db.execute("INSERT INTO session_part VALUES ('missing', 's', 1, '{}')")
            with pytest.raises(ExternalHistoryError):
                reader.read(source, "s", path=str(path), for_import=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE session_part" if variant == "v2" else "DROP TABLE part")
        with pytest.raises(ExternalHistoryError, match="Unsupported opencode database schema"):
            reader.read(source, "s", path=str(path))


@pytest.mark.parametrize(("seq", "ordinal"), [(7, 2), (None, 2), (0, 7), (0, None)])
def test_opencode_positions_must_identify_one_order(
    tmp_path: Path, seq: int | None, ordinal: int | None
) -> None:
    path = tmp_path / "source.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            "CREATE TABLE session_v2 (id TEXT);"
            "CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, "
            "seq INTEGER, time_created INTEGER, data TEXT);"
            "CREATE TABLE session_part (message_id TEXT, ordinal INTEGER, data TEXT);"
            "INSERT INTO session_v2 VALUES ('s');"
            "INSERT INTO session_message VALUES ('a','s','assistant',7,1,'{}');"
        )
        db.execute("INSERT INTO session_message VALUES ('b','s','user',?,1,'{}')", (seq,))
        db.executemany(
            "INSERT INTO session_part VALUES (?,?,?)",
            [
                ("a", 7, '{"type":"text","text":"answer"}'),
                ("b", 7, '{"type":"text","text":"second"}'),
                ("b", ordinal, '{"type":"text","text":"first"}'),
            ],
        )
    reader = ExternalHistory()
    with pytest.raises(ExternalHistoryError):
        reader.read("opencode", "s", path=str(path))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE session_message SET seq = 0 WHERE id = 'b'")
        db.execute("UPDATE session_part SET ordinal = 2 WHERE data LIKE '%first%'")
    ordered = reader.read("opencode", "s", path=str(path), for_import=True)
    assert [entry.raw["message"]["id"] for entry in ordered.entries] == ["b", "a"]
    assert [part["ordinal"] for part in ordered.entries[0].raw["parts"]] == [2, 7]


def test_list_revision_binds_all_matching_summaries_before_paging(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    reader = ExternalHistory()

    def page(offset: int = 0) -> dict[str, Any]:
        return reader.list("hermes", path=str(path), query="gate", limit=1, offset=offset)

    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            "CREATE TABLE sessions (id TEXT, title TEXT, time_updated INTEGER);"
            "INSERT INTO sessions VALUES ('a', 'Gate A', 3), ('b', 'Gate B', 2), ('c', 'Yard', 1);"
        )
        first = page()
        assert page(1)["revision"] == first["revision"]
        with db:
            db.execute("UPDATE sessions SET title = 'Office' WHERE id = 'c'")
        assert page()["revision"] == first["revision"]
        with db:
            db.execute("UPDATE sessions SET title = 'Gate D' WHERE id = 'b'")
        edited = page()
        assert edited["items"] == first["items"] and edited["revision"] != first["revision"]
        with db:
            db.execute("UPDATE sessions SET title = 'Office' WHERE id = 'b'")
            db.execute("UPDATE sessions SET title = 'Gate D' WHERE id = 'c'")
        replaced = page()
        assert replaced["total"] == edited["total"] == 2
        assert replaced["items"] == edited["items"] and replaced["revision"] != edited["revision"]


@pytest.mark.parametrize("session_type", ["INTEGER", ""])
def test_sqlite_sessions_require_exact_unique_ids(tmp_path: Path, session_type: str) -> None:
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            "CREATE TABLE sessions (id COLLATE NOCASE, title TEXT); "
            f"CREATE TABLE messages (id INTEGER, session_id {session_type} COLLATE NOCASE, "
            "role TEXT, content TEXT); "
            "INSERT INTO sessions VALUES ('S','first'), ('s','second'), (1,'numeric'), "
            "('','empty'), ('d','duplicate'), ('d','duplicate'); "
            "INSERT INTO messages VALUES (1,'S','user','first turn'), "
            "(2,'s','user','second turn'), (3,1,'user','numeric turn'), "
            "(4,'d','user','ambiguous turn'), (5,'1','assistant','numeric reply');"
        )
    reader = ExternalHistory()
    page = reader.list("hermes", path=str(path))
    assert len(set(page["warnings"])) == 2  # Empty and duplicate ids are distinct problems.
    assert {item["id"] for item in page["items"]} == {"S", "s", "1"}
    for item in page["items"]:
        session = reader.read("hermes", item["id"], path=str(path))
        assert session.title == item["title"]
        expected = [item["title"] + " turn"]
        if item["id"] == "1":
            # A typeless Session column can hold the same public id as text and integer.
            expected.append("numeric reply")
        assert [entry.content for entry in session.entries] == expected
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO sessions VALUES ('01','no messages')")
    for invalid in ("d", "01", ""):
        with pytest.raises(ExternalHistoryError):
            reader.read("hermes", invalid, path=str(path))


@pytest.mark.parametrize(
    "problem", ["payload", "row", "damaged_compressed_payload", "message", "event", "position"]
)
def test_openclaw_refuses_a_damaged_active_path(tmp_path: Path, problem: str) -> None:
    path = tmp_path / "openclaw-agent.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            "CREATE TABLE session_windows (session_id TEXT); "
            "CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT, "
            "event_zstd BLOB); "
            "CREATE TABLE session_transcript_active_events "
            "(session_id TEXT, event_seq INTEGER, active_position INTEGER); "
            "INSERT INTO session_windows VALUES ('s'); "
            "INSERT INTO session_transcript_active_events VALUES ('s',1,0), ('s',2,1);"
        )
        db.execute(
            "INSERT INTO transcript_events VALUES ('s',1,?,NULL)",
            ('{"type":"message","message":{"role":"user","content":"visible"}}',),
        )
        if problem in {"event", "position"}:
            db.execute(
                "INSERT INTO transcript_events VALUES ('s',2,?,NULL)",
                ('{"type":"message","message":{"role":"user","content":"other"}}',),
            )
            if problem == "event":
                db.execute("UPDATE transcript_events SET seq=1")
                db.execute("DELETE FROM session_transcript_active_events WHERE event_seq=2")
            else:
                db.execute("UPDATE session_transcript_active_events SET active_position=0")
        elif problem == "message":
            db.execute(
                "INSERT INTO transcript_events VALUES ('s',2,?,NULL)",
                ('{"type":"message","message":null}',),
            )
        elif problem != "row":
            compressed = b"damaged" if problem == "damaged_compressed_payload" else None
            db.execute("INSERT INTO transcript_events VALUES ('s',2,NULL,?)", (compressed,))
    with pytest.raises(ExternalHistoryError):
        ExternalHistory().read("openclaw", "s", path=str(path))


def test_large_entries_page_without_losing_text_and_invalid_logs_refuse(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    content = "東京\n" * 4500
    path.write_text(
        json.dumps({"session": {"id": "s"}, "messages": [{"role": "user", "content": content}]}),
        encoding="utf-8",
    )
    reader = ExternalHistory()
    offset = char_offset = 0
    chunks: list[str] = []
    revisions: set[str] = set()
    while True:
        page = reader.show("hermes", "s", path=str(path), offset=offset, char_offset=char_offset)
        revisions.add(page["revision"])
        chunks.extend(item["content"] for item in page["items"])
        assert sum(len(item["content"]) for item in page["items"]) <= 6000
        if page["next_offset"] is None:
            break
        offset, char_offset = page["next_offset"], page["next_char_offset"]
    assert "".join(chunks) == content
    assert len(revisions) == 1
    # Even changing just the last character, outside page one, invalidates that page.
    before = path.stat()
    export = json.loads(path.read_text(encoding="utf-8"))
    export["messages"][0]["content"] = content[:-2] + "都\n"
    path.write_text(json.dumps(export), encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert reader.show("hermes", "s", path=str(path))["revision"] not in revisions
    invalid = tmp_path / "broken.jsonl"
    invalid.write_text(
        '{"type":"user","message":{"role":"user","content":"ok"}}\n{"incomplete":', encoding="utf-8"
    )
    with pytest.raises(ExternalHistoryError):
        reader.read("claude-code", "broken", path=str(invalid))


@pytest.mark.parametrize(
    ("suffix", "message"),
    [
        ("json", '{"role":"user","content":"north","content":"south"}'),
        (
            "jsonl",
            r'{"role":"user","content":[{"type":"text","text":"north","te\u0078t":"south"}]}',
        ),
    ],
)
def test_conflicting_json_fields_invalidate_the_transcript(
    tmp_path: Path, suffix: str, message: str
) -> None:
    path = tmp_path / f"s.{suffix}"
    first = '{"role":"user","content":"first"}'
    source = f"[{first},{message}]" if suffix == "json" else f"{first}\n{message}"
    reader = ExternalHistory()
    path.write_text(source, encoding="utf-8")
    with pytest.raises(ExternalHistoryError) as error:
        reader.show("hermes", "s", path=str(path))
    assert "north" not in str(error.value) and "south" not in str(error.value)
    if suffix == "jsonl":
        assert f"{path.as_posix()}:2" in str(error.value)
    path.write_text(source.replace("north", "south"), encoding="utf-8")
    assert [entry.content for entry in reader.read("hermes", "s", path=str(path)).entries] == [
        "first",
        "south",
    ]


@pytest.mark.parametrize("source", ["codex", "claude-code", "openclaw", "hermes"])
def test_concatenated_logs_cannot_import_one_session_under_another_id(
    tmp_path: Path, source: str
) -> None:
    rows: list[dict[str, Any]] = []
    for session_id in ("first", "second"):
        user = {"role": "user", "content": session_id}
        if source == "codex":
            rows.append({"type": "session_meta", "payload": {"id": session_id}})
            rows.append({"type": "response_item", "payload": {"type": "message", **user}})
        elif source == "claude-code":
            rows.append({"type": "user", "sessionId": session_id, "message": user})
        elif source == "hermes":
            rows.append({"session_id": session_id, **user})
        else:
            rows.append({"type": "session", "id": session_id})
            rows.append({"type": "message", "message": user})
    path = tmp_path / "joined.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    with pytest.raises(ExternalHistoryError, match="multiple Session ids"):
        ExternalHistory().read(source, "second", path=str(path))


@pytest.mark.parametrize(
    ("source", "header"),
    [("hermes", {}), ("openclaw", {"session": {"id": 42, "session_id": "0"}})],
)
def test_export_addresses_messages_by_the_public_session_id(
    tmp_path: Path, source: str, header: dict[str, Any]
) -> None:
    path = tmp_path / "export.json"
    message = {"session_id": 0, "role": "user", "content": "selected"}
    path.write_text(json.dumps({**header, "messages": [message]}), encoding="utf-8")
    reader = ExternalHistory()
    assert reader.list(source, path=str(path))["items"][0]["id"] == "0"
    saved = reader.read(source, "0", path=str(path)).messages()[0]
    assert saved.external_history and saved.external_history["session_id"] == "0"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("hermes", {"role": "user", "session_id": False, "content": "invalid"}),
        ("hermes", {"role": "user", "session_id": "S", "content": "other"}),
        (
            "hermes",
            {"session_id": "s", "message": {"role": "user", "session_id": "S", "content": "other"}},
        ),
        ("opencode", {"sessionID": "S", "info": {"role": "user"}, "parts": ["other"]}),
        ("opencode", {"type": "user", "sessionID": "S", "text": "other"}),
        ("opencode", {"type": "user", "content": [{"sessionID": "S", "text": "other"}]}),
        (
            "opencode",
            {
                "info": {"id": "m", "role": "user"},
                "parts": [{"messageID": "M", "type": "text", "text": "other"}],
            },
        ),
        (
            "opencode",
            {
                "id": "m",
                "type": "user",
                "content": [{"messageID": "m", "message_id": "M", "type": "text", "text": "other"}],
            },
        ),
        (
            "opencode",
            {
                "info": {"id": "m", "role": "user"},
                "parts": [{"messageID": None, "message_id": "M", "type": "text", "text": "other"}],
            },
        ),
    ],
)
def test_export_requires_consistent_session_and_message_ids(
    tmp_path: Path, source: str, message: dict[str, Any]
) -> None:
    path = tmp_path / "export.json"
    header = "session" if source == "hermes" else "info"
    path.write_text(json.dumps({header: {"id": "s"}, "messages": [message]}), encoding="utf-8")
    reader = ExternalHistory()
    assert not reader.list(source, path=str(path))["items"]
    with pytest.raises(ExternalHistoryError):
        reader.read(source, "s", path=str(path), for_import=True)


@pytest.mark.parametrize(
    ("source", "valid", "damaged"),
    [
        (
            "codex",
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": "ok"},
            },
            {"type": "response_item", "payload": {}},
        ),
        (
            "codex",
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "session_id": "s", "message": "ok"},
            },
            {
                "type": "response_item",
                "payload": {"type": "message", "session_id": "S", "role": "user", "content": "ok"},
            },
        ),
        (
            "codex",
            {"type": "session_meta", "payload": {"id": "s"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "message": {"sessionID": "S", "role": "user", "content": "other"},
                },
            },
        ),
        (
            "codex",
            {"type": "session_meta", "payload": {"id": "s"}},
            {
                "type": "response_item",
                "sessionId": "S",
                "payload": {"type": "function_call_output", "output": "other"},
            },
        ),
        (
            "claude-code",
            {"type": "user", "message": {"role": "user", "content": "ok"}},
            {"type": "assistant", "message": "broken"},
        ),
        (
            "openclaw",
            {"type": "message", "message": {"role": "user", "content": "ok"}},
            {"type": "message", "message": {}},
        ),
        (
            "openclaw",
            {"type": "message", "session_id": "s", "message": {"role": "user", "content": "ok"}},
            {"type": "message", "session_id": "S", "message": {"role": "user", "content": "other"}},
        ),
        (
            "openclaw",
            {"type": "session", "id": "s"},
            {"type": "custom_message", "session_id": "S", "content": "other"},
        ),
    ],
)
def test_damaged_message_cannot_be_omitted_from_an_otherwise_readable_log(
    tmp_path: Path, source: str, valid: dict[str, Any], damaged: dict[str, Any]
) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(f"{json.dumps(valid)}\n{json.dumps(damaged)}", encoding="utf-8")
    reader = ExternalHistory()
    with pytest.raises(ExternalHistoryError):
        reader.read(source, "s", path=str(path))
    page = reader.list(source, path=str(tmp_path))
    assert not page["items"] and page["warnings"]


@pytest.mark.parametrize("source", ["claude-code", "opencode", "codex"])
def test_mixed_record_keeps_text_and_activity_in_source_order(tmp_path: Path, source: str) -> None:
    raw: dict[str, Any]
    role = "assistant"
    expected_kinds = ["message", "reasoning", "tool_activity", "message", "source_record"]
    if source == "codex":
        role = "user"
        expected_kinds = ["message", "source_record", "message"]
        raw = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": role,
                "content": [
                    {"type": "input_text", "text": "First"},
                    {"type": "input_image", "image_url": "opaque-record"},
                    {"type": "input_text", "text": "Answer"},
                ],
            },
        }
        path = tmp_path / "s.jsonl"
        mirror = {
            "type": "event_msg",
            "payload": {
                "type": "user_message",
                "message": "First\n\nAnswer",
                "images": ["opaque-record"],
            },
        }
        path.write_text("\n".join(map(json.dumps, (raw, mirror))), encoding="utf-8")
    elif source == "claude-code":
        raw = {
            "type": "assistant",
            "sessionId": "s",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "First"},
                    {"type": "thinking", "thinking": "Working"},
                    {"type": "tool_use", "name": "old_tool", "input": {}},
                    {"type": "text", "text": "Answer"},
                    {"type": "redacted_thinking", "data": "opaque-record"},
                ],
            },
        }
        path = tmp_path / "s.jsonl"
        path.write_text(json.dumps(raw), encoding="utf-8")
    else:
        raw = {
            "info": {"role": "assistant"},
            "parts": [
                {"type": "text", "text": "First"},
                {"type": "reasoning", "text": "Working"},
                {"type": "tool", "tool": "old_tool"},
                {"type": "text", "text": "Answer"},
                {"type": "step-finish", "reason": "tool-calls", "snapshot": "opaque-record"},
            ],
        }
        path = tmp_path / "s.json"
        path.write_text(json.dumps({"info": {"id": "s"}, "messages": [raw]}), encoding="utf-8")
    exported = ExternalHistory().read(source, "s", path=str(path))
    assert len(exported.entries) == 1
    messages = exported.messages()
    provenance = [m.external_history for m in messages if m.external_history is not None]
    assert len(provenance) == len(messages)
    assert [p["kind"] for p in provenance] == expected_kinds
    assert [(m.role, m.content) for m in messages if message_is_searchable(m)] == [
        (role, "First"),
        (role, "Answer"),
    ]
    assert any("opaque-record" in str(m.content) for m in messages)
    assert provenance[0]["raw"] == raw
    assert all(p["source_message_id"] == messages[0].id for p in provenance[1:])


def test_claude_user_follow_up_sharing_a_row_with_a_tool_result_stays_user_input(
    tmp_path: Path,
) -> None:
    path = tmp_path / "s.jsonl"
    raw = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "foreign", "content": "observation"},
                {"type": "text", "text": "Now explain it."},
            ],
        },
    }
    path.write_text(json.dumps(raw), encoding="utf-8")
    session = ExternalHistory().read("claude-code", "s", path=str(path))
    assert len(session.entries) == 1
    result, question = session.messages()
    assert result.role == "assistant" and "observation" in str(result.content)
    assert not message_is_searchable(result)
    assert question.role == "user" and question.content == "Now explain it."
    assert message_is_searchable(question)
    assert question.external_history and question.external_history["source_message_id"] == result.id


@pytest.mark.parametrize("source", ["codex", "openclaw"])
def test_discovery_does_not_read_plugin_caches(tmp_path: Path, deny_access, source: str) -> None:
    # A parent named "sessions" does not identify an OpenClaw transcript folder.
    root = tmp_path / "sessions" / "application"
    root.mkdir(parents=True)
    (root / "plugins").mkdir()
    deny_access(root / "plugins")
    if source == "openclaw":
        agent = root / "agents" / "main"
        (agent / "transcripts").mkdir(parents=True)
        (agent / "plugins" / "sessions").mkdir(parents=True)
        (agent / "plugins" / "cache.jsonl").write_text("not a transcript", encoding="utf-8")
        (agent / "plugins" / "sessions" / "nested.jsonl").write_text(
            '{"type":"message","message":{"role":"user","content":"cache"}}', encoding="utf-8"
        )
        (agent / "transcripts" / "real.jsonl").write_text(
            '{"type":"message","message":{"role":"user","content":"ok"}}', encoding="utf-8"
        )
    else:
        (root / "sessions").mkdir()
    result = ExternalHistory().list(source, path=str(root))
    assert [item["id"] for item in result["items"]] == (["real"] if source == "openclaw" else [])
    assert result["warnings"] == []


def test_claude_discovery_skips_only_marked_provider_projects(tmp_path: Path) -> None:
    reader = ExternalHistory()
    projects = tmp_path / "projects"
    for name, session_id in [
        ("project-vbot-" + "a" * 32, "cache"),
        ("project-vbot-" + "b" * 32, "similar"),
        ("project", "ordinary"),
    ]:
        project = projects / name
        (project / "memory").mkdir(parents=True)
        if session_id != "similar":
            (project / ".vbot-lease").touch()
        (project / "memory" / "MEMORY.md").write_text(session_id, encoding="utf-8")
        transcript = project / "chapter.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "sessionId": session_id,
                    "type": "user",
                    "message": {"role": "user", "content": "hi"},
                }
            ),
            encoding="utf-8",
        )
        if session_id == "cache":
            with pytest.raises(ExternalHistoryError):
                reader.read("claude-code", session_id, path=str(transcript))
            alias = projects.parent / "PROJECTS" / name.upper() / transcript.name
            if alias.exists():
                with pytest.raises(ExternalHistoryError):
                    reader.read("claude-code", session_id, path=str(alias))
            (project / "invalid.jsonl").write_text("incomplete", encoding="utf-8")

    sessions = reader.list("claude-code", path=str(tmp_path))
    assert {item["id"] for item in sessions["items"]} == {"similar", "ordinary"}
    assert sessions["warnings"] == []
    memories = reader.memories("claude-code", path=str(tmp_path))
    assert {item["content"] for item in memories["items"]} == {"similar", "ordinary"}
    assert memories["warnings"] == []


def test_directory_scan_keeps_sessions_after_a_subtree_cannot_be_listed(
    tmp_path: Path, deny_access
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    inaccessible = sessions / "unavailable"
    inaccessible.mkdir()
    deny_access(inaccessible)
    (sessions / "readable.jsonl").write_text(
        '{"type":"session_meta","payload":{"id":"wanted"}}\n'
        '{"type":"response_item","payload":{"type":"message","role":"user","content":"ok"}}\n',
        encoding="utf-8",
    )
    result = ExternalHistory().list("codex", path=str(tmp_path))
    assert [item["id"] for item in result["items"]] == ["wanted"]
    assert len(result["warnings"]) == 1
    assert inaccessible.as_posix() in result["warnings"][0]


@pytest.mark.parametrize("inaccessible", [False, True])
def test_discovery_keeps_readable_peers_when_an_enumerated_file_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deny_access, inaccessible: bool
) -> None:
    readable = tmp_path / "readable.json"
    readable.write_text(
        '{"info":{"id":"wanted"},"messages":[{"type":"user","text":"available"}]}',
        encoding="utf-8",
    )
    unavailable = tmp_path / "unavailable.json"
    unavailable.touch()
    iterdir = Path.iterdir

    def list_with_removal(directory: Path):
        for entry in iterdir(directory):
            if entry == unavailable:
                entry.unlink()
            yield entry

    if inaccessible:
        deny_access(unavailable)
    else:
        monkeypatch.setattr(Path, "iterdir", list_with_removal)
    reader = ExternalHistory()
    result = reader.list("opencode", path=str(tmp_path))
    assert [item["id"] for item in result["items"]] == ["wanted"]
    if inaccessible:
        assert unavailable.as_posix() in result["warnings"][0]
        assert reader.read("opencode", "wanted", path=str(tmp_path)).warnings == result["warnings"]
    else:
        assert not result["warnings"]


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("export.json", b'{"messages":[{"role":"user","content":"ok"}]}'),
        ("export.jsonl", b'\xef\xbb\xbf{"role":"user","content":"ok"}\r\n'),
        ("MEMORY.md", b"Last working directory."),
    ],
)
def test_file_read_limit_counts_actual_bytes_after_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, content: bytes
) -> None:
    export = tmp_path / name
    export.write_bytes(content)
    monkeypatch.setattr(transcript_files, "MAX_SOURCE_BYTES", len(content))
    monkeypatch.setattr(transcript_files.os, "fstat", lambda fd: SimpleNamespace(st_size=1))
    reader = ExternalHistory()

    def read() -> str:
        if export.suffix == ".md":
            result = reader.read_memory("hermes", str(export))["content"]
            assert isinstance(result, str)
            return result
        return reader.read("hermes", export.stem, path=str(export)).entries[0].content

    assert read() == (content.decode() if export.suffix == ".md" else "ok")
    export.write_bytes(content + b" ")
    with pytest.raises(ExternalHistoryError, match="exceeds 256 MiB"):
        read()


def test_import_fingerprints_an_escaped_lone_surrogate_in_source_provenance(
    tmp_path: Path,
) -> None:
    path = tmp_path / "conversation.json"
    path.write_text(
        r'{"info":{"id":"s"},"messages":[{"type":"user","text":"before\ud800after"}]}',
        encoding="utf-8",
    )
    reader = ExternalHistory()
    session = reader.read("opencode", "s", path=str(path))
    assert session.entries[0].content == "before\ufffdafter"
    assert import_metadata(session) == import_metadata(reader.read("opencode", "s", path=str(path)))
    document = json.loads(path.read_text(encoding="utf-8"))
    document["info"]["id"] = "s\ud800"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert reader.list("opencode", path=str(path))["warnings"]
    with pytest.raises(ExternalHistoryError):
        reader.read("opencode", "s\ud800", path=str(path))


def test_directory_session_lookup_isolates_malformed_exports_and_rejects_duplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readable = tmp_path / "readable.JSON"
    unreadable = tmp_path / "unreadable.json"
    readable.write_text(
        '{"info":{"id":"wanted"},"messages":[{"type":"user","text":"available"}]}',
        encoding="utf-8",
    )
    unreadable.write_text('{"info":null,"messages":[{"type":"user"}]}', encoding="utf-8")
    reader = ExternalHistory()
    page = reader.list("opencode", path=str(tmp_path))
    assert [item["id"] for item in page["items"]] == ["wanted"]
    assert unreadable.as_posix() in page["warnings"][0]
    session = reader.read("opencode", "wanted", path=str(tmp_path))
    assert session.entries[0].content == "available"
    assert session.warnings == page["warnings"]
    with pytest.raises(ExternalHistoryError) as missing:
        reader.read("opencode", "missing", path=str(tmp_path))
    assert unreadable.as_posix() in str(missing.value)

    read_records = transcript_files.read_records

    def depth_limited(path: Path):
        if path == unreadable:
            raise RecursionError("source exceeds parser depth")
        return read_records(path)

    with monkeypatch.context() as parser:
        parser.setattr(transcript_files, "read_records", depth_limited)
        page = reader.list("opencode", path=str(tmp_path))
        assert [item["id"] for item in page["items"]] == ["wanted"]
        assert unreadable.as_posix() in page["warnings"][0]
        assert reader.read("opencode", "wanted", path=str(tmp_path)).warnings == page["warnings"]

    unreadable.write_bytes(readable.read_bytes())
    with pytest.raises(ExternalHistoryError, match="2 matches"):
        reader.read("opencode", "wanted", path=str(tmp_path))
    assert reader.read("opencode", "wanted", path=str(readable)).path == readable.as_posix()


def test_directory_memory_lookup_pages_readable_files_and_warns_for_invalid_encoding(
    tmp_path: Path,
) -> None:
    path = tmp_path / "memory.MD"
    unrelated = tmp_path / "plugins"
    unrelated.mkdir()
    (unrelated / "skip.Md").write_text("unrelated", encoding="utf-8")
    content = "𐐀\n" * 1600
    path.write_bytes(("\ufeff" + content.replace("\n", "\r\n")).encode("utf-8"))
    unreadable = tmp_path / "unreadable.md"
    unreadable.write_bytes(b"\x81")
    reader = ExternalHistory()
    first = reader.memories("codex", path=str(tmp_path))
    assert first["total"] == 1
    assert unreadable.as_posix() in first["warnings"][0]
    second = reader.memories(
        "codex",
        path=str(tmp_path),
        offset=first["next_offset"],
        char_offset=first["next_char_offset"],
    )
    assert first["items"][0]["content"] + second["items"][0]["content"] == content
    assert second["next_offset"] is None
    with pytest.raises(ExternalHistoryError, match="Cannot read Memory"):
        reader.memories("codex", path=str(unreadable))


@pytest.mark.parametrize("parent_reason", ["reset", "branched", "compression"])
def test_hermes_respects_session_boundaries_and_display_history(
    tmp_path: Path, parent_reason: str
) -> None:
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE sessions (id, parent_session_id, end_reason TEXT);"
            "CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT, content TEXT,"
            "active INTEGER, compacted INTEGER, display_order INTEGER, display_metadata TEXT,"
            "message_uid TEXT, timestamp INTEGER);"
        )
        db.execute("INSERT INTO sessions VALUES (0,NULL,?)", (parent_reason,))
        db.execute("INSERT INTO sessions VALUES ('s',0,NULL)")
        db.executemany(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (1, "0", "user", "old parent context", 1, 0, 0, None, None, 1),
                (2, "s", "user", "prompt", 0, 1, 0, None, None, 2),
                (3, "s", "assistant", "withdrawn answer", 0, 0, 1, None, None, 3),
                (4, "s", "assistant", "replacement", 1, 0, 1, None, None, 4),
                (5, "s", "tool", "complete result", 0, 1, 2, None, "t", 5),
                (6, "s", "user", "prompt", 1, 0, 0, None, None, 2),
                (7, "s", "tool", "shortened result", 1, 0, 3, None, "t", 5),
                (8, "s", "user", "synthetic merge", 1, 0, 4, '{"model_only":true}', None, 6),
            ],
        )
    reader = ExternalHistory()
    if parent_reason == "compression":
        with pytest.raises(ExternalHistoryError, match="complete Hermes conversation export"):
            reader.read("hermes", "s", path=str(path))
    else:
        entries = reader.read("hermes", "s", path=str(path)).entries
        assert [entry.content for entry in entries[:2]] == ["prompt", "replacement"]
        assert len(entries) == 3 and "complete result" in entries[2].content


@pytest.mark.parametrize(
    "tail",
    [
        {
            "type": "message",
            "id": "a2",
            "parentId": "u",
            "message": {"role": "assistant", "content": "alternate"},
        },
        {"type": "leaf", "id": "control", "parentId": "a", "targetId": "u"},
        {
            "type": "message",
            "id": "side",
            "parentId": "a",
            "appendMode": "side",
            "message": {"role": "assistant", "content": "other"},
        },
        {
            "type": "message",
            "id": "u",
            "parentId": "a",
            "message": {"role": "assistant", "content": "duplicate"},
        },
    ],
)
def test_openclaw_branch_logs_require_an_active_path(tmp_path: Path, tail: dict[str, Any]) -> None:
    path = tmp_path / "s.jsonl"
    rows = [
        {"type": "session", "id": "s"},
        {
            "type": "message",
            "id": "u",
            "parentId": None,
            "message": {"role": "user", "content": "prompt"},
        },
        {
            "type": "message",
            "id": "a",
            "parentId": "u",
            "message": {"role": "assistant", "content": "answer"},
        },
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    assert len(ExternalHistory().read("openclaw", "s", path=str(path)).entries) == 2
    label = {"type": "label", "id": "label", "parentId": "a", "targetId": "a", "label": "saved"}
    path.write_text("\n".join(json.dumps(row) for row in [*rows, label]), encoding="utf-8")
    assert len(ExternalHistory().read("openclaw", "s", path=str(path)).entries) == 2
    path.write_text("\n".join(json.dumps(row) for row in [*rows, tail]), encoding="utf-8")
    with pytest.raises(ExternalHistoryError, match="branch navigation"):
        ExternalHistory().read("openclaw", "s", path=str(path))
    wrapped = tmp_path / "wrapped.json"
    export = {"session": rows[0], "messages": rows[1:]}
    wrapped.write_text(json.dumps(export), encoding="utf-8")
    assert ExternalHistory().show("openclaw", "s", path=str(wrapped))["total"] == 2
    wrapped.write_text(json.dumps({**export, "messages": [*rows[1:], tail]}), encoding="utf-8")
    with pytest.raises(ExternalHistoryError, match="branch navigation"):
        ExternalHistory().read("openclaw", "s", path=str(wrapped), for_import=True)
    database = tmp_path / "source.db"
    with sqlite3.connect(database) as db:
        db.executescript(
            "CREATE TABLE session_windows (session_id TEXT);"
            "CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT);"
            "INSERT INTO session_windows VALUES ('s');"
        )
        db.executemany(
            "INSERT INTO transcript_events VALUES ('s',?,?)",
            [(i, json.dumps(row)) for i, row in enumerate([*rows, tail])],
        )
    with pytest.raises(ExternalHistoryError, match="branch navigation"):
        ExternalHistory().read("openclaw", "s", path=str(database))


def test_claude_parallel_results_belong_to_their_own_tool_calls(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    calls: list[dict[str, Any]] = [
        {
            "type": "assistant",
            "uuid": key,
            "parentUuid": parent,
            "message": {"content": [{"type": "tool_use", "id": key}]},
        }
        for key, parent in [("a", None), ("b", "a")]
    ]
    results: list[dict[str, Any]] = [
        {
            "type": "user",
            "uuid": key + "-result",
            "parentUuid": key,
            "sourceToolAssistantUUID": key,
            "message": {"content": [{"type": "tool_result", "tool_use_id": key}]},
        }
        for key in ("a", "b")
    ]
    path.write_text("\n".join(map(json.dumps, calls + results)), encoding="utf-8")
    assert ExternalHistory().show("claude-code", "s", path=str(path))["total"] == 4
    combined = {
        **calls[0],
        "message": {"content": [call["message"]["content"][0] for call in calls]},
    }
    second = {**results[1], "parentUuid": "a", "sourceToolAssistantUUID": "a"}
    transcript = [combined, results[0], second]
    path.write_text("\n".join(map(json.dumps, transcript)), encoding="utf-8")
    assert ExternalHistory().show("claude-code", "s", path=str(path))["total"] == 3
    transcript.append({**results[0], "uuid": "duplicate-result"})
    path.write_text("\n".join(map(json.dumps, transcript)), encoding="utf-8")
    with pytest.raises(ExternalHistoryError):
        ExternalHistory().show("claude-code", "s", path=str(path))

    results[0]["message"] = {"content": [{"type": "tool_result", "tool_use_id": "b"}]}
    path.write_text("\n".join(map(json.dumps, calls + results)), encoding="utf-8")
    with pytest.raises(ExternalHistoryError):
        ExternalHistory().show("claude-code", "s", path=str(path))


def test_import_identity_depends_on_content_not_file_mtime(tmp_path: Path) -> None:
    path = tmp_path / "source.json"
    payload: dict[str, Any] = {
        "session": {"id": "s"},
        "messages": [
            {"role": "user", "content": "hello 😀"},
            {"role": "assistant", "content": "reply", "timestamp": True},
            {"role": "user", "content": "again", "timestamp": "2026-12-01T12:00:00+01:72"},
            {"role": "assistant", "content": "done", "timestamp": "2026-12-01T12:00:00z"},
        ],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    reader = ExternalHistory()
    first = reader.read("hermes", "s", path=str(path))
    os.utime(path, (1700000000, 1700000000))
    second = reader.read("hermes", "s", path=str(path))
    assert first.entries[0].timestamp != second.entries[0].timestamp
    assert all(entry.timestamp == "2023-11-14T22:13:20.000000Z" for entry in second.entries[:3])
    assert second.updated_at == first.updated_at == "2026-12-01T12:00:00.000000Z"
    # A Session imported before incremental hashing must still be reused.
    expected = "d7bf7de3c3ea86f3330241d6bbbf36f8eb3a6b22f0cc7fafde35fa9da7fa81c4"
    assert import_metadata(first)["digest"] == import_metadata(second)["digest"] == expected
    payload["messages"][0]["content"] = "changed"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert (
        import_metadata(first)["digest"]
        != import_metadata(reader.read("hermes", "s", path=str(path)))["digest"]
    )
