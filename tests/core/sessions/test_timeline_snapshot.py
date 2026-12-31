"""Cursor and canonical Run identity contracts for accessor Timeline reads."""

from __future__ import annotations

import asyncio
import json

import pytest

from core.chat import ChatMessage
from core.chat.errors import ChatSessionError
from core.chat.messages import GoalEvent, ModelFallback
from core.chat.usage import aggregate_session_usage
from core.sessions._types import SessionRunAdmission
from tests.core.sessions.history_fixtures import append_tool_fixture, complete_run


def read(session, **kwargs):
    return session.read_chat_history_snapshot(
        excluded_roles=("note", "history_edit"), **{"limit": 50, **kwargs}
    )


def summary(run_id):
    return ChatMessage.run_summary(
        run_id=run_id,
        status="completed",
        iteration_count=1,
        timing={
            "started_at": "2026-09-19T10:00:00Z",
            "completed_at": "2026-09-19T10:00:01Z",
            "duration_ms": 1000,
        },
    )


def test_run_identity_survives_bounded_page_without_user_or_summary(manager):
    session = manager.create("coder")
    session = session.start_run("first")
    session.append_many(
        [ChatMessage.user("question"), ChatMessage.assistant(content="answer", model="test")]
    )
    complete_run(session, summary("first"))
    session = session.start_run("automatic")
    session.append_many(
        [
            ChatMessage.note("trigger"),
            ChatMessage.assistant(content="prefix", model="test"),
            ChatMessage.assistant(content="tail", model="test"),
        ]
    )
    page = read(session, limit=1)
    assert page.page.record_sequences == (5,)
    assert page.page.record_run_ids == ("automatic",)
    complete_run(session, summary("automatic"))
    delta = read(session, after=page.after_cursor)
    assert delta.incremental
    assert delta.page.record_sequences == (6,)
    assert delta.page.record_run_ids == ("automatic",)
    assert delta.runs[0]["complete"]


def test_empty_runs_with_equal_start_sequence_do_not_claim_successor(manager):
    session = manager.create("coder")
    session = session.start_run("empty")
    session = session.start_run("successor")
    session.append(ChatMessage.assistant(content="output", model="test"))
    assert read(session).page.record_run_ids == ("successor",)


def test_summary_does_not_assign_previous_failed_run_to_successor(manager):
    session = manager.create("coder")
    session = session.start_run("missing-summary")
    session.append(ChatMessage.assistant(content="partial", model="test"))
    session = session.start_run("successor")
    session.append(ChatMessage.assistant(content="new", model="test"))
    complete_run(session, summary("successor"))
    assert read(session).page.record_run_ids == ("missing-summary", "successor", "successor")


def test_historical_summary_segments_and_fork_keep_read_identity(manager):
    session = manager.create("coder")
    for run_id in ("one", "two"):
        session = session.start_run(run_id)
        session.append_many(
            [ChatMessage.user(run_id), ChatMessage.assistant(content=run_id, model="test")]
        )
        complete_run(session, summary(run_id))
    page = read(session)
    assert page.page.record_run_ids == ("one", "one", "one", "two", "two", "two")
    fork = asyncio.run(manager.fork(session.address))
    assert read(fork).page.record_run_ids == page.page.record_run_ids
    assert read(fork).generation_id != page.generation_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("schedule", {"kind": "schedule", "id": "schedule-a"}),
        ("task_input", {"kind": "task_input", "id": "input-a"}),
        ("manual", None),
    ],
)
async def test_fork_retains_automation_display_after_repeated_materialization(
    manager, kind, expected
):
    origin = manager.create("coder", metadata={"input_source_id": "input-a"})
    schedule_id = "schedule-a" if kind == "schedule" else None
    input_id = {"task_input": "input-a:request", "manual": "other-source:request"}.get(kind)
    if input_id is not None:
        await manager.accept_accessor_input_async(
            origin.address, input_id, request_hash="hash", queue_id="queued", payload={}
        )
    run_id = "original"
    origin._store.execution.admit_run(
        origin.address,
        SessionRunAdmission(
            run_id=run_id,
            run_kind="cron" if schedule_id is not None else "user",
            started_at="2026-09-19T10:00:00Z",
            schedule_id=schedule_id,
            accessor_input_id=input_id,
        ),
    )
    writer = origin.for_run(run_id)
    writer.append(ChatMessage.user("question"))
    complete_run(writer, summary(run_id))
    fork = await manager.fork(origin.address)
    assert read(fork).runs[0].get("automation") == expected

    manager.delete(origin.address)
    assert read(fork).runs[0].get("automation") == expected
    descendant = await manager.fork(fork.address)
    manager.delete(fork.address)

    assert read(descendant).runs[0].get("automation") == expected
    assert manager.metadata_value(descendant.address, "input_source_id") is None
    if schedule_id is not None:
        assert manager.notifications.schedule_runs(schedule_id)["runs"] == []
    if input_id is not None:
        assert await manager.lookup_accessor_input_async(input_id) is None


