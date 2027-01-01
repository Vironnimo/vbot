"""Import orchestration uses Session and Memory ownership boundaries."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from core.sessions import ChatSessionManager, SessionAddress
from tests.server.rpc_test_support import StubAdapter, make_state, rpc_error, rpc_result


@pytest.mark.asyncio
async def test_external_session_import_is_idempotent_and_readable(tmp_path: Path):
    state = make_state(tmp_path, StubAdapter())
    path = tmp_path / "source.json"
    path.write_text(
        json.dumps(
            {
                "session": {"id": "s", "title": "Previous\ud800work", "cwd": "/old\ud800"},
                "messages": [
                    {"role": "user", "content": "hello\ud800"},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "reasoning"},
                            {"type": "text", "text": "prior answer"},
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    params = {"source": "hermes", "path": str(path), "source_session_id": "s", "agent_id": "coder"}
    result = await rpc_result(state, "external.import_session", **params)
    again = await rpc_result(state, "external.import_session", **params)
    assert again["session_id"] == result["session_id"]
    assert result["entry_count"] == again["entry_count"] == 2
    saved = state.runtime.chat_sessions.get(
        SessionAddress(None, "coder", result["session_id"])
    ).load()
    assert len(saved) == 3
    assert [saved[0].content, saved[-1].content] == ["hello\ufffd", "prior answer"]
    assert saved[0].external_history["raw"]["content"] == "hello\ud800"
    assert all(m.external_history["source"] == "hermes" for m in saved)
    source = json.loads(path.read_text(encoding="utf-8"))
    previous = result["session_id"]
    for field, value in [("title", "source"), ("cwd", "/new"), ("title", "s")]:
        source["session"][field] = value
        path.write_text(json.dumps(source), encoding="utf-8")
        imported = await rpc_result(state, "external.import_session", **params)
        assert imported["session_id"] != previous
        previous = imported["session_id"]
        metadata = state.runtime.chat_sessions.get_metadata(SessionAddress(None, "coder", previous))
        assert metadata["title"] == source["session"]["title"]
        assert metadata["external_import"][field] == value
    error = await rpc_error(
        state, "external.import_session", **{**params, "source_session_id": "missing"}
    )
    assert error["code"] == "external_history_error"


@pytest.mark.asyncio
async def test_opencode_import_keeps_original_sqlite_rows_per_snapshot(tmp_path: Path):
    state = make_state(tmp_path, StubAdapter())
    path = tmp_path / "source.db"
    params = {
        "source": "opencode",
        "source_session_id": "s",
        "path": str(path),
        "agent_id": "coder",
    }
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT,
                                  time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT,
                               time_updated INTEGER, data TEXT);
            INSERT INTO session VALUES ('s');
            INSERT INTO message VALUES ('m', 's', 100, 101, '{"role":"assistant"}');
            INSERT INTO part VALUES ('first', 'm', 102, '{"type":"text","text":"South"}');
        """)
    destinations = []
    for change in (
        None,
        "UPDATE part SET id = 'last'",
        "UPDATE part SET time_updated = 103",
        "UPDATE message SET time_updated = 104",
        """UPDATE part SET data = '{"type":"text","text":"South","id":"embedded"}'""",
    ):
        if change:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(change)
        destination = (await rpc_result(state, "external.import_session", **params))["session_id"]
        assert destination not in destinations
        destinations.append(destination)
        path.touch()
        repeated = await rpc_result(state, "external.import_session", **params)
        assert repeated["session_id"] == destination

    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as sessions:
        rows = []
        for destination in destinations:
            (message,) = sessions.get(SessionAddress(None, "coder", destination)).load()
            assert message.content == "South"
            assert message.external_history is not None
            raw = message.external_history["raw"]
            (part,) = raw["parts"]
            rows.append(
                (
                    part["id"],
                    part["time_updated"],
                    raw["message"]["time_updated"],
                    part["data"].get("id"),
                )
            )
        assert rows == [
            ("first", 102, 101, None),
            ("last", 102, 101, None),
            ("last", 103, 101, None),
            ("last", 103, 104, None),
            ("last", 103, 104, "embedded"),
        ]


