"""Session lists, completion activity, recall visibility and review summaries."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from typing import Any

import pytest

from core.chat import ChatMessage
from core.chat.messages import MessageSender
from core.prompts.pinned_context import PINNED_MEMORY_FILES_SLOT, PINNED_SKILL_CATALOG_SLOT
from core.runs import Run, RunKind
from core.sessions import (
    ARCHIVE_KIND_PROJECT,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_SESSION_META_KEY,
    ArchiveScope,
    SessionAddress,
    SessionListFilters,
    SessionListPage,
    SessionProjectGrouping,
    _store_decode,
)
from core.sessions.errors import SessionNotFoundError
from core.utils.timestamps import canonical_timestamp
from tests.core.sessions.history_fixtures import (
    admit_run,
    complete_run,
    settle_run,
)
from tests.core.sessions.sessions_test_support import _address


def _classify(manager, address: SessionAddress, metadata: Any) -> None:
    """Write list metadata and Run kinds the way their owners do.

    A Run kind this version does not know is written directly, as a newer vBot
    sharing the database would.
    """
    metadata = dict(metadata)
    run_kinds = metadata.pop("run_kinds", [])
    if metadata:
        manager.set_metadata(address, metadata)
    known = {kind.value for kind in RunKind}
    for run_kind in run_kinds:
        if run_kind in known:
            asyncio.run(admit_run(manager, address, RunKind(run_kind)))
            continue
        with sqlite3.connect(manager._store.path) as connection:
            connection.execute(
                "INSERT INTO session_run_kinds (session_key, run_kind) "
                "SELECT session_key, ? FROM sessions WHERE project_id = ? AND agent_id = ? "
                "AND session_id = ? AND state = 'live'",
                (run_kind, address.project_id or "", address.agent_id, address.session_id),
            )


# Every terminal status is reported alike; a Project scope must not leak across.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "project_id"), [("completed", None), ("interrupted", "project-one")]
)
async def test_reflection_runs_restore_only_own_review_summaries(
    manager, monkeypatch, status, project_id
):
    source = manager.create("coder", session_id="source", project_id=project_id)

    def summary(run_id, result):
        return ChatMessage.run_summary(
            run_id=run_id,
            status=result,
            iteration_count=1,
            timing={
                "started_at": "2026-09-05T10:00:00+00:00",
                "completed_at": "2026-09-05T10:00:01+00:00",
                "duration_ms": 1000,
            },
        )

    async def run(session, run_id, run_kind, result):
        admitted = Run(
            run_id=run_id,
            agent_id=session.address.agent_id,
            session_id=session.id,
            project_id=session.address.project_id,
            run_kind=run_kind,
        )
        await manager.start_run(admitted)
        complete_run(session.for_run(run_id), summary(run_id, result))
        return admitted

    await run(source, "inherited", RunKind.USER, "completed")
    fork = await manager.fork(
        source.address, target_project_id=project_id, run_kind=RunKind.MEMORY_REFLECTION
    )
    # A classified fork with only inherited summaries must not fabricate a result.
    assert source.reflection_runs() == []
    reviews = [await run(fork, "review", RunKind.MEMORY_REFLECTION, status)]
    if status == "interrupted":
        # Both attempts can own learning changes and need a row for undo.
        reviews.append(await run(fork, "retry", RunKind.MEMORY_REFLECTION, "completed"))
    # Later user work inside the review Session must not replace its review result.
    await run(fork, "later-user", RunKind.USER, "completed")
    other = manager.create("coder", session_id="other", project_id=project_id)
    other_fork = await manager.fork(other.address, target_project_id=project_id)
    await run(other_fork, "other-review", RunKind.SKILL_REFLECTION, "completed")
    # A fork into another Agent does not review this Session for its Agent.
    elsewhere = await manager.fork(
        source.address, target_agent_id="reviewer", target_project_id=project_id
    )
    await run(elsewhere, "elsewhere-review", RunKind.MEMORY_REFLECTION, "completed")
    other_scope = manager.create("coder", session_id="source", project_id="different-project")

    def forbid_history(*args, **kwargs):
        raise AssertionError("Reflection recovery must not reconstruct chat content")

    moved = SessionAddress("moved-project", "new-agent", source.id)
    await manager.move(source.address, moved)
    manager.create("coder", session_id="source", project_id=project_id)
    with pytest.raises(SessionNotFoundError):
        source.reflection_runs()
    source = manager.get(moved)
    monkeypatch.setattr(_store_decode, "select_batch", forbid_history)
    assert source.reflection_runs() == [
        {
            "session_id": fork.id,
            "agent_id": "coder",
            "project_id": project_id,
            "run_id": review.id,
            "status": status if review.id == "review" else "completed",
            "started_at": canonical_timestamp(review.created_at),
            "run_kind": "memory_reflection",
        }
        for review in sorted(reviews, key=lambda run: (run.created_at, run.id))
    ]
    assert other_scope.reflection_runs() == []
    await manager.archive(fork.address)
    assert source.reflection_runs() == []


def test_session_list_page_is_bounded_filtered_and_keeps_required_session(manager) -> None:
    normal_ids: list[str] = []
    for index in range(5):
        session_id = f"normal-{index:02d}"
        address = _address("coder", session_id)
        manager._store.create(address, created_at=f"2026-08-01T12:{index:02d}:00+00:00")
        _classify(manager, address, {"title": f"Normal {index}", "run_kinds": ["user"]})
        # Large prompt state stays out of every summary.
        manager.ensure_prompt_pin(
            address, PINNED_SKILL_CATALOG_SLOT, {"catalog": "large" * 10_000}, lambda _pin: True
        )
        normal_ids.append(session_id)
    hidden = _address("coder", "cron-hidden")
    manager._store.create(hidden, created_at="2026-08-01T00:00:00+00:00")
    # An unstructured goal in open metadata must not break the list or appear in summaries.
    _classify(manager, hidden, {"run_kinds": ["cron"], "goal": "unstructured"})
    filters = SessionListFilters(
        include_subagents=False,
        include_memory_reflections=False,
        include_skill_reflections=False,
        include_cron=False,
    )

    first = manager.list_summaries_page(
        [(None, "coder")], limit=3, filters=filters, required_address=hidden
    )

    assert len(first.sessions) == 4
    assert first.total_count == 6
    assert first.next_cursor is not None
    assert first.sessions[0]["id"] == "normal-04"
    assert first.sessions[-1]["id"] == hidden.session_id
    assert first.sessions[-1]["selection_only"] is True
    assert all(PINNED_SKILL_CATALOG_SLOT not in summary for summary in first.sessions)
    assert all(
        set(summary)
        <= {
            "id",
            "project_id",
            "agent_id",
            "created_at",
            "last_active_at",
            "title",
            "run_kinds",
            "working_project_id",
            "notification_policy",
            "notification_generation_id",
            "notification_revision",
            "notification_count",
            "notification_run_id",
            "notification_run_status",
            "notification_run_at",
            "local_unread_count",
            "unread_marker",
            "is_personal_chat",
            "selection_only",
            "has_chat_results",
            "has_schedule_runs",
            "latest_completion_run_id",
            "has_unread_completion",
            "unread_run_id",
            "unread_run_status",
            "unread_run_at",
        }
        for summary in first.sessions
    )

    second = manager.list_summaries_page(
        [(None, "coder")],
        limit=20,
        cursor=first.next_cursor,
        filters=filters,
        required_address=hidden,
    )
    paged_ids = {summary["id"] for summary in (*first.sessions, *second.sessions)}
    assert paged_ids == {*normal_ids, hidden.session_id}
    assert second.next_cursor is None


def test_project_groups_list_every_agents_sessions_by_working_project(manager) -> None:
    def create(address: SessionAddress, minute: int, working_project_id: str | None) -> None:
        manager._store.create(
            address,
            created_at=f"2026-08-01T12:{minute:02d}:00+00:00",
            working_project_id=working_project_id,
        )
        _classify(manager, address, {"run_kinds": ["user"]})

    create(_address("writer", "original-alpha"), 0, "alpha")
    ledger = manager.archive_ledger
    entry = ledger.begin(ARCHIVE_KIND_PROJECT, subject_id="alpha", project_id="alpha")
    ledger.commit_scope(entry.entry_key, ArchiveScope(project_id="alpha"))
    create(_address("coder", "alpha-old"), 1, "alpha")
    create(_address("writer", "alpha-new"), 5, "alpha")
    # A Team member's Session works in its address Project.
    create(_address("builder", "alpha-team", "alpha"), 3, None)
    create(_address("coder", "workspace"), 2, None)
    # A Project that is no longer registered counts with the Workspace.
    create(_address("writer", "unregistered"), 4, "gone")
    # Built-in Agents and hidden categories stay out of every group.
    create(_address("librarian", "pass"), 6, "alpha")
    cron = _address("coder", "alpha-cron")
    manager._store.create(cron, created_at="2026-08-01T12:07:00+00:00", working_project_id="alpha")
    _classify(manager, cron, {"run_kinds": ["cron"]})
    grouping = SessionProjectGrouping(("alpha", "beta"), excluded_agent_ids=("librarian",))
    filters = SessionListFilters(include_cron=False)

    groups = manager.list_project_groups(grouping, limit=2, filters=filters)

    assert list(groups) == ["alpha", "beta", None]
    assert [summary["id"] for summary in groups["alpha"].sessions] == ["alpha-new", "alpha-team"]
    assert groups["alpha"].total_count == 3
    assert groups["beta"] == SessionListPage(sessions=(), next_cursor=None, total_count=0)
    assert [summary["id"] for summary in groups[None].sessions] == ["unregistered", "workspace"]
    assert groups[None].total_count == 3
    unbound = manager.list_project_page(
        grouping, None, limit=5, cursor=groups[None].next_cursor, filters=filters
    )
    assert [summary["id"] for summary in unbound.sessions] == ["original-alpha"]
    assert unbound.sessions[0]["working_project_id"] == "alpha"
    rest = manager.list_project_page(
        grouping, "alpha", limit=5, cursor=groups["alpha"].next_cursor, filters=filters
    )
    assert [summary["id"] for summary in rest.sessions] == ["alpha-old"]
    assert (rest.total_count, rest.next_cursor) == (3, None)


def _listed(
    address: SessionAddress, manager, minute: int, run_kind: str = "user", **fields
) -> None:
    manager._store.create(address, created_at=f"2026-08-01T12:{minute:02d}:00+00:00", **fields)
    _classify(manager, address, {"run_kinds": [run_kind]})


def test_split_list_shows_pins_apart_from_its_activity_pages(manager) -> None:
    for minute, session_id in enumerate(("old", "middle", "new", "pinned-first", "pinned-second")):
        _listed(_address("coder", session_id), manager, minute)
    _listed(_address("coder", "pinned-cron"), manager, 9, "cron")
    _listed(_address("coder", "pinned-in-project"), manager, 8, working_project_id="alpha")
    _listed(_address("writer", "other-agent"), manager, 7)
    for session_id in ("pinned-first", "pinned-second", "pinned-cron", "pinned-in-project"):
        assert manager.set_pinned(_address("coder", session_id), True) is not None
    manager.set_pinned(_address("writer", "other-agent"), True)
    # Pinning again keeps the place; the writes above order the pins, newest first.
    with sqlite3.connect(manager._store.path) as connection:
        for offset, session_id in enumerate(
            ("pinned-first", "pinned-second", "pinned-in-project", "pinned-cron")
        ):
            connection.execute(
                "UPDATE sessions SET pinned_at = ? WHERE session_id = ?",
                (f"2026-08-02T12:0{offset}:00+00:00", session_id),
            )
    pin_time = manager.set_pinned(_address("coder", "pinned-first"), True)
    assert pin_time == "2026-08-02T12:00:00+00:00"
    filters = SessionListFilters(include_cron=False, split_pinned=True)

    first = manager.list_summaries_page([(None, "coder")], limit=2, filters=filters)

    # Pins reach past the filters, in pin order, and their page rows leave the activity order.
    pinned_ids = ["pinned-cron", "pinned-in-project", "pinned-second", "pinned-first"]
    assert [summary["id"] for summary in first.pinned] == pinned_ids
    assert manager.summary(_address("coder", "pinned-cron"), filters=filters) == first.pinned[0]
    assert first.pinned[0]["pinned_at"] == "2026-08-02T12:03:00+00:00"
    assert [summary["id"] for summary in first.sessions] == ["new", "middle"]
    assert first.total_count == 7

    second = manager.list_summaries_page(
        [(None, "coder")], limit=2, cursor=first.next_cursor, filters=filters
    )
    assert second.pinned == ()
    assert [summary["id"] for summary in second.sessions] == ["old"]
    assert second.total_count == 7

    # A required Session that is pinned is listed and counted once.
    required = manager.list_summaries_page(
        [(None, "coder")],
        limit=2,
        filters=filters,
        required_address=_address("coder", "pinned-cron"),
    )
    assert [summary["id"] for summary in required.sessions] == ["new", "middle"]
    assert required.total_count == 7

    # A large selection must not exceed SQLite's expression-depth limit.
    scopes = [(None, "coder"), *[(None, f"agent-{i}") for i in range(1000)], (None, "writer")]
    across_agents = manager.list_summaries_page(scopes, limit=2, filters=filters)
    assert "other-agent" in {summary["id"] for summary in across_agents.pinned}
    assert across_agents.total_count == 8

    # Without the split a pin only marks its row, as every other list reader expects.
    plain = manager.list_summaries_page(
        [(None, "coder")], limit=20, filters=SessionListFilters(include_cron=False)
    )
    assert plain.pinned == ()
    assert plain.total_count == 6
    assert plain.sessions[0]["pinned_at"] == "2026-08-02T12:02:00+00:00"

    assert manager.set_pinned(_address("coder", "pinned-first"), False) is None
    unpinned = manager.list_summaries_page([(None, "coder")], limit=5, filters=filters)
    assert "pinned-first" in {summary["id"] for summary in unpinned.sessions}
    assert "pinned_at" not in next(
        summary for summary in unpinned.sessions if summary["id"] == "pinned-first"
    )


def test_split_lists_never_show_a_pinned_session_that_is_not_listable(manager) -> None:
    hidden = _address("coder", "ephemeral")
    _listed(hidden, manager, 1)
    manager.set_metadata(hidden, {"ephemeral": True})
    manager.set_pinned(hidden, True)

    page = manager.list_summaries_page(
        [(None, "coder")], limit=5, filters=SessionListFilters(split_pinned=True)
    )

    assert (page.pinned, page.total_count) == ((), 0)

    selected = manager.list_summaries_page(
        [(None, "coder")],
        limit=5,
        filters=SessionListFilters(split_pinned=True),
        required_address=hidden,
    )
    assert [row["id"] for row in selected.sessions] == [hidden.session_id]
    assert (selected.pinned, selected.total_count) == ((), 1)


def test_pinning_a_missing_session_raises(manager) -> None:
    with pytest.raises(SessionNotFoundError):
        manager.set_pinned(_address("coder", "missing"), True)


@pytest.mark.parametrize("pin_limit", [200, 2], ids=["all-pins", "cap-per-group"])
def test_project_groups_keep_pins_in_their_group(manager, monkeypatch, pin_limit: int) -> None:
    from core.sessions import _store_queries

    monkeypatch.setattr(_store_queries, "_PINNED_READ_LIMIT", pin_limit)
    grouping = SessionProjectGrouping(("alpha", "beta"), excluded_agent_ids=("librarian",))
    for minute in range(4):
        _listed(_address("coder", f"alpha-{minute}"), manager, minute, working_project_id="alpha")
    _listed(_address("builder", "team", "alpha"), manager, 5)
    _listed(_address("coder", "workspace"), manager, 6)
    _listed(_address("coder", "pinned-cron"), manager, 7, "cron", working_project_id="alpha")
    _listed(_address("librarian", "pass"), manager, 8, working_project_id="alpha")
    for address in (
        _address("coder", "alpha-0"),
        _address("builder", "team", "alpha"),
        _address("coder", "pinned-cron"),
        _address("coder", "workspace"),
        _address("librarian", "pass"),
    ):
        manager.set_pinned(address, True)
    filters = SessionListFilters(include_cron=False, split_pinned=True)

    groups = manager.list_project_groups(grouping, limit=2, filters=filters)

    alpha = groups["alpha"]
    assert len(alpha.pinned) == min(3, pin_limit)
    assert {summary["id"] for summary in alpha.pinned} <= {"alpha-0", "team", "pinned-cron"}
    assert [summary["id"] for summary in alpha.sessions] == ["alpha-3", "alpha-2"]
    assert alpha.total_count == 6
    assert [summary["id"] for summary in groups[None].pinned] == ["workspace"]
    assert groups[None].sessions == ()
    assert groups["beta"].pinned == ()

    rest = manager.list_project_page(
        grouping, "alpha", limit=5, cursor=alpha.next_cursor, filters=filters
    )
    assert len(alpha.pinned) + len(rest.pinned) == 3
    assert {row["id"] for row in (*alpha.pinned, *rest.pinned)} == {
        "alpha-0",
        "team",
        "pinned-cron",
    }
    assert [summary["id"] for summary in rest.sessions] == ["alpha-1"]
    assert (rest.total_count, rest.next_cursor) == (6, None)

    start = manager.list_project_page(grouping, "alpha", limit=1, filters=filters)
    assert start.pinned == alpha.pinned
    assert start.total_count == 6


def test_completion_activity_reads_completed_sessions_for_many_scopes(manager) -> None:
    unread = _address("coder", "unread")
    read = _address("coder", "read")
    idle = _address("coder", "idle")
    project = _address("coder", "team", "vbot")
    for address in (unread, read, idle, project):
        manager.create(
            address.agent_id, session_id=address.session_id, project_id=address.project_id
        )
    manager.ensure_prompt_pin(
        unread, PINNED_MEMORY_FILES_SLOT, {"files": "large" * 10_000}, lambda _pin: True
    )
    settle_run(manager, unread, "run-1", "failed", "2026-08-29T12:00:00Z")
    settle_run(manager, read, "run-2", "completed", "2026-08-29T12:01:00Z")
    manager.mark_terminal_run_read(read, "run-2")
    settle_run(manager, project, "run-3", "completed", "2026-08-29T12:02:00Z")

    activity = manager.list_completion_activity(
        [(None, "coder"), ("vbot", "coder"), (None, "unknown"), (None, "coder")]
    )

    for rows in activity.values():
        for row in rows:
            assert row.pop("notification_policy") == "all"
            assert row.pop("is_personal_chat") is True
            assert row.pop("has_chat_results") is True
            assert row.pop("has_schedule_runs") is False
            assert isinstance(row.pop("notification_generation_id"), str)
            assert isinstance(row.pop("notification_revision"), int)
            assert (
                row.pop("notification_count")
                == row.pop("local_unread_count")
                == int(row["has_unread_completion"])
            )
            assert row.pop("notification_run_id") == row["unread_run_id"]
            assert row.pop("notification_run_status") == row["unread_run_status"]
            assert row.pop("notification_run_at") == row["unread_run_at"]
            assert row.pop("unread_marker") == (
                {"status": row["unread_run_status"], "completed_at": row["unread_run_at"]}
                if row["has_unread_completion"]
                else None
            )
    assert activity == {
        (None, "coder"): [
            {
                "id": "read",
                "latest_completion_run_id": "run-2",
                "has_unread_completion": False,
                "unread_run_id": None,
                "unread_run_status": None,
                "unread_run_at": None,
            },
            {
                "id": "unread",
                "latest_completion_run_id": "run-1",
                "has_unread_completion": True,
                "unread_run_id": "run-1",
                "unread_run_status": "failed",
                "unread_run_at": "2026-08-29T12:00:00.000000Z",
            },
        ],
        ("vbot", "coder"): [
            {
                "id": "team",
                "latest_completion_run_id": "run-3",
                "has_unread_completion": True,
                "unread_run_id": "run-3",
                "unread_run_status": "completed",
                "unread_run_at": "2026-08-29T12:02:00.000000Z",
            }
        ],
        (None, "unknown"): [],
    }


def test_completion_activity_reads_all_scopes_in_one_snapshot(manager, monkeypatch) -> None:
    from core.sessions import _store_queries

    monkeypatch.setattr(_store_queries, "_COMPLETION_ACTIVITY_SCOPE_BATCH_SIZE", 2)
    scopes = [(None, f"agent-{index}") for index in range(5)]
    for _project_id, agent_id in scopes:
        address = _address(agent_id, "done")
        manager.create(agent_id, session_id="done")
        settle_run(manager, address, f"run-{agent_id}")
    snapshots = 0
    read = manager._store.database.read
    caller_thread = threading.get_ident()

    def counting_read_ctx(*args, **kwargs):
        nonlocal snapshots
        # The background search index also reads this database handle.
        if threading.get_ident() == caller_thread:
            snapshots += 1
        return read(*args, **kwargs)

    monkeypatch.setattr(manager._store.database, "read", counting_read_ctx)

    activity = manager.list_completion_activity(scopes)

    assert snapshots == 1
    assert {scope: [row["id"] for row in rows] for scope, rows in activity.items()} == {
        scope: ["done"] for scope in scopes
    }


def test_session_list_cursor_is_stable_when_a_newer_session_is_inserted(manager) -> None:
    for index in range(4):
        manager._store.create(
            _address("coder", f"existing-{index}"),
            created_at=f"2026-08-01T00:0{index}:00+00:00",
        )
    first = manager.list_summaries_page([(None, "coder")], limit=2)
    assert first.next_cursor is not None

    manager._store.create(
        _address("coder", "inserted-newer"),
        created_at="2026-08-01T01:00:00+00:00",
    )
    second = manager.list_summaries_page(
        [(None, "coder")],
        limit=2,
        cursor=first.next_cursor,
    )

    assert [summary["id"] for summary in first.sessions] == ["existing-3", "existing-2"]
    assert [summary["id"] for summary in second.sessions] == ["existing-1", "existing-0"]


def test_newest_session_selects_only_personal_chats(manager) -> None:
    assert manager.newest_session_id("coder") is None
    for index, session_id in enumerate(("older", "reflection")):
        address = _address("coder", session_id)
        manager._store.create(address, created_at=f"2026-08-01T00:0{index}:00+00:00")
    asyncio.run(admit_run(manager, _address("coder", "reflection"), RunKind.MEMORY_REFLECTION))
    manager.create_bound_temporary_session(
        _address("coder", "participant"),
        owner_name="swarm",
        group_id="swr_group",
        participant_id="prt_peer",
        config={"identity_agent": "coder"},
    )

    # The Extension-owned Session is the newest row, yet only listable ones count.
    assert manager.newest_session_id("coder") == "older"
    assert manager.newest_session_id("other") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [RunKind.CRON, RunKind.SUBAGENT, RunKind.REFLECTION])
async def test_background_sessions_join_personal_chats_only_after_own_input(manager, kind):
    personal = SessionListFilters(False, False, False, False, False)
    parent = manager.create("coder")
    parent.start_run("prior").append(ChatMessage.user("inherited"))
    if kind == RunKind.REFLECTION:
        session = await manager.fork(parent.address, run_kind=kind)
    elif kind == RunKind.SUBAGENT:
        session = manager.create(
            "coder",
            run_kind=kind,
            metadata={
                SUBAGENT_SESSION_META_KEY: True,
                SUBAGENT_PARENT_META_KEY: {
                    "id": "sa_worker",
                    "agent_id": "coder",
                    "session_id": parent.id,
                },
            },
        )
    else:
        session = manager.create("coder", run_kind=kind)

    assert manager.summary(session.address, filters=personal) is None
    run = await admit_run(manager, session.address, kind)
    writer = session.for_run(run.id)
    if kind == RunKind.REFLECTION:
        writer.append(ChatMessage.note("review"))
    else:
        writer.append(ChatMessage.user("automated task"))
    if kind == RunKind.SUBAGENT:
        writer.append_many([ChatMessage.user("parent steer")], subagent_reply_target="parent")
        # Older delegations also have follow-ups with no recorded recipient.
        writer.append(ChatMessage.user("another instruction"))
    writer.append(ChatMessage.user("peer", sender=MessageSender("peer", "Other", kind="session")))
    settle_run(manager, session.address, "retry", run_kind="system")
    assert manager.summary(session.address)["is_personal_chat"] is False
    assert manager.summary(session.address, filters=personal) is None

    if kind == RunKind.CRON:
        # Imported Runs can carry the generic User kind even when the
        # Session records only Automation work.
        with sqlite3.connect(manager._store.path) as connection:
            connection.execute("UPDATE runs SET run_kind = 'user' WHERE run_id = ?", (run.id,))
        assert manager.summary(session.address, filters=personal) is None

    session.start_run("manual").append_many(
        [ChatMessage.user("my message")],
        subagent_reply_target="user" if kind == RunKind.SUBAGENT else None,
    )
    row = manager.summary(session.address, filters=personal)
    assert row["is_personal_chat"] is True
    assert kind.value in row["run_kinds"]
    if kind == RunKind.SUBAGENT:
        assert manager.subagent_children(parent.address) == [session.address]


def test_session_list_filters_execution_categories_in_sql(manager) -> None:
    metadata_by_session = {
        "ordinary": {"run_kinds": ["user"]},
        "subagent": {"is_subagent_session": True, "run_kinds": ["subagent"]},
        "memory": {"run_kinds": ["memory_reflection"]},
        "skill": {"run_kinds": ["skill_reflection"]},
        "reflection": {"run_kinds": ["reflection"]},
        "cron": {"run_kinds": ["cron"]},
        "reported-cron": {"run_kinds": ["cron"]},
        "mixed": {"run_kinds": ["cron", "memory_reflection"]},
        "channel-cron": {
            "run_kinds": ["cron"],
            "platform": "telegram",
            "platform_conv_id": "chat-1",
        },
        "unknown-kind": {"run_kinds": ["future_kind"]},
        "librarian-user": {"run_kinds": ["user", "librarian"]},
        "live-user": {"run_kinds": ["user", "live"]},
        "ephemeral": {"ephemeral": True, "run_kinds": ["user"]},
        "ephemeral-subagent": {
            "ephemeral": True,
            "is_subagent_session": True,
            "run_kinds": ["subagent"],
        },
    }
    for index, (session_id, metadata) in enumerate(metadata_by_session.items()):
        address = _address("coder", session_id)
        manager._store.create(
            address,
            created_at=f"2026-08-01T00:{index:02d}:00+00:00",
        )
        _classify(manager, address, metadata)
    # Notification eligibility and a system continuation do not create a personal chat.
    settle_run(manager, _address("coder", "reported-cron"), "run-reported", run_kind="cron")
    settle_run(manager, _address("coder", "reported-cron"), "follow-up", run_kind="system")
    # A Librarian pass of an earlier vBot ran in a Session of the Agent it curated.
    manager.create("coder", "librarian", run_kind=RunKind.LIBRARIAN)
    # Now it runs in a Session of the Librarian, labelled, titled and bound to the
    # Agent in the creating write.
    title = "Skills of Coder · 2026-10-03"
    bound = manager.create(
        "librarian",
        "pass",
        run_kind=RunKind.LIBRARIAN,
        metadata={"skill_agent_id": "coder", "auto_title": title, "auto_title_initialized": True},
    )

    def listed(filters: SessionListFilters) -> set[str]:
        return {
            summary["id"]
            for summary in manager.list_summaries_page(
                [(None, "coder")], limit=100, filters=filters
            ).sessions
        }

    hidden = SessionListFilters(False, False, False, False)
    assert listed(hidden) == {"ordinary", "channel-cron", "unknown-kind"}
    assert listed(SessionListFilters(True, False, False, False)) == {
        "ordinary",
        "subagent",
        "channel-cron",
        "unknown-kind",
    }
    assert listed(SessionListFilters(False, True, False, False)) == {
        "ordinary",
        "memory",
        "reflection",
        "channel-cron",
        "unknown-kind",
    }
    assert listed(SessionListFilters(False, False, True, False)) == {
        "ordinary",
        "skill",
        "reflection",
        "channel-cron",
        "unknown-kind",
    }
    assert listed(SessionListFilters(False, True, False, True)) == {
        "ordinary",
        "memory",
        "reflection",
        "cron",
        "mixed",
        "reported-cron",
        "channel-cron",
        "unknown-kind",
    }
    # Sessions with a Librarian or Live Run are never listed in another Agent's
    # scope, and Ephemeral Sessions in none.
    assert listed(SessionListFilters(True, True, True, True)) == set(metadata_by_session) - {
        "librarian-user",
        "live-user",
        "ephemeral",
        "ephemeral-subagent",
    }
    # The Librarian's own Sessions are listed like any conversation.
    librarian_sessions = manager.list_summaries_page(
        [(None, "librarian")], limit=100, filters=hidden
    ).sessions
    assert [(summary["id"], summary["auto_title"]) for summary in librarian_sessions] == [
        ("pass", title)
    ]
    assert manager.metadata_value(bound.address, "skill_agent_id") == "coder"
    # The Sessions of a Live call are listed in the scope of its built-in Agents.
    manager.create("live-voice", "call", run_kind=RunKind.LIVE)
    manager.create(
        "live-backend",
        "answers",
        run_kind=RunKind.LIVE,
        metadata={"live_voice_session_id": "call"},
    )
    manager.create(
        "live-backend",
        "answers-z",
        run_kind=RunKind.LIVE,
        metadata={"live_voice_session_id": "call"},
    )
    manager.database.write(
        lambda connection: connection.execute(
            "UPDATE sessions SET last_activity_at = '2026-01-01T10:00:00.000000Z' "
            "WHERE agent_id = 'live-backend'"
        )
    )
    live_sessions = manager.list_summaries_page(
        [(None, "live-voice"), (None, "live-backend")], limit=100, filters=hidden
    ).sessions
    assert {summary["id"] for summary in live_sessions} == {"call", "answers", "answers-z"}
    voice = next(summary for summary in live_sessions if summary["id"] == "call")
    backend = next(summary for summary in live_sessions if summary["id"] == "answers")
    assert voice["live_backend_session_id"] == "answers"
    assert "live_backend_session_id" not in backend


RECALL_VISIBILITY_CASES = {
    "legacy": ({}, "conversation"),
    "unknown-kind": ({"run_kinds": ["future_kind"]}, "conversation"),
    "user": ({"run_kinds": ["user"]}, "conversation"),
    "channel": ({"run_kinds": ["channel"]}, "conversation"),
    "cron": ({"run_kinds": ["cron"]}, "conversation"),
    "calendar": ({"run_kinds": ["calendar"]}, "conversation"),
    "user-system": ({"run_kinds": ["user", "system"]}, "conversation"),
    "system": ({"run_kinds": ["system"]}, "hidden"),
    "reflection": ({"run_kinds": ["reflection"]}, "hidden"),
    "memory": ({"run_kinds": ["memory_reflection"]}, "hidden"),
    "user-skill": ({"run_kinds": ["user", "skill_reflection"]}, "hidden"),
    "user-librarian": ({"run_kinds": ["user", "librarian"]}, "hidden"),
    "user-live": ({"run_kinds": ["user", "live"]}, "hidden"),
    "subagent-kind": ({"run_kinds": ["subagent"]}, "subagent"),
    "subagent-flag": ({"is_subagent_session": True}, "subagent"),
    "subagent-user": ({"is_subagent_session": True, "run_kinds": ["user"]}, "subagent"),
    "subagent-reflection": (
        {"is_subagent_session": True, "run_kinds": ["reflection"]},
        "hidden",
    ),
    "not-subagent-system": ({"is_subagent_session": False, "run_kinds": ["system"]}, "hidden"),
    "ephemeral": ({"ephemeral": True, "run_kinds": ["user"]}, "hidden"),
    "ephemeral-subagent": ({"ephemeral": True, "is_subagent_session": True}, "hidden"),
}


def test_recall_visibility_is_classified_in_sql(manager) -> None:
    for session_id, (metadata, _expected) in RECALL_VISIBILITY_CASES.items():
        manager.create("coder", session_id=session_id)
        _classify(manager, _address("coder", session_id), metadata)
    expected = {
        session_id: visibility
        for session_id, (_metadata, visibility) in RECALL_VISIBILITY_CASES.items()
    }

    revisions = manager.list_history_revisions("coder")
    sources = manager.descriptor_sources([_address("coder", session_id) for session_id in expected])

    assert {revision.address.session_id: revision.recall_visibility for revision in revisions} == (
        expected
    )
    assert {
        address.session_id: source.recall_visibility for address, source in sources.items()
    } == expected
    # Revisions follow creation order, which differs from the name order here.
    assert sorted(revisions, key=lambda revision: revision.creation_order) == sorted(
        revisions, key=lambda revision: list(expected).index(revision.address.session_id)
    )


def test_history_versions_report_live_sessions_across_scopes(manager) -> None:
    live = manager.create("coder", session_id="live-one")
    live.append(ChatMessage.user("hello"))
    project = manager.create("coder", session_id="project-one", project_id="alpha")
    gone = manager.create("coder", session_id="gone")
    gone.delete()

    versions = manager.list_history_versions([live.address, project.address, gone.address])

    assert set(versions) == {live.address, project.address}
    generation_id, revision = versions[live.address]
    assert isinstance(generation_id, str) and generation_id
    assert revision >= 1


def test_subagent_links_find_live_children_of_a_parent_and_a_session_by_its_id(manager) -> None:
    parent = _address("parent", "root")
    project_parent = _address("parent", "root", "alpha")
    manager.get_or_create(parent)
    manager.get_or_create(project_parent)

    def child(session_id: str, subagent_id: str, linked_to: SessionAddress) -> SessionAddress:
        address: SessionAddress = manager.create("worker", session_id=session_id).address
        manager.set_metadata(
            address,
            {
                SUBAGENT_SESSION_META_KEY: True,
                SUBAGENT_PARENT_META_KEY: {
                    "id": subagent_id,
                    "agent_id": linked_to.agent_id,
                    "session_id": linked_to.session_id,
                    "project_id": linked_to.project_id,
                },
            },
        )
        return address

    # Created out of name order: children are listed oldest first.
    second = child("b-first", "sa_b", parent)
    first = child("a-second", "sa_a", parent)
    in_project = child("project-child", "sa_p", project_parent)
    other_parent = _address("parent", "other")
    other_child = child("other-child", "sa_o", other_parent)
    gone = child("gone-child", "sa_gone", parent)
    unlinked = manager.create("worker", session_id="unlinked")
    manager.get(gone).delete()

    assert manager.subagent_children(parent) == [second, first]
    assert manager.subagent_children(project_parent) == [in_project]
    assert manager.subagent_children(_address("parent", "childless")) == []
    manager.set_pinned(second, True)
    manager.set_pinned(in_project, True)
    filters = SessionListFilters(parent=parent, split_pinned=True)
    grouping = SessionProjectGrouping(())
    children = manager.list_summaries_page(None, limit=2, filters=filters)
    assert children.total_count == 2
    assert [row["id"] for row in children.sessions] == [first.session_id]
    assert [row["id"] for row in children.pinned] == [second.session_id]
    assert manager.list_project_groups(grouping, limit=2, filters=filters)[None] == children
    assert manager.list_project_page(grouping, None, limit=2, filters=filters) == children
    assert manager.summary(in_project, filters=filters) is None
    assert manager.subagent_session("sa_a") == first
    assert manager.subagent_session("sa_p") == in_project
    assert manager.subagent_session("sa_gone") is None
    assert manager.subagent_session("sa_missing") is None
    assert manager.subagent_link_metadata(unlinked.address) is None
    expected = {
        parent: [second, first],
        project_parent: [in_project],
        other_parent: [other_child],
    }
    child_links = manager.subagent_child_links(list(expected), strict=True)
    assert {root: list(links) for root, links in child_links.items()} == expected
    assert manager.subagent_links_metadata(
        [first, second, other_child, unlinked.address, gone]
    ) == {
        first: child_links[parent][first],
        second: child_links[parent][second],
        other_child: child_links[other_parent][other_child],
    }
    assert child_links[other_parent][other_child].parent_generation_id is None
    assert manager.subagent_parents(
        [first, second, in_project, other_child, unlinked.address, gone]
    ) == {
        first: parent,
        second: parent,
        in_project: project_parent,
        other_child: other_parent,
    }

    original_metadata = manager.get_metadata(first)
    original_link = manager.subagent_link_metadata(first)
    assert original_link is not None
    assert (original_link.subagent_id, original_link.parent) == ("sa_a", parent)
    assert (original_link.title, original_link.reply_target) == ("", "parent")
    assert original_link.parent_generation_id == manager.get(parent).generation_id

    archived_parent = asyncio.run(manager.archive(parent))
    assert manager.subagent_children(parent) == []
    assert manager.subagent_link_metadata(first) is None
    manager.get_or_create(parent)
    assert manager.subagent_children(parent) == []
    assert manager.list_project_groups(grouping, limit=2, filters=filters)[None].total_count == 0
    assert manager.summary(second, filters=filters) is None
    assert manager.subagent_link_metadata(first) is None
    assert manager.subagent_child_links([parent], strict=True) == {}
    assert manager.subagent_links_metadata([first, second]) == {}
    assert manager.subagent_parents([first, second]) == {}
    assert manager.get_metadata(first) == original_metadata

    manager.archive_ledger.begin_restore(archived_parent.entry_id, {"target_id": "restored"})
    manager.archive_ledger.commit_restore(archived_parent.entry_key, session_id="restored")
    restored_parent = _address("parent", "restored")
    assert manager.subagent_children(restored_parent) == [second, first]
    assert manager.subagent_parents([first, second]) == {
        first: restored_parent,
        second: restored_parent,
    }
    restored_metadata = manager.subagent_link_metadata(first)
    assert restored_metadata is not None
    assert restored_metadata.parent == restored_parent
    assert restored_metadata.parent_generation_id == original_link.parent_generation_id
    assert manager.subagent_child_links([restored_parent], strict=True)[restored_parent][first] == (
        restored_metadata
    )
    assert manager.subagent_children(project_parent) == [in_project]

    partial = [
        manager.create("worker", metadata={SUBAGENT_PARENT_META_KEY: link}).address
        for link in (
            {"agent_id": "parent", "session_id": "root"},
            {"id": "sa_x", "session_id": "root"},
            {"id": "sa_y", "agent_id": "parent", "session_id": ""},
        )
    ]
    assert manager.subagent_parents(partial) == {}


def test_all_history_revisions_list_every_live_session_of_every_scope(manager) -> None:
    manager.create("coder", session_id="two")
    manager.create("coder", session_id="one")
    manager.create("coder", session_id="project-one", project_id="alpha")
    manager.create("writer", session_id="draft").delete()
    manager.create("writer", session_id="kept")

    revisions = manager.list_all_history_revisions()

    # Ordered by scope and Session id; each record equals its scope's own read.
    assert [revision.address for revision in revisions] == [
        _address("coder", "one"),
        _address("coder", "two"),
        _address("writer", "kept"),
        _address("coder", "project-one", "alpha"),
    ]
    assert revisions == [
        *manager.list_history_revisions("coder"),
        *manager.list_history_revisions("writer"),
        *manager.list_history_revisions("coder", "alpha"),
    ]


@pytest.mark.parametrize("include_channels", [False, True])
def test_channel_filter_counts_pages_and_preserves_required_session(manager, include_channels):
    for index, session_id in enumerate(["old", "telegram", "new", "discord"]):
        address = _address("coder", session_id)
        manager._store.create(address, created_at=f"2026-09-01T00:0{index}:00+00:00")
        if session_id in {"telegram", "discord"}:
            _classify(
                manager,
                address,
                {"platform": session_id, "platform_conv_id": "chat-1", "run_kinds": ["cron"]},
            )
    filters = SessionListFilters(include_channels=include_channels, include_cron=False)
    first = manager.list_summaries_page([(None, "coder")], limit=1, filters=filters)
    assert first.total_count == (4 if include_channels else 2)
    assert first.sessions[0]["id"] == ("discord" if include_channels else "new")
    assert first.next_cursor is not None
    second = manager.list_summaries_page(
        [(None, "coder")], limit=10, cursor=first.next_cursor, filters=filters
    )
    assert [row["id"] for row in second.sessions] == (
        ["new", "telegram", "old"] if include_channels else ["old"]
    )
    assert second.next_cursor is None
    required = manager.list_summaries_page(
        [(None, "coder")], limit=1, filters=filters, required_address=_address("coder", "telegram")
    )
    assert [row["id"] for row in required.sessions] == (
        ["discord", "telegram"] if include_channels else ["new", "telegram"]
    )
    assert required.total_count == (4 if include_channels else 3)
    assert required.next_cursor == first.next_cursor
