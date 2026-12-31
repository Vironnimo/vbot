"""Planner guards: every Session read reaches canonical rows through an index.

A read of one Session's history walks its view ranges (own entries plus
inherited lineage segments) by ``(session_key, seq)``; search pushes its
eligible Sessions into both the own and the inherited branch. These tests
capture the statements a read issues and fail on a plan that scans a canonical
table or builds an automatic index.
"""

from __future__ import annotations

import asyncio
import itertools
import re
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from core.chat.messages import ChatMessage, ToolCall
from core.database._connections import readonly_sqlite_uri
from core.runs import RunExecutionOwner
from core.sessions import (
    ArchiveEntryCursor,
    ArchiveEntryFilter,
    ArchiveScope,
    ArchiveTree,
    ChatSessionManager,
    _store_archive,
    _store_archive_backfill,
    _store_archive_purge,
    _store_archive_queries,
    _store_archive_restore,
    _store_catalog,
    _store_change_stats,
    _store_context,
    _store_fts,
    _store_history,
    _store_links,
    _store_mutations,
    _store_owned,
    _store_queries,
    _store_run_history,
    _store_search,
    _store_timeline,
    _store_values,
)
from core.sessions._search_request import SessionSearchRequest
from core.sessions._store_compression import register_session_text
from core.sessions._types import (
    SessionAddress,
    SessionListFilters,
    SessionProjectGrouping,
    SessionReadCursor,
    SessionRunAdmission,
)
from core.sessions.errors import SessionNotFoundError
from core.utils.timestamps import utc_now_timestamp
from tests.core.sessions.history_fixtures import complete_run

_ALIAS = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z_]\w*)(?:\s+AS\s+([A-Za-z_]\w*))?", re.IGNORECASE)
_SEARCH_INDEX = _store_search.SearchIndexView(True, "words", "trigrams")
_TOOL_TEXT = "decodedpayload " + "needle " * 256 + "\n" * (256 * 1024)