@pytest.mark.asyncio
async def test_import_distinguishes_literal_working_directory_from_no_directory(tmp_path: Path):
    state = make_state(tmp_path, StubAdapter())
    path = tmp_path / "source.json"
    params = {"source": "hermes", "path": str(path), "source_session_id": "s"}
    destinations: dict[str, str] = {}
    headers: list[dict[str, str | None]] = [
        {},
        {"cwd": None},
        {"cwd": "None"},
        {"cwd": ""},
        {"cwd": None},
    ]
    for header in headers:
        source = {"id": "s", **header, "messages": [{"role": "user", "content": "hello"}]}
        path.write_text(json.dumps(source), encoding="utf-8")
        expected = header.get("cwd") or ""
        listing = await rpc_result(
            state, "external.list", source="hermes", path=str(path), query="None"
        )
        assert listing["total"] == int(expected == "None")
        assert (await rpc_result(state, "external.show", **params))["cwd"] == expected
        result = await rpc_result(state, "external.import_session", agent_id="coder", **params)
        session_id = result["session_id"]
        assert destinations.setdefault(expected, session_id) == session_id
        address = SessionAddress(None, "coder", session_id)
        assert (
            state.runtime.chat_sessions.get_metadata(address)["external_import"]["cwd"] == expected
        )
    assert len(set(destinations.values())) == 2


@pytest.mark.asyncio
async def test_claude_import_requires_one_conversation_path(tmp_path: Path):
    state = make_state(tmp_path, StubAdapter())
    path = tmp_path / "s.jsonl"
    params = {"source": "claude-code", "source_session_id": "s", "path": str(path)}
    prompt = {"type": "user", "uuid": "u", "parentUuid": None, "message": {"content": "prompt"}}
    north, south = [
        {"type": "assistant", "uuid": name, "parentUuid": "u", "message": {"content": name}}
        for name in ("north", "south")
    ]
    follow = {"type": "user", "uuid": "f", "parentUuid": "north", "message": {"content": "next"}}
    sessions = state.runtime.chat_sessions
    before = [s.id for s in sessions.list("coder")]
    for answers in ([north, south], [south, north], [north]):
        rows = [prompt, *answers, follow]
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        if len(answers) == 2:
            assert (await rpc_error(state, "external.show", **params))[
                "code"
            ] == "external_history_error"
            error = await rpc_error(state, "external.import_session", agent_id="coder", **params)
            assert error["code"] == "external_history_error"
            assert [s.id for s in sessions.list("coder")] == before
        else:
            result = await rpc_result(state, "external.import_session", agent_id="coder", **params)
            saved = sessions.get(SessionAddress(None, "coder", result["session_id"])).load()
            assert [m.content for m in saved] == ["prompt", "north", "next"]


@pytest.mark.asyncio
async def test_directory_import_requires_an_unambiguous_source(tmp_path: Path, monkeypatch):
    state = make_state(tmp_path, StubAdapter())
    folder = tmp_path / "exports"
    folder.mkdir()
    first, second = folder / "a.json", folder / "b.json"
    for export in (first, second):
        export.write_text(
            json.dumps({"id": "s", "messages": [{"role": "user", "content": export.stem}]}),
            encoding="utf-8",
        )
    params = {
        "source": "hermes",
        "path": str(folder),
        "source_session_id": "s",
        "agent_id": "coder",
    }
    initial = [s.id for s in state.runtime.chat_sessions.list("coder")]
    original = Path.open

    def unavailable(path, *args, **kwargs):
        if path == first:
            raise PermissionError(first)
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", unavailable)
        error = await rpc_error(state, "external.import_session", **params)
        assert error["code"] == "external_history_error" and first.as_posix() in error["message"]
        assert [s.id for s in state.runtime.chat_sessions.list("coder")] == initial
        imported = await rpc_result(
            state, "external.import_session", **{**params, "path": str(second)}
        )
        saved = state.runtime.chat_sessions.get(
            SessionAddress(None, "coder", imported["session_id"])
        ).load()
        assert [m.content for m in saved] == ["b"]
    assert (await rpc_error(state, "external.import_session", **params))[
        "code"
    ] == "external_history_error"
    first.unlink()
    assert (await rpc_result(state, "external.import_session", **params))["session_id"] == imported[
        "session_id"
    ]


