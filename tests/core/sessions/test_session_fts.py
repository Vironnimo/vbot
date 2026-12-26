"""Canonical Session search behavior with and without its disposable index."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.chat import ChatMessage
from core.chat.content_blocks import MediaBlock
from core.chat.messages import ToolCall
from core.runs import RunKind
from core.sessions import ChatSessionManager, SessionAddress, _store_fts, _store_search
from core.sessions.schema import FTS_TABLE
from tests.core.sessions.history_fixtures import admit_run, append_tool_fixture, seed_history

pytestmark = pytest.mark.usefixtures("controlled_index")


@pytest.fixture
def manager(indexed_manager: ChatSessionManager) -> ChatSessionManager:
    return indexed_manager


def _ready(manager: ChatSessionManager) -> None:
    manager._store.reconcile_search()
    assert manager.is_fts_available()


def test_search_without_trigram_support_keeps_word_and_substring_semantics(
    manager: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def standard_only(connection: sqlite3.Connection) -> None:
        connection.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
            "content, search_text, content='', contentless_delete=1, tokenize='ascii')"
        )

    monkeypatch.setattr(_store_fts, "_ensure_tables", standard_only)
    message = ChatMessage.user("AI standard index needle")
    manager.create("agent", session_id="no-trigram").append(message)
    _ready(manager)

    long = manager.search_messages(
        "needl", project_id=None, agent_id="agent", roles=("user", "assistant")
    )
    short = manager.search_messages(
        "AI", project_id=None, agent_id="agent", roles=("user", "assistant")
    )
    assert (long.method, long.fallback_reason) == ("scan", "fts_unavailable")
    assert [hit.message_id for hit in long.hits] == [message.id]
    assert short.method == "fts"
    assert [hit.message_id for hit in short.hits] == [message.id]
    assert manager.fts_health().state == "healthy"


def test_timeline_any_term_keeps_matches_of_each_alternative(manager: ChatSessionManager) -> None:
    session = manager.create("agent", session_id="timeline")
    session.append_many([ChatMessage.user("needle"), ChatMessage.user("an alternative")])
    _ready(manager)

    for query, method, roles in (
        ("needle alternative", "fts", ("user", "assistant")),
        ("needle an", "scan", ("user", "assistant")),
        ("needl ltern", "fts", None),
    ):
        result = manager.search_messages(
            query,
            project_id=None,
            agent_id="agent",
            session_id=session.id,
            match_mode="any_term",
            timeline_only=True,
            roles=roles,
        )
        assert {hit.text for hit in result.hits} == {"needle", "an alternative"}
        assert result.method == method


@pytest.mark.parametrize(("query", "method"), [("alpha beta", "fts"), ("ab cd", "scan")])
def test_fts_phrase_matches_across_line_breaks(
    manager: ChatSessionManager, query: str, method: str
) -> None:
    session = manager.create("agent", session_id="phrase")
    match = ChatMessage.user("z" + query.replace(" ", "\n\t") + "x")
    reversed_words = ChatMessage.user(" ".join(reversed(query.split())))
    session.append_many([match, reversed_words])
    _ready(manager)

    result = manager.search_messages(
        query, project_id=None, agent_id="agent", roles=("user",), match_mode="phrase"
    )
    assert [hit.message_id for hit in result.hits] == [match.id]
    assert result.method == method


@pytest.mark.parametrize("use_fts", [True, False])
def test_only_conversation_text_is_searchable(manager: ChatSessionManager, use_fts: bool) -> None:
    session = manager.create("agent", session_id="narrow")
    call = ToolCall(id="call-one", name="bash", arguments={"command": "echo argneedle"})
    message = ChatMessage.assistant(
        model="model", content=None, reasoning="reasonneedle", tool_calls=[call]
    )
    system = ChatMessage.system("systemneedle", model="model")
    note = ChatMessage.note("noteneedle")
    visible = ChatMessage.user("visible question")
    voice = ChatMessage.user(
        [MediaBlock("media", "att_voice", "voice.ogg", "audio/ogg", transcription="voiceneedle")]
    )
    session.append_many([system, note, visible, voice, message])
    if use_fts:
        _ready(manager)

    def search(query: str):
        return manager.search_messages(
            query,
            project_id=None,
            agent_id="agent",
            use_fts=use_fts,
        )

    assert message in session.load()
    for query in ("reasonneedle", "argneedle", "systemneedle", "noteneedle"):
        assert search(query).hits == ()
    for query, wanted in (("visible", visible), ("voiceneedle", voice)):
        result = search(query)
        assert result.method == ("fts" if use_fts else "scan")
        assert [hit.message_id for hit in result.hits] == [wanted.id]


def test_fts_search_preserves_same_message_id_in_distinct_sessions(
    manager: ChatSessionManager,
) -> None:
    shared_id = "same-message-id"
    for session_id in ("one", "two"):
        message = ChatMessage(
            id=shared_id,
            timestamp="2026-05-01T12:00:00Z",
            role="user",
            content=f"shared searchable {session_id}",
        )
        manager.create("agent", session_id=session_id).append(message)
    _ready(manager)

    result = manager.search_messages(
        "shared", project_id=None, agent_id="agent", match_mode="all_terms"
    )
    assert result.method == "fts"
    assert {(hit.address.session_id, hit.message_id) for hit in result.hits} == {
        ("one", shared_id),
        ("two", shared_id),
    }


@pytest.mark.parametrize("use_fts", [True, False])
def test_fts_and_canonical_search_apply_explicit_result_bounds(
    manager: ChatSessionManager, use_fts: bool
) -> None:
    session = manager.create("agent", session_id="bounded")
    session.append_many([ChatMessage.user(f"bounded needle {index}") for index in range(20)])
    if use_fts:
        _ready(manager)
    result = manager.search_messages(
        "needle", project_id=None, agent_id="agent", limit=7, use_fts=use_fts
    )
    assert result.method == ("fts" if use_fts else "scan")
    assert len(result.hits) == 7


def test_short_fts_terms_keep_their_own_word_boundaries(manager: ChatSessionManager) -> None:
    for owner, text in (
        ("mixed", "DB migrations"),
        ("short", "DB Straße#"),
        ("symbol", "C#"),
        ("long", "ADB premigrations"),
        ("other", "ADB"),
        ("emoji", "Plan🤖AI🧠"),
        ("combining", "e\u0301AI"),
        ("punctuated", "🤖A"),
        ("nul", "null\0term exemplar"),
    ):
        manager.create("agent", session_id=owner).append(ChatMessage.user(text))

    queries = [
        ("DB", "all_terms", "fts", {"mixed", "short"}),
        ("DB migration", "all_terms", "fts", {"mixed"}),
        ("DB migration", "any_term", "fts", {"mixed", "short", "long"}),
        ("db STRASS", "all_terms", "fts", {"short"}),
        ("#", "all_terms", "scan", {"short", "symbol"}),
        ("DB #", "all_terms", "fts", {"short"}),
        ("DB #", "any_term", "scan", {"mixed", "short", "symbol"}),
        ("AI", "all_terms", "fts", {"emoji", "combining"}),
        ("🤖A", "all_terms", "fts", {"punctuated"}),
        ("null\0term", "all_terms", "scan", {"nul"}),
        ("null\0term exemplar", "all_terms", "fts", {"nul"}),
        ("null\0term AI", "any_term", "scan", {"nul", "emoji", "combining"}),
    ]
    for indexed in (False, True):
        if indexed:
            _ready(manager)
        for query, mode, method, expected in queries:
            result = manager.search_messages(
                query,
                match_mode=mode,
                roles=("user", "assistant"),
                project_id=None,
                agent_id="agent",
            )
            case = (query, mode, indexed)
            assert result.method == (method if indexed else "scan"), case
            assert {hit.address.session_id for hit in result.hits} == expected, case
    assert manager.is_fts_available() and manager.fts_health().available


def test_healthy_fts_null_result_does_not_fall_back_to_canonical_scan(
    manager: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager.create("agent", session_id="no-match").append(ChatMessage.user("present text"))
    _ready(manager)

    def fail_scan(*_args: object) -> None:
        pytest.fail("healthy FTS null results must not scan canonical rows")

    monkeypatch.setattr(_store_search, "_scan_candidates", fail_scan)
    result = manager.search_messages(
        "absent",
        project_id=None,
        agent_id="agent",
        roles=("user", "assistant", "error", "compaction_checkpoint"),
    )
    assert (result.hits, result.complete, result.method) == ((), True, "fts")


def test_fts_candidate_filters_apply_before_the_result_limit(manager: ChatSessionManager) -> None:
    excluded = manager.create("agent", session_id="excluded")
    included = manager.create("agent", session_id="included")
    excluded.append(ChatMessage.assistant(model="model", content="needle needle needle"))
    included_message = ChatMessage.user("needle")
    included_error = ChatMessage.error("provider", "needle")
    included.append_many([included_message, included_error])
    _ready(manager)

    for roles in (("user",), ("error",), ("user", "error")):
        result = manager.search_messages(
            "needle",
            project_id=None,
            agent_id="agent",
            roles=roles,
            excluded_session_ids=("excluded",),
            limit=len(roles),
        )
        expected = {
            ("included", message.id)
            for message in (included_message, included_error)
            if message.role in roles
        }
        assert result.method == "fts"
        assert {(row.address.session_id, row.message_id) for row in result.hits} == expected, roles


def test_history_edit_and_fork_search_use_the_current_view(manager: ChatSessionManager) -> None:
    session = manager.create("agent", session_id="edited")
    original = ChatMessage.user("obsolete needle")
    tail = ChatMessage.assistant(model="model", content="obsolete tail needle")
    session.append_many([original, tail])
    _ready(manager)
    replacement = ChatMessage.user("replacement text")
    session.apply_edit(original.id, [replacement])
    forked = asyncio.run(manager.fork(session.address, target_agent_id="reviewer"))
    _ready(manager)

    assert session.load_active() == [replacement]
    assert [message.id for message in session.load() if message.role != "history_edit"] == [
        original.id,
        tail.id,
        replacement.id,
    ]
    obsolete = manager.search_messages(
        "needle", project_id=None, agent_id="agent", roles=("user", "assistant")
    )
    assert (obsolete.hits, obsolete.method) == ((), "fts")
    inherited = manager.search_messages(
        "replacement", project_id=None, agent_id="reviewer", session_id=forked.id
    )
    assert inherited.method == "fts"
    assert [(hit.address, hit.message_id) for hit in inherited.hits] == [
        (forked.address, replacement.id)
    ]


def test_session_delete_and_history_edit_keep_exact_search_coverage(
    manager: ChatSessionManager,
) -> None:
    seeded = {}
    for session_id in ("kept", "removed"):
        messages = [
            ChatMessage.user(f"Straße alpha needle question {session_id}"),
            ChatMessage.assistant(model="model", content=f"alpha needle answer {session_id}"),
            ChatMessage.tool(
                tool_call_id=f"call-{session_id}",
                name="read",
                content='{"ok": true, "data": "tool needle payload"}',
            ),
            ChatMessage.user(f"beta needle follow-up {session_id}"),
            ChatMessage.assistant(model="model", content=f"beta needle reply {session_id}"),
        ]
        seeded[session_id] = messages
        seed_history(manager.create("agent", session_id=session_id), messages)
    _ready(manager)
    kept = manager.get(SessionAddress(project_id=None, agent_id="agent", session_id="kept"))
    kept.apply_edit(seeded["kept"][3].id, [ChatMessage.user("gamma replacement")])
    manager.delete(SessionAddress(project_id=None, agent_id="agent", session_id="removed"))
    _ready(manager)

    assert manager.fts_health().state == "healthy"
    result = manager.search_messages(
        "needle", project_id=None, agent_id="agent", roles=("user", "assistant", "tool")
    )
    assert result.method == "fts"
    assert {(hit.address.session_id, hit.message_id) for hit in result.hits} == {
        ("kept", message.id) for message in seeded["kept"][:3]
    }


@pytest.mark.parametrize("missing", ["entries_fts", "entries_fts_docsize"])
def test_damaged_sidecar_does_not_block_canonical_deletion(
    manager: ChatSessionManager, tmp_path: Path, missing: str
) -> None:
    doomed = manager.create("agent", session_id="doomed")
    kept = manager.create("agent", session_id="kept")
    doomed.append(ChatMessage.user("indexed words"))
    message = ChatMessage.user("kept indexed phrase")
    kept.append(message)
    _ready(manager)
    path = tmp_path / "session-search.db"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f"DROP TABLE {missing}")

    assert manager.fts_health().state == "degraded"
    assert not manager.is_fts_available()
    manager.delete(doomed.address)
    assert not manager.exists(doomed.address)
    assert kept.load_active() == [message]
    result = manager.search_messages("indexed", project_id=None, agent_id="agent")
    assert result.method == "scan"
    assert [hit.message_id for hit in result.hits] == [message.id]
    _ready(manager)
    assert manager.fts_health().state == "healthy"


@pytest.mark.parametrize("damaged", [True, False], ids=["corrupt", "busy"])
def test_failed_index_search_falls_back_and_rebuilds_only_for_damage(
    manager: ChatSessionManager, monkeypatch: pytest.MonkeyPatch, damaged: bool
) -> None:
    message = ChatMessage.user("scanned fallback words")
    manager.create("agent", session_id="fallback").append(message)
    _ready(manager)
    generation = manager.fts_health().generation

    def fail(*_args: object, **_kwargs: object) -> Any:
        if damaged:
            error = sqlite3.DatabaseError("database disk image is malformed")
            error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT_VTAB
        else:
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    with monkeypatch.context() as fault:
        fault.setattr(_store_search, "_fts_candidates", fail)
        result = manager.search_messages("fallback", project_id=None, agent_id="agent")
    assert (result.method, result.fallback_reason) == ("scan", "fts_error")
    assert [hit.message_id for hit in result.hits] == [message.id]
    _ready(manager)
    assert (manager.fts_health().generation != generation) is damaged


@pytest.mark.parametrize(
    "stored_version",
    [str(_store_fts.INDEX_VERSION - 1), str(_store_fts.INDEX_VERSION + 1), None],
    ids=["older", "newer", "missing"],
)
def test_search_rebuilds_an_incompatible_disposable_version(
    tmp_path: Path, stored_version: str | None
) -> None:
    message = ChatMessage.user("visible needle")
    with closing(ChatSessionManager(tmp_path)) as manager:
        manager.create("agent", session_id="version").append(message)
        _ready(manager)
        generation = manager.fts_health().generation

    with closing(sqlite3.connect(tmp_path / "session-search.db")) as connection, connection:
        if stored_version is None:
            connection.execute("DELETE FROM kernel_meta WHERE key = 'projection_version'")
        else:
            connection.execute(
                "UPDATE kernel_meta SET value = ? WHERE key = 'projection_version'",
                (stored_version,),
            )

    with closing(ChatSessionManager(tmp_path)) as manager:
        result = manager.search_messages("needle", project_id=None, agent_id="agent")
        assert result.method == "scan"
        assert [hit.message_id for hit in result.hits] == [message.id]
        _ready(manager)
        assert manager.fts_health().generation != generation
        result = manager.search_messages("needle", project_id=None, agent_id="agent")
        assert result.method == "fts"
        assert [hit.message_id for hit in result.hits] == [message.id]


@pytest.mark.parametrize(
    ("field", "value"),
    [("scanned", "not an integer"), ("standard_rank_revision", 123), ("delta_entry", 2**64)],
)
def test_malformed_sidecar_progress_cannot_hide_canonical_matches(
    manager: ChatSessionManager, tmp_path: Path, field: str, value: object
) -> None:
    message = ChatMessage.user("canonical fallback phrase")
    manager.create("agent", session_id="malformed").append(message)
    _ready(manager)
    with closing(sqlite3.connect(tmp_path / "session-search.db")) as connection, connection:
        state = json.loads(
            connection.execute("SELECT state_json FROM search_projection").fetchone()[0]
        )
        state[field] = value
        connection.execute("UPDATE search_projection SET state_json = ?", (json.dumps(state),))

    assert not manager.is_fts_available()
    result = manager.search_messages("canonical", project_id=None, agent_id="agent")
    assert (result.method, result.fallback_reason) == ("scan", "fts_error")
    assert [hit.message_id for hit in result.hits] == [message.id]
    _ready(manager)
    assert manager.fts_health().state == "healthy"


@pytest.mark.parametrize("use_fts", [True, False])
def test_time_filters_compare_exact_instants_across_timestamp_encodings(
    manager: ChatSessionManager, use_fts: bool
) -> None:
    session = manager.create("agent", session_id="instant-boundary")

    def at(label: str, timestamp: str) -> ChatMessage:
        return ChatMessage(
            id=f"boundary-{label}", timestamp=timestamp, role="user", content=f"boundary {label}"
        )

    before = at("before", "2026-05-01T12:00:00.249999Z")
    equivalent = [
        at("z", "2026-05-01T12:00:00.250Z"),
        at("utc", "2026-05-01T12:00:00.250000+00:00"),
        at("short", "2026-05-01T12:00:00.25+00:00"),
    ]
    after = at("after", "2026-05-01T12:00:00.250001Z")
    session.append_many([before, *equivalent, after])
    if use_fts:
        _ready(manager)
    for since, until in (
        ("2026-05-01T12:00:00.250Z", "2026-05-01T12:00:00.250Z"),
        ("2026-05-01T14:00:00.250+02:00", "2026-05-01T12:00:00.250000+00:00"),
    ):
        result = manager.search_messages(
            "boundary",
            project_id=None,
            agent_id="agent",
            since=since,
            until=until,
            use_fts=use_fts,
        )
        assert result.method == ("fts" if use_fts else "scan")
        assert {hit.message_id for hit in result.hits} == {message.id for message in equivalent}
        assert {hit.timestamp for hit in result.hits} == {"2026-05-01T12:00:00.250000Z"}


def test_fts_query_folds_index_and_query_together(manager: ChatSessionManager) -> None:
    message = ChatMessage.user("Die Straße ist lang")
    manager.create("agent", session_id="unicode").append(message)
    _ready(manager)
    for query in ("Straße", "STRASSE"):
        result = manager.search_messages(
            query, project_id=None, agent_id="agent", session_id="unicode", roles=("user",)
        )
        assert result.method == "fts"
        assert [hit.message_id for hit in result.hits] == [message.id], query


@pytest.mark.parametrize("use_fts", [True, False])
def test_search_admits_only_recall_visible_sessions(
    manager: ChatSessionManager, use_fts: bool
) -> None:
    visibility = {
        "ordinary": (RunKind.USER,),
        "calendar": (RunKind.CALENDAR,),
        "delegated": (RunKind.SUBAGENT,),
        "reflection": (RunKind.USER, RunKind.REFLECTION),
        "system": (RunKind.SYSTEM,),
    }
    for session_id, run_kinds in visibility.items():
        session = manager.create("agent", session_id=session_id)
        session.append(ChatMessage.user(f"visible needle {session_id}"))
        for run_kind in run_kinds:
            asyncio.run(admit_run(manager, session.address, run_kind))
    manager.create("agent", session_id="ephemeral", metadata={"ephemeral": True}).append(
        ChatMessage.user("visible needle")
    )
    if use_fts:
        _ready(manager)

    def searched(**options: Any) -> set[str]:
        result = manager.search_messages(
            "needle",
            project_id=None,
            agent_id="agent",
            roles=("user",),
            use_fts=use_fts,
            **options,
        )
        assert result.method == ("fts" if use_fts else "scan")
        return {hit.address.session_id for hit in result.hits}

    assert searched() == {"ordinary", "calendar"}
    assert searched(include_subagents=True) == {"ordinary", "calendar", "delegated"}
    assert searched(include_subagents=True, excluded_session_ids=("calendar",)) == {
        "ordinary",
        "delegated",
    }
    for session_id in ("ephemeral", "delegated", "reflection"):
        assert searched(session_id=session_id) == set()
        assert searched(session_id=session_id, timeline_only=True) == {session_id}
    with pytest.raises(ValueError):
        searched(timeline_only=True)


@pytest.mark.parametrize(
    "activity", ["recall-result", "programmatic-tool", "programmatic-assistant"]
)
def test_search_skips_persisted_nonconversation_activity(
    manager: ChatSessionManager, activity: str
) -> None:
    session = manager.create("agent", session_id="tools")
    if activity == "programmatic-assistant":
        artifact = replace(
            ChatMessage.assistant(model="test", content="needle intermediate"),
            programmatic=True,
            parent_tool_call_id="call-code",
        )
        ordinary = ChatMessage.assistant(model="test", content="needle answer")
        session.append_many([artifact, ordinary])
    else:
        artifact = ChatMessage.tool(
            tool_call_id="call-search", name="session_search", content='{"items": ["needle"]}'
        )
        if activity == "programmatic-tool":
            artifact = replace(
                artifact, name="read", programmatic=True, parent_tool_call_id="call-code"
            )
        ordinary = ChatMessage.tool(
            tool_call_id="call-read", name="read", content="needle in a file"
        )
        append_tool_fixture(session, artifact)
        append_tool_fixture(session, ordinary)
    assert artifact in session.load()
    for use_fts in (False, True):
        if use_fts:
            _ready(manager)
        result = manager.search_messages(
            "needle", project_id=None, agent_id="agent", roles=(ordinary.role,), use_fts=use_fts
        )
        assert result.method == ("fts" if use_fts else "scan")
        assert [hit.message_id for hit in result.hits] == [ordinary.id]
        assert result.hits[0].text == ordinary.content