def test_fork_run_completion_excludes_an_edited_away_summary_before_and_after_detachment(manager):
    source = manager.create("coder").start_run("one")
    follow_up = ChatMessage.user("a steered follow-up")
    source.append_many(
        [
            ChatMessage.user("question"),
            ChatMessage.assistant(content="partial", model="test"),
            follow_up,
        ]
    )
    complete_run(source, summary("one"))
    manager.get(source.address).apply_edit(follow_up.id, [ChatMessage.user("replacement")])
    fork = asyncio.run(manager.fork(source.address))
    before = read(fork).runs
    assert before[0]["terminal_sequence"] is None
    assert before[0]["complete"] is False
    assert "tool_call_count" not in before[0]

    manager.delete(source.address)

    assert read(fork).runs == before


def test_completed_run_does_not_claim_unrelated_later_records(manager):
    session = manager.create("coder")
    session = session.start_run("one")
    session.append(ChatMessage.assistant(content="one", model="test"))
    complete_run(session, summary("one"))
    manager.get(session.address).append(ChatMessage.user("external"))
    assert read(session, limit=1).page.record_run_ids == (None,)


def test_incremental_reads_are_bounded_and_advance_across_hidden_records(manager):
    session = manager.create("coder")
    baseline = read(session)
    # A Note that records a Model fallback stays in the History as the Run's display notice.
    fallback = ChatMessage.note(
        "switched", model_fallback=ModelFallback(from_model="primary", to_model="fallback")
    )
    session.append_many(
        [
            ChatMessage.note("hidden"),
            ChatMessage.note("also hidden"),
            ChatMessage.user("visible"),
            fallback,
        ]
    )
    first = read(session, after=baseline.after_cursor, limit=2)
    assert first.incremental and first.has_newer
    assert first.page.messages == ()
    second = read(session, after=first.after_cursor, limit=2)
    assert second.incremental and not second.has_newer
    assert second.page.record_sequences == (2, 3)
    assert second.page.messages[1] == fallback
    unchanged = read(session, after=second.after_cursor)
    assert unchanged.page.messages == ()
    assert unchanged.after_cursor == second.after_cursor


@pytest.mark.asyncio
async def test_semantic_pages_replace_complete_runs_at_both_edges(manager):
    standalone = manager.create("coder")
    session = standalone.start_run("first")
    session.append_many([ChatMessage.note("hidden first prefix"), ChatMessage.user("first")])
    initial = read(session, complete_runs=True)
    session.append_many(
        [
            ChatMessage.assistant(content="one", model="test"),
            ChatMessage.assistant(content="two", model="test"),
        ]
    )
    standalone.append(ChatMessage.note("", goal_event=GoalEvent("paused", reason="user")))
    complete_run(session, summary("first"))
    session = session.start_run("second")
    session.append_many([ChatMessage.note("hidden second prefix"), ChatMessage.user("second")])
    before_pause = read(session).after_cursor
    pause = ChatMessage.note("", goal_event=GoalEvent("paused", reason="user"))
    resume = ChatMessage.note("", goal_event=GoalEvent("resumed"))
    standalone.append_many([pause, ChatMessage.note("hidden"), resume])
    end = complete_run(session, summary("second"))
    appended = read(session, after=initial.after_cursor, limit=1, complete_runs=True)
    assert appended.incremental and appended.has_newer
    assert [message.content for message in appended.page.messages[:3]] == ["first", "one", "two"]
    assert appended.page.messages[-1].role == "run_summary"
    first = ("first", "first", "first", None, "first")
    second = ("second", None, None, "second")
    assert appended.page.record_run_ids == first
    latest = read(session, limit=1, complete_runs=True)
    assert latest.page.record_run_ids == second
    older = read(session, before=latest.page.before_cursor, limit=1, complete_runs=True)
    assert older.page.record_run_ids == first
    assert not older.page.has_more
    assert older.page.before_cursor is None
    assert older.page.messages + latest.page.messages == read(session).page.messages
    # The first page starts on the first standalone notice. The append
    # batch ends on the second. Neither boundary may split a Run.
    assert read(session, limit=6, complete_runs=True).page.record_run_ids == first + second
    through_notice = read(session, after=initial.after_cursor, limit=7, complete_runs=True)
    assert through_notice.page.record_run_ids == first + second
    assert not through_notice.has_newer
    # A one-record page can touch the Run solely through an unowned notice.
    for cursor in ({"after": before_pause}, {"before": end.id}):
        page = read(session, **cursor, limit=1, complete_runs=True)
        assert page.page.record_run_ids == second
    # The earlier-child reader includes both notices with their original
    # positions. They never become entries written by the Run.
    standalone.append(ChatMessage.note("", goal_event=GoalEvent("cleared")))
    assert read(session, limit=1, complete_runs=True).page.record_run_ids == (None,)
    for view in (session, await manager.fork(session.address)):
        page = await view.load_run_page_async("second")
        assert page.messages[1:] == latest.page.messages
        assert page.record_sequences[1:] == latest.page.record_sequences
        assert page.record_run_ids[1:] == second
        assert await view.load_run_messages_async("second") == [
            message for message in page.messages if message not in (pause, resume)
        ]