@pytest.mark.asyncio
async def test_memory_import_preserves_original_deduplicates_and_refuses_over_budget(
    tmp_path: Path,
):
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents.update("coder", workspace=str(tmp_path / "workspace"))
    path = tmp_path / "source.md"
    original = b"\xef\xbb\xbf# Original\r\n\r\nA long source document.\r\n\r\nOther facts."
    path.write_bytes(original)
    source = "claude-code"
    params = {
        "source": source,
        "path": str(path),
        "agent_id": "coder",
        "scope": "agent",
        "entries": ["Keep this fact.", "Keep this fact."],
    }
    preview = await rpc_result(state, "external.memories", source=source, path=str(path))
    digest = preview["items"][0]["digest"]
    assert digest == hashlib.sha256(original).hexdigest()
    changed = original.replace(b"\r\n", b"\n")
    path.write_bytes(changed)
    before = await rpc_result(state, "memory.list", agent_id="coder")
    error = await rpc_error(state, "memory.import", **params, expected_digest=digest)
    assert error["code"] == "external_memory_changed"
    assert await rpc_result(state, "memory.list", agent_id="coder") == before
    assert not (tmp_path / "workspace" / "memory-sources").exists()
    path.write_bytes(original)
    first = await rpc_result(state, "memory.import", **params, expected_digest=digest)
    again = await rpc_result(state, "memory.import", **params)
    assert (
        first["entries"]
        == again["entries"]
        == [{"id": 1, "scope": "agent", "content": "Keep this fact."}]
    )
    copied = tmp_path / "workspace" / "memory-sources" / source / f"{digest}.md"
    assert first["source_path"] == again["source_path"] == str(path)
    assert first["saved_source_path"] == again["saved_source_path"] == copied.as_posix()
    assert copied.read_bytes() == path.read_bytes() == original
    implicitly_selected = await rpc_result(
        state, "memory.import", **{**params, "scope": "user", "entries": None}
    )
    assert [entry["content"] for entry in implicitly_selected["entries"]] == [
        "# Original",
        "A long source document.",
        "Other facts.",
    ]
    before = await rpc_result(state, "memory.list", agent_id="coder")
    path.write_bytes(changed)
    error = await rpc_error(
        state, "memory.import", **{**params, "entries": ["a" * 1900, "b" * 1900, "c" * 1900]}
    )
    assert error["code"] == "domain_error"
    assert await rpc_result(state, "memory.list", agent_id="coder") == before
    assert list(copied.parent.iterdir()) == [copied]


@pytest.mark.asyncio
@pytest.mark.parametrize(("fence", "newline"), [("```", "\n"), ("~~~", "\r\n")])
async def test_memory_import_preserves_operators_inside_fenced_facts(
    tmp_path: Path, fence: str, newline: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    path = tmp_path / "source.md"
    params = {"source": "hermes", "path": str(path), "agent_id": "coder", "scope": "agent"}
    ids = set()
    for operator in ("-", "*"):
        block = [fence, "10", "", operator + " 2", fence]
        nested = ["    " + line for line in block]
        text = newline.join([*block, "- script:", *nested, "- first", "* second"])
        path.write_bytes(text.encode())
        imported = await rpc_result(state, "memory.import", **params)
        entries = imported["entries"]
        assert [entry["content"] for entry in entries] == [
            f"{fence} 10 {operator} 2 {fence}",
            f"script: {fence} 10 {operator} 2 {fence}",
            "first",
            "second",
        ]
        ids.add(entries[0]["id"])
    assert len(ids) == 2
    edited = await rpc_result(state, "memory.import", **params, entries_text=text.replace("2", "3"))
    assert edited["entries"][0]["content"] == f"{fence} 10 * 3 {fence}"
    failure = await rpc_error(
        state, "memory.import", **params, entries=["other"], entries_text=text
    )
    assert failure["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_memory_import_preserves_facts_when_the_source_copy_cannot_be_saved(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    workspace = tmp_path / "workspace"
    state.runtime.agents.update("coder", workspace=str(workspace))
    workspace.mkdir(exist_ok=True)
    blocked = workspace / "memory-sources"
    blocked.write_text("existing file", encoding="utf-8")
    path = tmp_path / "source.md"
    path.write_text("Original source.", encoding="utf-8")
    before = await rpc_result(state, "memory.list", agent_id="coder")

    error = await rpc_error(
        state,
        "memory.import",
        source="claude-code",
        path=str(path),
        agent_id="coder",
        scope="agent",
        entries=["New fact."],
    )

    assert error["code"] == "domain_error"
    assert await rpc_result(state, "memory.list", agent_id="coder") == before
    assert blocked.read_text(encoding="utf-8") == "existing file"