class _RecordingConnection:
    """Delegate to one connection and keep each statement for EXPLAIN QUERY PLAN."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        self.statements.append((sql, tuple(params)))
        return self._connection.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


_Statements = list[tuple[str, tuple[Any, ...]]]


def _recording(connection: sqlite3.Connection) -> tuple[sqlite3.Connection, _Statements]:
    """Return a connection that records each statement, and its record."""
    recorder = _RecordingConnection(connection)
    return cast(sqlite3.Connection, recorder), recorder.statements


def _plan(connection: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[str]:
    return [str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + sql, params)]


def _violations(connection: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[str]:
    """Plan steps that scan a canonical table (by name or alias) or build an index."""
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE '%VIRTUAL%'"
        )
    }
    scanned_names = set(tables)
    for table, alias in _ALIAS.findall(sql):
        if table in tables and alias:
            scanned_names.add(alias)
    found = []
    for detail in _plan(connection, sql, params):
        match = re.match(r"SCAN (\w+)", detail)
        if "AUTOMATIC" in detail or (
            match and match.group(1) in scanned_names and "VIRTUAL TABLE" not in detail
        ):
            found.append(detail)
    return found


def _assert_indexed(
    connection: sqlite3.Connection, statements: _Statements, case: object = None
) -> None:
    assert statements, case
    for sql, params in statements:
        assert _violations(connection, sql, params) == [], (case, sql)


def _plans(connection: sqlite3.Connection, statements: _Statements) -> list[str]:
    return [detail for sql, params in statements for detail in _plan(connection, sql, params)]


@pytest.fixture(scope="module")
def history(
    tmp_path_factory: pytest.TempPathFactory, current_session_store_template: Path
) -> Iterator[tuple[SessionAddress, str, sqlite3.Connection]]:
    """Two Sessions and a fork whose history fills every view range kind.

    Each Session has a completed Run with a Tool call, a Compaction checkpoint
    and an edited draft; the fork of "two" inherits that view and adds its own
    entry. Returns the fork's address, the id of an inherited answer and a
    query-only connection: the tests of this module share the history.
    """
    directory = tmp_path_factory.mktemp("query-plans")
    for name in ("data-store.json", "sessions.db"):
        shutil.copy2(current_session_store_template / name, directory)
    manager = ChatSessionManager(directory)
    anchor = ""
    try:
        for session_id in ("one", "two"):
            session = manager.create("agent", session_id=session_id, project_id="project")
            run = session.start_run(f"run-{session_id}")
            question = ChatMessage.user("needle question")
            assistant = ChatMessage.assistant(
                model="test",
                content=None,
                tool_calls=[ToolCall(id="call", name="read", arguments={"path": "x"})],
            )
            run.append_many([question, assistant])
            run.assistant_message_id = assistant.id
            run.append(ChatMessage.tool(tool_call_id="call", name="read", content=_TOOL_TEXT))
            answer = ChatMessage.assistant(
                model="test", content="needle answer", usage={"input_tokens": 50}
            )
            run.append(answer)
            complete_run(
                run,
                ChatMessage.run_summary(
                    run_id=f"run-{session_id}",
                    status="completed",
                    iteration_count=1,
                    timing={
                        "started_at": "2026-09-19T10:00:00Z",
                        "completed_at": "2026-09-19T10:00:01Z",
                        "duration_ms": 1000,
                    },
                ),
            )
            edited = ChatMessage.user("draft")
            session.append_many(
                [
                    ChatMessage.compaction_checkpoint(
                        summary="needle summary", projection=[], compacted_token_count=1
                    ),
                    edited,
                ]
            )
            session.apply_edit(edited.id, [ChatMessage.user("needle follow-up")])
            anchor = answer.id
        fork = asyncio.run(
            manager.fork(
                SessionAddress("project", "agent", "two"),
                target_project_id="project",
                title="needle fork",
            )
        )
        fork.append(ChatMessage.user("needle fork question"))
        manager._store.reconcile_search()
    finally:
        manager.close()
    session_path = directory / "sessions.db"
    connection = sqlite3.connect(readonly_sqlite_uri(session_path), uri=True)
    connection.row_factory = sqlite3.Row
    register_session_text(connection)
    connection.execute(
        f"ATTACH DATABASE ? AS {_store_search.SEARCH_INDEX_SCHEMA}",
        (readonly_sqlite_uri(_store_fts.search_index_path(session_path)),),
    )
    connection.execute("PRAGMA query_only = ON")
    try:
        yield fork.address, anchor, connection
    finally:
        connection.close()


_SEARCH_FILTERS: tuple[dict[str, Any], ...] = (
    {},
    {"roles": ("user",)},
    {"roles": ("user",), "include_subagents": True},
    {"roles": ("user", "assistant"), "since": "2026-01-01T00:00:00Z"},
    {"roles": ("tool",), "until": "2100-01-01T00:00:00Z", "excluded_session_ids": ("one",)},
)


@pytest.mark.parametrize("order", ["relevance", "oldest", "newest"])
@pytest.mark.parametrize("use_fts", [True, False], ids=["fts", "scan"])
def test_scoped_search_pushes_the_eligible_sessions_into_every_branch(
    history, use_fts, order
) -> None:
    address, _anchor, connection = history
    scopes = (
        {"agent_id": "agent", "session_id": address.session_id},
        {"agent_id": "agent"},
        {"agent_id": None},
    )
    # Whole terms use the trigram index, a short term the standard one, and a
    # miss of a Tool-inclusive search falls back to a scan.
    for scope, filters, query in itertools.product(
        scopes, _SEARCH_FILTERS, ("needle", "ne", "absent")
    ):
        recorder, statements = _recording(connection)
        result = _store_search.search(
            recorder,
            SessionSearchRequest(query, project_id="project", order=order, **scope, **filters),
            use_fts=use_fts,
            index=_SEARCH_INDEX if use_fts else None,
        )
        if query == "absent":
            assert result.hits == ()
        _assert_indexed(connection, statements, (scope, filters, query))


def test_inherited_search_hits_are_reported_once_for_the_eligible_fork(history) -> None:
    address, anchor, connection = history
    scoped = _store_search.search(
        connection,
        SessionSearchRequest(
            "needle answer",
            project_id="project",
            agent_id="agent",
            session_id=address.session_id,
            match_mode="phrase",
        ),
        index=_SEARCH_INDEX,
    )
    assert [(hit.message_id, hit.address) for hit in scoped.hits] == [(anchor, address)]
    everywhere = _store_search.search(
        connection,
        SessionSearchRequest(
            "needle answer", project_id="project", agent_id="agent", match_mode="phrase"
        ),
        index=_SEARCH_INDEX,
    )
    # The origin still shows its own entry, so the fork never duplicates it.
    assert sorted(hit.address.session_id for hit in everywhere.hits) == ["one", "two"]


def test_indexed_and_scanned_matches_read_compressed_tool_text(
    history, monkeypatch: pytest.MonkeyPatch
) -> None:
    _address, _anchor, connection = history
    compressed = connection.execute(
        "SELECT COUNT(*) FROM entry_text WHERE content_zstd IS NOT NULL AND content IS NULL"
    ).fetchone()[0]
    assert compressed == 2
    request = SessionSearchRequest(
        "decodedpayload", project_id="project", agent_id="agent", roles=("tool",)
    )
    indexed = _store_search.search(connection, request, index=_SEARCH_INDEX)
    scanned = _store_search.search(connection, request, use_fts=False)
    assert indexed.method == "fts" and scanned.method == "scan"
    assert indexed.rank_revision == _SEARCH_INDEX.standard_rank_revision
    assert len(indexed.hits) == len(scanned.hits) == 2
    assert {hit.message_id for hit in indexed.hits} == {hit.message_id for hit in scanned.hits}
    assert all(hit.text == _TOOL_TEXT for hit in (*indexed.hits, *scanned.hits))

    decode = _store_search.decode_payload
    decoded_sizes: list[int] = []

    def observe(text: str | None, frame: bytes | None) -> str | None:
        decoded = decode(text, frame)
        if frame is not None and decoded is not None:
            decoded_sizes.append(len(decoded))
        return decoded

    monkeypatch.setattr(_store_search, "decode_payload", observe)
    for use_fts, expected in ((True, indexed), (False, scanned)):
        decoded_sizes.clear()
        first = _store_search.search(
            connection,
            replace(request, limit=1),
            use_fts=use_fts,
            index=_SEARCH_INDEX if use_fts else None,
        )
        assert first.hits == expected.hits[:1]
        assert decoded_sizes == [len(_TOOL_TEXT)]

    loaded_groups: list[int] = []
    load = _store_search._Check._payloads

    def observe_group(check: _store_search._Check, keys: list[int]) -> dict[int, sqlite3.Row]:
        loaded_groups.append(len(keys))
        return load(check, keys)

    # Each stored frame exceeds this budget, so every body must be fetched alone.
    monkeypatch.setattr(_store_search, "_CHECK_PAYLOAD_BYTES", 1)
    monkeypatch.setattr(_store_search._Check, "_payloads", observe_group)
    assert _store_search.search(connection, request, index=_SEARCH_INDEX) == indexed
    assert loaded_groups == [1, 1]


def _session_reads(address: SessionAddress, anchor: str) -> dict[str, Callable[[Any], Any]]:
    def snapshot(recorder: Any, *, complete: bool) -> Any:
        return _store_timeline.chat_history_snapshot(
            recorder,
            address,
            limit=3,
            before_message_id=None,
            before_sequence=None,
            expected_generation_id=None,
            excluded_roles=("note", "history_edit"),
            complete_run_segment=complete,
            include_command_statuses=True,
        )()

    return {
        "recall_context": lambda r: _store_context.recall_context(r, address, anchor),
        "rows_since_start": lambda r: _store_history.message_rows_since(r, address, None),
        "snapshot_complete": lambda r: snapshot(r, complete=True),
        "snapshot_bounded": lambda r: snapshot(r, complete=False),
        "status": lambda r: _store_context.status_snapshot(r, address)(),
        "active_user_count": lambda r: _store_history.active_user_message_count(
            r, address, limit=2
        ),
        "tool_result_payload": lambda r: _store_history.tool_result_payload(
            r, address, "res_x", "mcp"
        ),
        "latest_note": lambda r: _store_history.latest_note(r, address, content_prefix="x"),
        "skill_activations": lambda r: _store_history.current_skill_activation_messages(r, address),
        "run_result": lambda r: _store_run_history.run_result(r, address, run_id="run-two")(),
        "run_messages": lambda r: _store_run_history.run_messages(r, address, "run-two"),
        "run_tool_call": lambda r: _store_run_history.run_tool_call(
            r, address, "run-two", "assistant-run-run-two-tool_call-0"
        )(),
        "run_records": lambda r: _store_run_history.run_records(r, address, None),
        "descriptor_sources": lambda r: _store_catalog.descriptor_sources(r, [address])(),
        "reflection_runs": lambda r: _store_run_history.reflection_runs(r, address),
        "review_forks": lambda r: _store_mutations.review_fork_addresses(r, address),
    }


@pytest.mark.parametrize("read", sorted(_session_reads(SessionAddress(None, "a", "b"), "")))
def test_every_session_read_over_a_fork_is_indexed(history, read) -> None:
    address, anchor, connection = history
    recorder, statements = _recording(connection)
    _session_reads(address, anchor)[read](recorder)
    _assert_indexed(connection, statements)


def test_fork_reads_see_the_inherited_view(history) -> None:
    address, anchor, connection = history
    context = _store_context.recall_context(connection, address, anchor)
    assert [item["role"] for item in context] == ["user"]
    snapshot = _store_timeline.chat_history_snapshot(
        connection,
        address,
        limit=None,
        before_message_id=None,
        before_sequence=None,
        expected_generation_id=None,
        excluded_roles=("note", "history_edit"),
        complete_run_segment=True,
    )()
    assert [(run["run_id"], run["complete"]) for run in snapshot.runs] == [("run-two", True)]
    run = _store_run_history.run_result(connection, address, run_id="run-two")()
    assert run is not None and run.assistant is not None and run.assistant.id == anchor


def test_history_context_and_output_measurements_seek_by_role_and_metric(history) -> None:
    address, _anchor, connection = history
    state, ranges = _store_history.current_view(connection, address)
    recorder, statements = _recording(connection)
    context = _store_context.context_batch(recorder, ranges)

    anchor_statements = [(sql, params) for sql, params in statements if "SELECT e.seq FROM" in sql]
    assert any("e.role = 'assistant'" in sql for sql, _ in anchor_statements)
    assert any("e.role = 'compaction_checkpoint'" in sql for sql, _ in anchor_statements)
    recorder, measurement_statements = _recording(connection)
    _store_timeline._latest_output_measurements(recorder, ranges)
    _assert_indexed(connection, measurement_statements)
    for sql, params in anchor_statements:
        assert any("entries_by_role" in detail for detail in _plan(connection, sql, params))
    # A missing measurement must not visit every Assistant step.
    for sql, params in measurement_statements:
        assert any(
            "assistant_by_" in detail and "session_key=?" in detail and "seq>?" in detail
            for detail in _plan(connection, sql, params)
        )
    # Both own spend and the intact inherited Run are point lookups.
    recorder, totals = _recording(connection)
    _store_history.session_usage(recorder, state)
    _store_history.latest_run_usage(recorder, ranges, context)
    assert len(totals) == 2
    assert all("USING INTEGER PRIMARY KEY" in detail for detail in _plans(connection, totals))


def test_tool_result_probe_reads_one_call_by_its_public_id(history) -> None:
    _address, _anchor, connection = history
    address = SessionAddress("project", "agent", "two")
    recorder, statements = _recording(connection)
    assert _store_history.tool_result_persisted(recorder, address, "run-two", "call") is True
    assert _store_history.tool_result_persisted(recorder, address, "run-two", "missing") is False
    _assert_indexed(connection, statements)
    assert any("tool_calls_by_call_id" in detail for detail in _plans(connection, statements))


def test_accessor_target_reads_the_live_generation_and_binding_together(history) -> None:
    address, _anchor, connection = history
    expected = _store_values._require_live(connection, address)["generation_id"]
    recorder, statements = _recording(connection)
    decode = _store_owned.input_target(recorder, address, expected_generation_id=expected)
    assert decode() == (expected, None)
    assert len(statements) == 1
    _assert_indexed(connection, statements)
    assert any("sessions_one_live_address" in detail for detail in _plans(connection, statements))
    with pytest.raises(SessionNotFoundError, match="The original Session is no longer"):
        _store_owned.input_target(connection, address, expected_generation_id="replaced")


def test_existing_addresses_probe_the_live_address_index_in_one_statement(history) -> None:
    address, _anchor, connection = history
    other = SessionAddress("project", "agent", "one")
    missing = SessionAddress(None, "agent", "two")
    recorder, statements = _recording(connection)
    found = _store_catalog.existing_addresses(recorder, [address, other, missing, address])
    assert found == {address, other}
    assert len(statements) == 1
    _assert_indexed(connection, statements)
    assert any("sessions_one_live_address" in detail for detail in _plans(connection, statements))


@pytest.mark.parametrize("project_id", [None, "project"])
def test_subagent_link_reads_probe_their_partial_indexes(history, project_id) -> None:
    _address, _anchor, connection = history
    recorder, statements = _recording(connection)
    assert _store_links.subagent_children(recorder, SessionAddress(project_id, "a", "s")) == []
    assert _store_links.subagent_session(recorder, "sa_missing") is None
    _assert_indexed(connection, statements)
    children_plan, session_plan = (
        " ".join(_plan(connection, sql, params)) for sql, params in statements
    )
    assert "sessions_by_subagent_parent" in children_plan, children_plan
    assert "sessions_by_subagent_id" in session_plan, session_plan

    recorder, statements = _recording(connection)
    addresses = [SessionAddress(project_id, "a", f"session-{index}") for index in range(32)]
    assert _store_links.subagent_child_links(recorder, addresses, strict=True) == {}
    assert _store_links.subagent_links_metadata(recorder, addresses) == {}
    assert _store_links.subagent_parents(recorder, addresses) == {}
    assert len(statements) == 3  # One statement per batch, not per Session.
    _assert_indexed(connection, statements)
    child_plan, busy_plan, parent_plan = (
        " ".join(_plan(connection, sql, args)) for sql, args in statements
    )
    assert "sessions_by_subagent_parent" in child_plan, child_plan
    assert "sessions_one_live_address" in busy_plan, busy_plan
    assert "sessions_one_live_address" in parent_plan, parent_plan


def test_change_totals_resolve_the_whole_tree_with_bounded_indexed_reads(history) -> None:
    address, _anchor, connection = history
    recorder, statements = _recording(connection)
    merged = [SessionAddress("project", "agent", str(index)) for index in range(32)]
    _store_change_stats.session_change_stats(recorder, address, merged, include_files=False)
    # Root, all descendants, then the totals.
    assert len(statements) <= 3
    _assert_indexed(connection, statements)


def test_ephemeral_expiry_reads_its_partial_index(history) -> None:
    _address, _anchor, connection = history
    recorder, statements = _recording(connection)
    assert _store_catalog.expired_ephemeral_addresses(recorder, utc_now_timestamp(), 100) == []
    _assert_indexed(connection, statements)
    assert any(
        "sessions_ephemeral_by_activity" in detail for detail in _plans(connection, statements)
    )


def test_session_point_reads_probe_the_live_address_index(history) -> None:
    address, _anchor, connection = history
    missing = SessionAddress("project", "agent", "missing")
    recorder, statements = _recording(connection)
    assert _store_catalog.exists(recorder, address) is True
    assert _store_catalog.exists(recorder, missing) is False
    assert _store_values._require_live(recorder, address)["session_id"] == address.session_id
    with pytest.raises(SessionNotFoundError):
        _store_values._require_live(recorder, missing)
    details = _plans(connection, statements)
    assert len(details) == len(statements) == 4, details
    assert all(
        re.fullmatch(
            r"SEARCH (sessions|s) USING (COVERING )?INDEX sessions_one_live_address "
            r"\(project_id=\? AND agent_id=\? AND session_id=\?\)",
            detail,
        )
        for detail in details
    ), details


def test_session_owning_agents_read_distinct_ids_from_the_live_address_index(history) -> None:
    _address, _anchor, connection = history
    recorder, statements = _recording(connection)
    agent_ids = _store_catalog.list_agent_ids(recorder, "project", exclude_owner_managed=True)
    assert agent_ids == ["agent"]
    details = _plans(connection, statements)
    assert not [detail for detail in details if detail.startswith("SCAN sessions")], details
    assert not [detail for detail in details if "TEMP B-TREE" in detail], details


def test_all_scope_revision_read_walks_only_the_live_address_index(history) -> None:
    """The background Recall indexer reads every live Session without archived rows or a sort."""
    _address, _anchor, connection = history
    recorder, statements = _recording(connection)
    assert _store_catalog.list_all_history_revisions(recorder)()
    assert _plans(connection, statements) == ["SCAN s USING INDEX sessions_one_live_address"]


def test_delta_read_reads_only_the_entries_after_the_cursor(history) -> None:
    address, _anchor, connection = history
    full = _store_history.message_rows_since(connection, address, None)
    assert full is not None
    last = full.view_rows[-1]
    previous = full.view_rows[-2]
    cursor = SessionReadCursor(
        full.cursor.generation_id,
        full.cursor.history_revision,
        int(last["seq"]),
        str(previous["entry_id"]),
    )
    recorder, statements = _recording(connection)
    delta = _store_history.message_rows_since(recorder, address, cursor)
    assert delta is not None
    assert [int(row["seq"]) for row in delta.view_rows] == [int(last["seq"])]
    assert [int(row["seq"]) for row in delta.audit_rows] == [int(last["seq"])]
    assert delta.inherited_count == 0
    _assert_indexed(connection, statements)


def test_current_delta_cursor_reads_only_the_session_row(history) -> None:
    address, _anchor, connection = history
    full = _store_history.message_rows_since(connection, address, None)
    assert full is not None
    recorder, statements = _recording(connection)
    current = _store_history.message_rows_since(recorder, address, full.cursor)
    assert current is not None
    assert (current.audit_rows, current.view_rows, current.cursor) == ([], [], full.cursor)
    ((sql, _params),) = statements
    assert "entries" not in sql and "metadata_json" not in sql


def test_unchanged_history_cursor_reads_only_the_session_row(history) -> None:
    address, _anchor, connection = history

    def snapshot(recorder: Any, **kwargs: Any) -> Any:
        return _store_timeline.chat_history_snapshot(
            recorder,
            address,
            limit=6,
            before_message_id=None,
            before_sequence=None,
            expected_generation_id=None,
            excluded_roles=("note", "history_edit"),
            complete_run_segment=True,
            **kwargs,
        )()

    full = snapshot(connection)
    state = _store_values._require_live(connection, address)
    recorder, statements = _recording(connection)
    unchanged = snapshot(
        recorder,
        include_command_statuses=True,
        after=(full.generation_id, int(state["next_seq"])),
        skip_unchanged=True,
    )
    assert unchanged.unchanged and unchanged.incremental
    assert unchanged.page.messages == ()
    assert unchanged.after_cursor == full.after_cursor
    assert unchanged.command_statuses == {}
    assert not [sql for sql, _params in statements if "entries" in sql]


def test_owned_run_point_lookups_probe_indexes_not_group_history(manager) -> None:
    binding = manager.create_bound_temporary_session(
        SessionAddress(None, "temporary", "participant"),
        owner_name="owner",
        group_id="group",
        participant_id="peer",
        config={},
    )
    owner = RunExecutionOwner("owner", "group", "peer", binding.generation_id, "epoch")
    for number in range(3):
        manager._store.execution.admit_run(
            binding.address,
            SessionRunAdmission(
                run_id=f"run{number}",
                run_kind="system",
                started_at=utc_now_timestamp(),
                owner=owner,
                input_id=f"input{number}",
            ),
        )
    connection = sqlite3.connect(manager._store.path)
    connection.row_factory = sqlite3.Row
    try:
        recorder, statements = _recording(connection)
        records = _store_owned.owned_runs_by_id(
            recorder, owner_name="owner", group_id="group", run_ids=["run2", "run0"]
        )
        assert sorted(records) == ["run0", "run2"]
        record = _store_owned.owned_run_by_input(recorder, binding.address, "input1")
        assert record is not None and record.run_id == "run1"
        _assert_indexed(connection, statements)
        details = _plans(connection, statements)
        assert any("run_execution_owners_group_run" in detail for detail in details), details
    finally:
        connection.close()


def test_completion_activity_searches_each_scope_by_live_address_index(history) -> None:
    _address, _anchor, connection = history
    recorder, statements = _recording(connection)
    _store_queries.list_completion_activity(recorder, [("project", "agent"), (None, "other")])
    plans = _plans(connection, statements)
    assert any(
        re.match(r"SEARCH s USING INDEX \w+ \(project_id=\? AND agent_id=\?", p) for p in plans
    )
    assert not any(re.match(r"SCAN s\b", plan) for plan in plans)


def test_session_list_reads_follow_the_declared_order_indexes(history) -> None:
    """One scope walks its order index and several the global one; none sorts."""
    _address, _anchor, connection = history

    def plans(read: Callable[[Any], Any]) -> list[str]:
        recorder, statements = _recording(connection)
        read(recorder)
        return [" ".join(_plan(connection, sql, params)) for sql, params in statements]

    def page(scopes: list[tuple[str | None, str]]) -> Callable[[Any], Any]:
        return lambda recorder: _store_queries.list_summaries_page(
            recorder,
            scopes,
            limit=20,
            cursor=None,
            filters=SessionListFilters(include_cron=False),
            required_address=None,
        )()

    (scoped,) = plans(
        lambda recorder: _store_queries.list_summaries(recorder, "project", "agent")()
    )
    scoped_count, scoped_page, *scoped_changes = plans(page([("project", "agent")]))
    global_count, global_page, *_global_changes = plans(
        page([("project", "agent"), (None, "other")])
    )

    assert "sessions_live_scope_order" in scoped
    assert "sessions_live_scope_order" in scoped_page
    assert "sessions_live_global_order" in global_page
    assert "sessions_live_backend_voice_order (<expr>=?)" in scoped_page
    assert "sessions_live_scope_visibility" in scoped_count
    assert "sessions_live_scope_visibility" in global_count
    for index in (
        "run_notifications_session_schedule",
        "entries_by_role",
        "session_accessor_inputs_by_session",
    ):
        assert index in scoped_count and index in scoped_page
    assert "run_notifications_session_chat_eligible" in scoped_page
    assert "run_notifications_session_chat_eligible" not in scoped_count
    # COUNT(DISTINCT) may use a temporary tree for unread work spans within
    # one Session. The list order must still come entirely from the indexes.
    for plan in (scoped, scoped_page, global_page):
        assert not re.search(r"USE TEMP B-TREE FOR .*ORDER BY", plan), plan
    # The page's change totals read only the listed Sessions' Runs and their paths.
    assert scoped_changes and all(
        "SEARCH r USING INDEX runs_by_session" in plan
        or "SEARCH runs USING INDEX runs_by_session" in plan
        for plan in scoped_changes
    )
    assert not [plan for plan in scoped_changes if "SCAN" in plan]

    split = plans(
        lambda recorder: _store_queries.list_summaries_page(
            recorder,
            [("project", "agent"), (None, "other")],
            limit=20,
            cursor=None,
            filters=SessionListFilters(split_pinned=True),
            required_address=None,
        )()
    )
    assert "sessions_live_pinned" in split[2]

    project_count, project_rows, *_ = plans(
        lambda recorder: _store_queries.list_project_page(
            recorder,
            SessionProjectGrouping(("project",), ()),
            "project",
            limit=20,
            cursor=None,
            filters=SessionListFilters(),
        )()
    )
    for plan in (project_count, project_rows):
        assert "sessions_by_working_project" in plan
        assert "SEARCH s USING INTEGER PRIMARY KEY" in plan


def test_payload_reads_start_from_the_payload_id(history) -> None:
    address, _anchor, connection = history
    recorder, statements = _recording(connection)

    _store_history.tool_result_payload(recorder, address, "res_x", "mcp")

    # The view only filters the candidates the id finds; it never drives the read.
    plans = [
        detail for detail in _plans(connection, statements) if "tool_result_payloads" in detail
    ]
    assert plans == ["SEARCH p USING INDEX tool_result_payloads_by_id (payload_id=?)"]


def test_archive_entry_reads_and_transitions_use_their_indexes(manager) -> None:
    """Each archive statement probes the index that names it as its reader."""
    ledger = manager.archive_ledger
    for session_id in ("one", "two"):
        manager.create("agent", session_id=session_id, project_id="project")
    manager.create("agent", session_id="identity")
    live = manager.create("agent", session_id="live").address
    entry = ledger.begin(
        "project",
        subject_id="project",
        project_id="project",
        trees=lambda entry_id: [ArchiveTree(f"archive/entries/{entry_id}/project", "project")],
    )
    ledger.commit_scope(entry.entry_key, ArchiveScope(project_id="project"), cleanup_pending=True)
    with sqlite3.connect(manager._store.path) as connection:
        connection.execute(
            "UPDATE sessions SET state = 'archived', archived_at = ? WHERE session_id = 'identity'",
            (utc_now_timestamp(),),
        )
    connection = sqlite3.connect(manager._store.path)
    connection.row_factory = sqlite3.Row
    try:

        def plans(action: Callable[[sqlite3.Connection], Any], *, scans: str = "") -> list[str]:
            """Run ``action`` rolled back; only a walk of the partial index ``scans`` may scan."""
            connection.execute("SAVEPOINT plan")
            recorder, statements = _recording(connection)
            try:
                action(recorder)
            finally:
                connection.execute("ROLLBACK TO plan")
                connection.execute("RELEASE plan")
            assert statements
            for sql, params in statements:
                violations = _violations(connection, sql, params)
                assert [v for v in violations if not scans or f"INDEX {scans}" not in v] == [], sql
            return _plans(connection, statements)

        filters = {
            "archive_entries_by_archived": ArchiveEntryFilter(),
            "archive_entries_by_kind": ArchiveEntryFilter(kind="project"),
            "archive_entries_by_scope": ArchiveEntryFilter(project_id="project"),
        }
        cursor = ArchiveEntryCursor(utc_now_timestamp(), "arc_zzzz")
        for index, page_filter in filters.items():
            details = plans(
                partial(_store_archive_queries.page, filters=page_filter, cursor=cursor, limit=10)
            )
            assert any(index in detail for detail in details), details
            assert any("archive_entry_trees_by_entry" in detail for detail in details), details
            assert any("archive_entry_sessions_by_entry" in detail for detail in details), details
        assert any(
            "archive_entries_by_subject" in detail
            for detail in plans(
                lambda recorder: _store_archive_queries.newest_entry_id(
                    recorder, "project", "project"
                )
            )
        )
        for after in (None, ledger.entry(entry.entry_id)):
            due = partial(_store_archive_queries.due, before="9999", after=after, limit=10)
            assert any("archive_entries_due" in detail for detail in plans(due))
        assert any(
            "archive_entries_unsettled" in detail
            for detail in plans(_store_archive_queries.unsettled, scans="archive_entries_unsettled")
        )
        assert any(
            "archive_entry_trees" in detail
            for detail in plans(
                lambda recorder: _store_archive_queries.is_recorded(
                    recorder, f"archive/entries/{entry.entry_id}"
                )
            )
        )
        purge = plans(
            lambda recorder: (
                _store_archive_purge.begin_purge(recorder, entry.entry_id),
                _store_archive_purge.purge_next_session(recorder, entry.entry_key),
            )
        )
        assert any("archive_entry_sessions_by_entry" in detail for detail in purge), purge

        def archive_session(recorder: sqlite3.Connection) -> None:
            ref = _store_archive.archive_session(recorder, live, None)
            _store_archive_queries.members(recorder, ref.entry_key, None)
            _store_archive_queries.holds_one_session(recorder, ref.entry_key)
            _store_archive_restore.taken_addresses(recorder, ref.entry_key, session_id="renamed")
            _store_archive_restore.unproven_parent_link_count(recorder, ref.entry_key)

        # Review forks are found from their source, and members from each other.
        archived = plans(archive_session)
        assert any("sessions_by_fork_parent" in detail for detail in archived), archived
        assert any("sessions_by_unproven_parent" in detail for detail in archived), archived
        # Startup repair reads archived rows through the archived-address index only.
        repair = plans(
            _store_archive_backfill.adopt_unrecorded_archived_rows,
            scans="sessions_archived_address",
        )
        assert any("sessions_archived_address" in detail for detail in repair), repair
        # Id allocation still probes archived generations by address.
        allocation = plans(
            lambda recorder: _store_values._allocate_address(
                recorder, SessionAddress("project", "agent", "")
            )
        )
        assert any("sessions_archived_address" in detail for detail in allocation), allocation
    finally:
        connection.close()