def test_before_page_keeps_the_admission_prefix_and_only_timeline_completes_the_run(manager):
    standalone = manager.create("coder")
    session = standalone.start_run("run")
    # This notice follows admission but predates the first Run-owned record.
    notice = ChatMessage.note("", goal_event=GoalEvent("resumed"))
    standalone.append(notice)
    user = ChatMessage.user("question")
    assistant = ChatMessage.assistant(content="answer", model="test")
    session.append_many([user, assistant])
    end = complete_run(session, summary("run"))
    older = read(session, before=assistant.id, limit=1, complete_run_segment=True)
    assert [message.id for message in older.page.messages] == [notice.id, user.id]
    assert older.runs[0]["run_id"] == "run"
    assert not older.runs[0]["complete"]
    timeline = read(
        session, before=assistant.id, limit=1, complete_run_segment=True, complete_runs=True
    )
    assert [message.id for message in timeline.page.messages] == [
        notice.id,
        user.id,
        assistant.id,
        end.id,
    ]
    assert timeline.page.record_run_ids == (None, "run", "run", "run")
    assert timeline.runs[0]["complete"]


def test_edit_invalidates_append_cursor_and_excludes_old_lineage(manager):
    session = manager.create("coder")
    user = ChatMessage.user("old")
    session.append_many([user, ChatMessage.assistant(content="old answer", model="test")])
    baseline = read(session)
    replacement = ChatMessage.user("replacement")
    session.apply_edit(user.id, [replacement])
    refreshed = read(session, after=baseline.after_cursor)
    assert not refreshed.incremental
    assert refreshed.page.messages == (replacement,)
    assert refreshed.page.record_sequences == (3,)


def test_recreated_address_invalidates_append_cursor(manager):
    session = manager.create("coder", session_id="same")
    session.append(ChatMessage.user("old"))
    baseline = read(session)
    asyncio.run(manager.archive(session.address))
    replacement = manager.create("coder", session_id="same")
    replacement.append(ChatMessage.user("new"))
    refreshed = read(replacement, after=baseline.after_cursor)
    assert not refreshed.incremental
    assert refreshed.generation_id != baseline.generation_id
    assert refreshed.page.messages[0].content == "new"


def test_repeated_message_ids_keep_their_order_and_distinct_record_sequences(manager):
    session = manager.create("coder")
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="saved", projection=[], compacted_token_count=1
    )
    session.append_many([checkpoint, checkpoint])
    assert session.load() == [checkpoint, checkpoint]
    newest = read(session, limit=1)
    older = read(session, before=newest.page.before_cursor, limit=1)
    assert newest.page.messages[0].id == older.page.messages[0].id
    assert newest.page.record_sequences == (1,)
    assert older.page.record_sequences == (0,)


def test_append_cursor_rejects_legacy_ids_and_cannot_combine_with_before(manager):
    session = manager.create("coder")
    cursor = read(session).after_cursor
    with pytest.raises(ChatSessionError, match="before and after"):
        read(session, before=cursor, after=cursor)
    with pytest.raises(ChatSessionError, match="after must be a history cursor"):
        read(session, after="public-message-id")


def test_takeover_replaces_snapshot_to_refresh_prior_user_editability(manager):
    session = manager.create("coder")
    user = ChatMessage.user("prior owner")
    session.append(user)
    baseline = read(session)
    assert user.id in baseline.page.editable_message_ids
    session.append(ChatMessage.agent_takeover(from_address="coder", to_address="reviewer"))
    refreshed = read(session, after=baseline.after_cursor)
    assert not refreshed.incremental
    assert user.id not in refreshed.page.editable_message_ids
    assert [message.role for message in refreshed.page.messages] == ["user", "agent_takeover"]


def test_unchanged_after_read_skips_whole_session_facts_on_request(manager):
    session = manager.create("coder")
    session.append_many(
        [
            ChatMessage.user("question"),
            ChatMessage.assistant(
                content="answer", model="test", usage={"input_tokens": 4, "output_tokens": 2}
            ),
        ]
    )
    baseline = read(session)

    unchanged = read(session, after=baseline.after_cursor, skip_unchanged=True)
    assert unchanged.unchanged and unchanged.incremental and not unchanged.has_newer
    assert unchanged.page.messages == ()
    assert unchanged.after_cursor == baseline.after_cursor
    assert unchanged.session_usage == {} and unchanged.context_messages == ()
    # Without the request, an empty append still carries the facts.
    kept = read(session, after=baseline.after_cursor)
    assert not kept.unchanged
    assert kept.session_usage["input_tokens"] == 4
    # Anything appended is read as usual.
    session.append(ChatMessage.note("hidden"))
    advanced = read(session, after=baseline.after_cursor, skip_unchanged=True)
    assert not advanced.unchanged and advanced.incremental
    assert advanced.session_usage["input_tokens"] == 4


def test_command_outcomes_follow_the_current_view_and_cursor(manager):
    session = manager.create("coder")

    def tool(name, call_id, command, status):
        body = json.dumps({"ok": True, "data": {"command_id": command, "status": status}})
        append_tool_fixture(
            session, ChatMessage.tool(tool_call_id=call_id, name=name, content=body)
        )

    tool("bash", "one", "cmd_one", "stopped")
    tool("read", "two", "cmd_unrelated", "stopped")
    tool("background_tasks", "three", "cmd_out", "not_run")
    tool("bash", "late", "cmd_one", "running")
    session.append(ChatMessage.note("Unrelated"))
    baseline = read(session, limit=1, include_command_statuses=True)
    assert baseline.command_statuses == {"cmd_one": "stopped", "cmd_out": "failed"}
    assert read(session).command_statuses == {}

    target = ChatMessage.user("new work")
    session.append_many(
        [
            target,
            ChatMessage.note(
                "The background command cmd_one (one) exited with code 0 after 1s.\n"
                "Output: (none)\n"
                "The background command cmd_two (two) exited with code 2 after 1s."
            ),
        ]
    )
    delta = read(session, after=baseline.after_cursor, include_command_statuses=True)
    assert delta.incremental
    assert delta.command_statuses == {"cmd_one": "completed", "cmd_two": "failed"}
    assert (
        read(session, after=delta.after_cursor, include_command_statuses=True).command_statuses
        == {}
    )

    session.apply_edit(target.id, [ChatMessage.user("replacement")])
    reset = read(session, after=delta.after_cursor, include_command_statuses=True)
    assert not reset.incremental
    assert reset.command_statuses == baseline.command_statuses


def test_session_usage_matches_the_canonical_python_aggregation(manager):
    session = manager.create("coder", session_id="usage-projection")
    messages = [
        ChatMessage.assistant(
            model="test",
            content="measured",
            usage={
                "input_tokens": 1_000_000_000,
                "output_tokens": 20,
                "cache_read_tokens": 60,
                "cache_write_tokens": 5,
                "reasoning_tokens": 7,
            },
        ),
        ChatMessage.assistant(
            model="test",
            content="estimated input",
            usage={
                "input_tokens": 1_000_000_080,
                "request_token_parts": {"input_tokens": [1_000_000_000, 80]},
                "cache_write_tokens": 2**80,
                "reported_cost_usd": 0.15,
                "output_tokens": 10,
                "input_tokens_estimated": True,
                "output_tokens_estimated": False,
                "estimated": True,
            },
        ),
        ChatMessage.assistant(
            model="test",
            content="estimated output",
            usage={
                "input_tokens": 50,
                "output_tokens": 12,
                "cache_read_tokens": 25,
                "input_tokens_estimated": False,
                "output_tokens_estimated": True,
                "estimated": True,
            },
        ),
    ]
    session.append(messages[0])  # Older history without Run attribution.
    assert read(session).run_usage is None
    session = session.start_run("second")
    steer = ChatMessage.user("adapt")
    session.append_many([messages[1], steer, messages[2]])
    complete_run(session, summary("second"))

    # Older writers accepted arbitrary SQLite integers. Two such values overflow SUM.
    manager.database.write(
        lambda connection: connection.execute(
            "UPDATE assistant_entries SET cache_write_tokens = 9223372036854775807 "
            "WHERE entry_key IN (SELECT entry_key FROM entries WHERE entry_id IN (?, ?))",
            (messages[1].id, messages[2].id),
        )
    )
    # The page contains only the footer. Both scopes include off-page steps.
    page = read(session, limit=1)
    assert page.session_usage == aggregate_session_usage(messages)
    assert page.run_usage == aggregate_session_usage(messages[1:])
    assert page.session_usage["input_tokens"] == 2_000_000_130
    assert page.session_usage["cache_write_tokens"] == 5
    reloaded = session.load_since()
    assert reloaded is not None
    assert [m.usage for m in reloaded.messages if m.role == "assistant"] == [
        m.usage for m in messages
    ]
    fork = asyncio.run(manager.fork(session.address))
    assert read(fork, limit=1).run_usage == page.run_usage
    # An edit can clip a single Run without changing its owner's spend.
    fork.apply_edit(steer.id, [ChatMessage.user("different steer")])
    clipped = read(fork, limit=1)
    assert clipped.session_usage == aggregate_session_usage([])
    assert clipped.run_usage == aggregate_session_usage(messages[1:2])
    source = manager.get(session.address)
    source.apply_edit(steer.id, [ChatMessage.user("other replacement")])
    edited = read(source, limit=1)
    assert edited.session_usage == page.session_usage
    assert edited.run_usage == clipped.run_usage
    asyncio.run(manager.archive(session.address))
    exported = {row["message_id"]: row["usage"] for row in manager.usage_history()}
    assert exported[messages[1].id] == messages[1].usage


def test_output_measurements_follow_the_full_current_view_across_pages_forks_and_edits(manager):
    session = manager.create("coder")
    question = ChatMessage.user("first")
    speed = {"output_tokens_per_second": 50, "first_token_ms": 900, "basis": "streaming"}
    measured = ChatMessage.assistant(
        content="long answer", model="provider/first", usage={"speed": speed}
    )
    next_question = ChatMessage.user("second")
    latency = {"first_token_ms": 20, "duration_ms": 25, "basis": "streaming"}
    short = ChatMessage.assistant(
        content="yes",
        model="provider/second",
        usage={"speed": {**latency, "output_tokens_per_second": 999}},
    )
    session.append_many([question, measured, next_question, short, ChatMessage.user("latest")])
    manager.database.write(
        lambda connection: connection.execute(
            "UPDATE assistant_entries SET usage_extra_json=json_set(usage_extra_json,"
            "'$.speed.tokens',1000000001) "
            "WHERE entry_key=(SELECT entry_key FROM entries WHERE entry_id=?)",
            (short.id,),
        )
    )
    expected_speed = {**speed, "model": measured.model, "message_id": measured.id}
    expected_latency = {**latency, "model": short.model, "message_id": short.id}
    newest = read(session, limit=1)
    assert newest.output_speed == expected_speed
    assert newest.output_latency == expected_latency
    assert all(message.role == "user" for message in newest.page.messages)
    older = read(session, before=newest.page.before_cursor, limit=1)
    assert (older.output_speed, older.output_latency) == (expected_speed, expected_latency)
    fork = asyncio.run(manager.fork(session.address))
    session.apply_edit(next_question.id, [ChatMessage.user("replacement")])
    reset = read(session, after=newest.after_cursor)
    assert not reset.incremental
    assert reset.output_speed == reset.output_latency == expected_speed
    inherited = read(fork, limit=1)
    assert (inherited.output_speed, inherited.output_latency) == (expected_speed, expected_latency)
    session.apply_edit(question.id, [ChatMessage.user("start again")])
    cleared = read(session)
    assert cleared.output_speed is None and cleared.output_latency is None
