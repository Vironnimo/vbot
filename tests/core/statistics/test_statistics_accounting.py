"""Durable Model accounting stays complete without inventing Session activity."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from core.database import create_data_snapshot, restore_data_snapshot
from core.runs import Run, RunExecutionOwner
from core.sessions import ChatSessionManager, SessionAddress
from core.statistics import ModelRouteUse, StatisticsService
from core.statistics._projection import CALL_COLUMNS
from core.statistics.index import StatisticsIndex
from core.usage import UsagePage, UsageRecorder
from core.utils.timestamps import format_canonical_timestamp
from tests.core.sessions.history_fixtures import complete_run
from tests.core.statistics.statistics_test_support import (
    BASE,
    StatisticsFactory,
    _admit,
    _assistant,
    _call,
    _compaction,
    _run_summary,
    _write_session,
)
from tests.core.usage.usage_test_support import read_ledger


@pytest.fixture
def accounting(
    tmp_path: Path,
    manager: ChatSessionManager,
    index: StatisticsIndex,
    statistics: StatisticsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[StatisticsService, ChatSessionManager, UsageRecorder]]:
    """A service over ``index`` whose durable Usage ledger starts every call at BASE."""
    recorder = UsageRecorder(tmp_path / "model-usage.db", session_source=manager)
    monkeypatch.setattr(
        "core.usage.usage.utc_now_timestamp", lambda: format_canonical_timestamp(BASE)
    )
    yield statistics(usage_recorder=recorder, index=index), manager, recorder
    recorder.close()


def _usage(service: StatisticsService, **request: Any) -> dict[str, Any]:
    usage: dict[str, Any] = service.report(sections=["usage"], **request)["usage"]
    return usage


def _session_records(report: dict[str, Any]) -> int:
    return sum(report["diagnostics"]["roles"]["session_records_by_role"].values())


@pytest.mark.asyncio
async def test_standalone_task_and_auxiliary_calls_count_without_fake_sessions(accounting):
    service, _manager, recorder = accounting
    kinds = [
        "speech_to_text",
        "text_to_speech",
        "image_understanding",
        "image_generation",
        "video_generation",
        "music_generation",
        "text_embedding",
        "decision",
        "live_voice",
        "live_voice_backend",
        "session_title",
        "group_title",
        "extension_sampling",
        "agent_description",
    ]
    for index, kind in enumerate(kinds):
        call = await recorder.start(
            model="tasks/model::private-connection",
            kind=kind,
            agent_id="main" if kind == "agent_description" else None,
        )
        await recorder.finish(
            call,
            {"input_tokens": 10, "output_tokens": 4, "reported_cost_usd": 0.25}
            if index == 0
            else None,
        )

    report = service.report(sections=["overview", "usage", "diagnostics"])

    assert report["overview"]["active_sessions"] == report["overview"]["active_agents"] == 0
    assert _session_records(report) == 0
    usage = report["usage"]
    totals = usage["totals"]
    assert totals["calls"] == len(kinds)
    assert totals["unreported_calls"] == totals["unpriced_calls"] == len(kinds) - 1
    assert totals["input_tokens"] == 10
    assert totals["reported_cost_usd"] == 0.25
    assert {row["key"] for row in usage["breakdowns"]["kind"]} == set(kinds)
    assert [row["key"] for row in usage["breakdowns"]["model"]] == ["tasks/model"]
    assert [row["key"] for row in usage["breakdowns"]["origin"]] == ["background"]
    assert usage["top_sessions"] == []
    assert {row["kind"] for row in usage["recent_calls"]} == set(kinds)
    assert {row["status"] for row in usage["recent_calls"]} == {"completed"}
    assert all(row["session_id"] is None for row in usage["recent_calls"])
    assert {row["kind"]: row["agent_id"] for row in usage["recent_calls"]} == {
        kind: "main" if kind == "agent_description" else "" for kind in kinds
    }


@pytest.mark.asyncio
async def test_model_route_usage_counts_completed_chat_requests_of_own_conversations(
    accounting, index: StatisticsIndex, monkeypatch: pytest.MonkeyPatch
):
    service, manager, recorder = accounting
    own = manager.create("main", session_id="own")
    helper = manager.create("main", session_id="helper").address
    system = manager.create("main", session_id="system")
    manager.set_metadata(helper, {"is_subagent_session": True})
    for session, kind in ((own, "user"), (system, "system")):
        run_id = f"{kind}-run"
        _admit(manager, session.address, run_id, kind)
        complete_run(
            session, _run_summary(status="completed", at=BASE, duration_ms=1, run_id=run_id)
        )
    model = "openai/gpt-5.2::api-key"
    for _ in range(2):
        await _call(
            recorder, {}, model=model, address=own.address, run_id="user-run",
            connection_id="openai:api-key",
        )  # fmt: skip
    # Chat before 2026-10-30 recorded no Connection.
    await _call(recorder, {}, model="openai/gpt-5.2", address=own.address, run_id="user-run")
    # Not counted: a failed request, a Sub-Agent's, a title and one before the window.
    await _call(
        recorder, {}, model=model, address=own.address, run_id="user-run",
        connection_id="openai:api-key", status="failed", failure="incomplete",
    )  # fmt: skip
    await _call(recorder, {}, model=model, address=helper, connection_id="openai:oauth")
    await _call(
        recorder, {}, model=model, address=system.address, run_id="system-run",
        connection_id="openai:oauth",
    )  # fmt: skip
    await _call(recorder, {}, model=model, kind="session_title", address=own.address)
    await _call(
        recorder, {}, model=model, address=own.address, run_id="user-run",
        connection_id="openai:oauth", at=BASE - timedelta(days=31),
    )  # fmt: skip
    # A legacy row can have lost its defining Session before this update.
    unknown = manager.create("main", session_id="reused")
    unresolved = await _call(
        recorder, {}, model=model, address=unknown.address, run_id="user-run",
        connection_id="openai:oauth",
    )  # fmt: skip
    manager.delete(unknown.address)
    replacement = manager.create("main", session_id=unknown.id)
    _admit(manager, replacement.address, "user-run")
    complete_run(
        replacement, _run_summary(status="completed", at=BASE, duration_ms=1, run_id="user-run")
    )

    expected = (
        ModelRouteUse("openai/gpt-5.2", "openai:api-key", 2),
        ModelRouteUse("openai/gpt-5.2", "", 1),
    )
    since = BASE - timedelta(days=30)
    # Ranking catches up retained Usage without discovering or projecting
    # unrelated Session histories, even with a cold index.
    with monkeypatch.context() as scoped:
        scoped.setattr(manager, "list_statistics_sessions", lambda **_: pytest.fail("global scan"))
        assert await service.model_route_usage_async(since=since) == expected
    entries = [await manager.archive(address) for address in (helper, own.address, system.address)]
    manager.create("main", session_id=helper.session_id)
    # Archiving does not turn a Sub-Agent request into human use. A new
    # Session at the old address cannot supply identity for that request.
    assert service.model_route_usage(since=since) == expected
    totals = _usage(service, since=since)["totals"]
    for archive in entries:
        claimed = manager.archive_ledger.begin_purge(archive.entry_id)
        while manager.archive_ledger.purge_next_session(claimed.entry_key):
            pass
        manager.archive_ledger.finish_purge(claimed.entry_key)
    index.discard()
    assert service.model_route_usage(since=since) == expected
    assert _usage(service, since=since)["totals"] == totals
    origin_by_id = {record.id: record.chat_origin for record in read_ledger(recorder)[1]}
    assert origin_by_id[unresolved] is None


@pytest.mark.asyncio
async def test_history_deduplicates_and_usage_survives_archive_delete_and_rebuild(
    accounting, index: StatisticsIndex
):
    service, manager, recorder = accounting
    session = manager.create("main")
    _admit(manager, session.address, "run", "cron")
    session = session.for_run("run")
    call = await recorder.start(
        model="chat/m", kind="chat", agent_id="main", session_id=session.id, run_id="run"
    )
    usage = await recorder.finish(
        call, {"input_tokens": 20, "output_tokens": 5, "reported_cost_usd": 0.1}
    )
    session.append(_assistant(model="chat/m", at=BASE, usage=usage))
    compaction = await recorder.start(
        model="summary/m", kind="compaction", agent_id="main", session_id=session.id, run_id="run"
    )
    compaction_usage = await recorder.finish(compaction, {"input_tokens": 30, "output_tokens": 3})
    checkpoint = _compaction(at=BASE + timedelta(seconds=1), before=100, after=30)
    session.append(
        replace(
            checkpoint,
            usage={
                **(checkpoint.usage or {}),
                "model_call": {"model": "summary/m", "usage": compaction_usage},
            },
        )
    )
    complete_run(
        session,
        _run_summary(
            status="completed", at=BASE + timedelta(seconds=2), duration_ms=2000, run_id="run"
        ),
    )
    other = _write_session(
        manager,
        "main",
        [_assistant(model="old/m", at=BASE, usage={"input_tokens": 7, "output_tokens": 2})],
    )

    report = service.report(sections=["usage", "diagnostics"])
    totals = report["usage"]["totals"]
    # The saved Chat and Compaction steps carry their ledger ids and count once.
    assert (totals["calls"], totals["input_tokens"]) == (3, 57)
    assert {row["key"]: row["calls"] for row in report["usage"]["breakdowns"]["kind"]} == {
        "chat": 2,
        "compaction": 1,
    }
    assert _session_records(report) > 0
    assert _usage(service)["totals"] == totals

    archived_entry = await manager.archive(session.address)
    manager.delete(SessionAddress(None, "main", other))
    archived = service.report(sections=["usage", "diagnostics"])
    assert _session_records(archived) == 0
    index.discard()
    for usage_report in (archived["usage"], _usage(service)):
        assert usage_report["totals"] == totals
        # Only Chat recorded the origin of the now unindexed Automation Run.
        assert {row["key"]: row["calls"] for row in usage_report["breakdowns"]["origin"]} == {
            "automation": 1,
            "user": 2,
        }
        assert {row["model"]: row["origin"] for row in usage_report["recent_calls"]} == {
            "chat/m": "automation",
            "summary/m": "user",
            "old/m": "user",
        }
    manager.archive_ledger.begin_restore(archived_entry.entry_id, {"target_id": None})
    manager.archive_ledger.commit_restore(archived_entry.entry_key)
    assert _usage(service)["totals"]["calls"] == 3


@pytest.mark.asyncio
async def test_deleted_session_keeps_its_saved_title_across_execution_groups(accounting, index):
    service, manager, recorder = accounting
    session = manager.create("main")
    manager.set_title(session.address, "Saved title")
    call = await _call(recorder, {}, kind="decision", owner_name="swarm", address=session.address)
    session.append(_assistant(model="legacy/m", at=BASE, usage={"input_tokens": 5}))
    service.warm_index()
    # An older request was indexed as ordinary before its receipt established
    # the Run owner. Its title must move to the group with the request.
    binding = manager.create_bound_temporary_session(
        SessionAddress(None, "temporary", "participant"),
        owner_name="swarm",
        group_id="group",
        participant_id="peer",
        config={},
    )
    owner = RunExecutionOwner("swarm", "group", "peer", binding.generation_id, "epoch")
    await manager.start_run(
        Run(run_id="owned", agent_id="main", session_id=session.id, execution_owner=owner)
    )
    pending_owner = await recorder.start(
        model="chat/m",
        kind="chat",
        agent_id="main",
        session_id=session.id,
        run_id="owned",
        session_title="Group title",
    )
    usage = await recorder.finish(pending_owner, {"input_tokens": 3})
    service.warm_index()
    writer = session.for_run("owned")
    writer.append(_assistant(model="chat/m", at=BASE, usage=usage))
    complete_run(writer, _run_summary(status="completed", at=BASE, duration_ms=1, run_id="owned"))
    service.warm_index()
    manager.delete(session.address)
    # Updating the untitled group request reverses unit order on rebuild.
    await recorder.update(call, {"input_tokens": 2})
    indexed = _usage(service)
    index.discard()
    for report in (indexed, _usage(service)):
        assert [row["session_title"] for row in report["top_sessions"]] == ["Saved title"]
        assert {row["session_title"] for row in report["recent_calls"]} == {"Saved title"}


@pytest.mark.asyncio
async def test_cumulative_updates_replace_counters_and_unchanged_reads_do_not_write(
    accounting, index: StatisticsIndex
):
    service, _manager, recorder = accounting
    call = await recorder.start(model="voice/m", kind="live_voice")
    assert _usage(service)["totals"]["unreported_calls"] == 1
    await recorder.update(call, {"input_tokens": 10, "output_tokens": 2})
    assert _usage(service)["totals"]["input_tokens"] == 10
    await recorder.finish(call, {"input_tokens": 16, "output_tokens": 5, "reported_cost_usd": 0})
    totals = _usage(service)["totals"]
    assert (totals["calls"], totals["input_tokens"], totals["output_tokens"]) == (1, 16, 5)
    assert totals["reported_cost_usd"] == 0.0
    with closing(sqlite3.connect(index.index_path)) as observer:
        before = observer.execute("PRAGMA data_version").fetchone()[0]
        assert _usage(service)["totals"] == totals
        service.warm_index()
        assert observer.execute("PRAGMA data_version").fetchone()[0] == before


@pytest.mark.asyncio
async def test_ledger_failure_propagates_without_discarding_index(
    accounting, index: StatisticsIndex, monkeypatch
):
    service, _manager, recorder = accounting
    call = await recorder.start(model="task/m", kind="decision")
    await recorder.finish(call, {"input_tokens": 1, "output_tokens": 1})
    service.report()
    original = index.index_path.read_bytes()

    def broken(_revision):
        raise sqlite3.DatabaseError("canonical usage unavailable")

    monkeypatch.setattr(recorder, "read_since", broken)
    with pytest.raises(sqlite3.DatabaseError, match="canonical usage unavailable"):
        service.report()
    assert index.index_path.read_bytes() == original


@pytest.mark.asyncio
async def test_auxiliary_requests_keep_request_windows_and_chat_cache_sequence(accounting):
    service, manager, recorder = accounting
    first = {"input_tokens": 4000, "output_tokens": 20, "cache_write_tokens": 4000}
    second = {"input_tokens": 4200, "output_tokens": 20, "cache_read_tokens": 4000}
    # Two Chat steps around an hour boundary with a title request between them.
    identifier = _write_session(
        manager,
        "main",
        [
            _assistant(model="chat/m", at=BASE - timedelta(seconds=1), usage=first),
            _assistant(model="chat/m", at=BASE + timedelta(seconds=1), usage=second),
        ],
    )
    call = await recorder.start(
        model="title/m", kind="title", agent_id="main", session_id=identifier
    )
    await recorder.finish(call, {"input_tokens": 1, "output_tokens": 1})

    report = service.report(sections=["usage", "diagnostics"])
    assert report["usage"]["totals"]["calls"] == 3
    cache = report["diagnostics"]["cache"]
    assert cache["suspected_breaks"]["evaluated_turns"] == 1
    assert cache["suspected_breaks"]["suspected_turns"] == 0
    assert cache["lowest_hit_rate_sessions"][0]["turns"] == 2
    narrow = _usage(service, since=BASE, until=BASE + timedelta(seconds=1))
    assert narrow["totals"]["calls"] == 2
    assert [row["kind"] for row in narrow["recent_calls"]] == ["chat", "title"]


@pytest.mark.asyncio
async def test_run_activity_counts_unsaved_and_auxiliary_attempts(accounting):
    service, manager, recorder = accounting
    session = manager.create("main").start_run("run")
    session.append(
        _assistant(model="chat/m", at=BASE, usage={"input_tokens": 5, "output_tokens": 1})
    )
    complete_run(
        session,
        _run_summary(
            status="completed", at=BASE + timedelta(seconds=2), duration_ms=2000, run_id="run"
        ),
    )
    for kind, model, status in [
        ("chat", "retry/m", "failed"),
        ("image_generation", "image/m", "completed"),
    ]:
        call = await recorder.start(
            model=model, kind=kind, agent_id="main", session_id=session.id, run_id="run"
        )
        await recorder.finish(call, {"input_tokens": 10, "output_tokens": 2}, status=status)

    activity = service.run_activity(since=BASE, until=BASE + timedelta(seconds=3))

    assert activity.runs[0].measured_input_tokens == 25
    assert activity.runs[0].measured_output_tokens == 5
    assert activity.runs[0].models == ["chat/m", "image/m", "retry/m"]
    usage = _usage(service)
    assert {row["key"]: row["calls"] for row in usage["breakdowns"]["kind"]} == {
        "chat": 2,
        "image_generation": 1,
    }
    assert usage["totals"]["failed_calls"] == 1
    assert {row["key"]: row["runs"] for row in usage["breakdowns"]["model"]} == {
        "chat/m": 1,
        "retry/m": 1,
        "image/m": 1,
    }
    [run] = usage["top_runs"]
    assert (run["calls"], run["input_tokens"], run["duration_ms"]) == (3, 25, 2000)
    assert sorted(run["models"]) == ["chat/m", "image/m", "retry/m"]


@pytest.mark.asyncio
async def test_run_activity_lists_running_and_extension_runs(accounting):
    service, manager, _recorder = accounting
    binding = manager.create_bound_temporary_session(
        SessionAddress(None, "temporary", "participant"),
        owner_name="swarm",
        group_id="group",
        participant_id="peer",
        config={},
    )
    owner = RunExecutionOwner("swarm", "group", "peer", binding.generation_id, "epoch")
    await manager.start_run(
        Run(
            run_id="open",
            agent_id=binding.address.agent_id,
            session_id=binding.address.session_id,
            execution_owner=owner,
        )
    )
    session = manager.get(binding.address).for_run("open")
    session.append(_assistant(model="chat/m", at=BASE, usage={"input_tokens": 5}))

    # A running Run has no end, so it overlaps every interval after its start.
    activity = service.run_activity(since=BASE, until=datetime.now(UTC) + timedelta(hours=1))

    [run] = activity.runs
    assert (run.agent_id, run.status, run.completed_at) == ("extension:swarm", "running", None)
    assert run.measured_input_tokens == 5


@pytest.mark.asyncio
async def test_group_usage_includes_tasks_only_in_the_owned_run_with_bounded_work(
    accounting, index: StatisticsIndex
):
    service, manager, recorder = accounting
    binding = manager.create_bound_temporary_session(
        SessionAddress(None, "temporary", "participant"),
        owner_name="swarm",
        group_id="group",
        participant_id="peer",
        config={},
    )
    session = manager.create("main")
    owner = RunExecutionOwner("swarm", "group", "peer", binding.generation_id, "epoch")
    await manager.start_run(
        Run(run_id="owned", agent_id="main", session_id=session.id, execution_owner=owner)
    )
    session = session.for_run("owned")
    session.append(
        _assistant(model="chat/m", at=BASE, usage={"input_tokens": 5, "output_tokens": 1})
    )
    for run, tokens in [("owned", 10), ("outside", 100)]:
        call = await recorder.start(
            model="task/m", kind="decision", agent_id="main", session_id=session.id, run_id=run
        )
        await recorder.finish(call, {"input_tokens": tokens, "output_tokens": 2})

    report = await service.group_usage(owner_name="swarm", group_id="group")

    assert report["activity"]["totals"]["calls"] == 2
    assert report["activity"]["totals"]["input_tokens"] == 15
    assert report["participants"][0]["activity"]["totals"]["calls"] == 2

    # Count actual SQLite work, rather than timing or planner-specific text.
    # The index is disposable: seed unrelated projected requests directly so
    # this regression does not need thousands of canonical fsyncs.
    database = index._database.get()
    connection = database.writer

    async def measured_report():
        steps = 0

        def progress():
            nonlocal steps
            steps += 100
            return 0

        connection.set_progress_handler(progress, 100)
        try:
            result = await service.group_usage(owner_name="swarm", group_id="group")
        finally:
            connection.set_progress_handler(None, 0)
        return result, steps

    before, baseline_steps = await measured_report()

    def seed_unrelated(connection):
        source = connection.execute(
            f"SELECT {CALL_COLUMNS} FROM stat_usage_calls ORDER BY session_key, seq LIMIT 1"
        ).fetchone()
        assert source is not None
        source = tuple(source)
        last_seq = connection.execute("SELECT MAX(seq) FROM stat_usage_records").fetchone()[0]
        unrelated_key = connection.execute(
            "INSERT INTO stat_usage_units "
            "(project_id, agent_id, session_id, owner_name, group_id) "
            "VALUES ('', 'unrelated', 'other-session', 'swarm', 'other-group') "
            "RETURNING session_key"
        ).fetchone()[0]
        sequences = range(last_seq + 1, last_seq + 20_001)
        connection.executemany(
            "INSERT INTO stat_usage_records "
            "(seq, session_key, call_id, timestamp, instant, run_id, status) "
            "SELECT ?, ?, ?, timestamp, instant, 'owned', status "
            "FROM stat_usage_records WHERE seq = ?",
            [(seq, unrelated_key, f"unrelated-{seq}", source[1]) for seq in sequences],
        )
        connection.executemany(
            f"INSERT INTO stat_usage_calls ({CALL_COLUMNS}) "
            f"VALUES ({', '.join('?' for _ in source)})",
            [(unrelated_key, seq, *source[2:]) for seq in sequences],
        )

    database.write(seed_unrelated)
    after, expanded_steps = await measured_report()

    assert before == report == after
    assert baseline_steps > 0
    # Fixed selected Runs must not walk 20,000 unrelated requests, even when
    # those requests reuse the Run id under a different Session and group.
    assert expanded_steps <= baseline_steps * 2


@pytest.mark.asyncio
async def test_takeover_keeps_all_run_usage_without_reassigning_durable_calls(
    accounting, statistics, index
):
    _service, manager, recorder = accounting
    service = statistics(("before", "main"), usage_recorder=recorder, index=index)
    binding = manager.create_bound_temporary_session(
        SessionAddress(None, "temporary", "participant"),
        owner_name="swarm",
        group_id="group",
        participant_id="peer",
        config={},
    )
    session = manager.create("before")
    manager.set_title(session.address, "Original title")
    owner = RunExecutionOwner("swarm", "group", "peer", binding.generation_id, "epoch")
    await manager.start_run(
        Run(run_id="owned", agent_id="before", session_id=session.id, execution_owner=owner)
    )
    session = session.for_run("owned")
    generation = manager.list_history_versions([session.address])[session.address][0]
    call = await recorder.start(
        model="chat/m",
        kind="chat",
        agent_id="before",
        session_id=session.id,
        session_title="Original title",
        run_id="owned",
        owner_name=owner.extension,
        group_id=owner.group_id,
        session_generation_id=generation,
        session_owner_name="",
        chat_origin="extension",
    )
    usage = await recorder.finish(call, {"input_tokens": 5, "output_tokens": 1})
    session.append(_assistant(model="chat/m", at=BASE, usage=usage))
    complete_run(
        session,
        _run_summary(
            status="completed", at=BASE + timedelta(seconds=2), duration_ms=2000, run_id="owned"
        ),
    )
    for agent, identifier, tokens in [("before", session.id, 10), ("main", "unrelated", 100)]:
        call = await recorder.start(
            model="task/m",
            kind="decision",
            agent_id=agent,
            session_id=identifier,
            run_id="owned",
            session_title="Saved unavailable title" if identifier == "unrelated" else None,
            owner_name=owner.extension if agent == "before" else None,
            group_id=owner.group_id if agent == "before" else None,
        )
        await recorder.finish(call, {"input_tokens": tokens, "output_tokens": 2})
    # Both the admitted Chat and an auxiliary request with no Assistant receipt
    # capture the ordinary Session at dispatch, before history imports can help.
    grouped = [record for record in read_ledger(recorder)[1] if record.owner_name]
    assert [record.session_owner_name for record in grouped] == ["", ""]
    service.report()

    # Older ledgers already had both execution owners and a fully advanced
    # Session-history cursor. Only retained generation evidence is needed.
    def before_session_attribution(connection):
        connection.execute(
            "UPDATE usage_calls SET session_owner_name=NULL WHERE owner_name='swarm'"
        )
        connection.execute(
            "UPDATE usage_imports SET name='retained-chat-origins' "
            "WHERE name='retained-request-attribution'"
        )

    recorder.database.write(before_session_attribution)

    moved_address = SessionAddress(None, "main", session.id)
    await manager.move(session.address, moved_address)
    manager.set_title(moved_address, "Moved title")
    # Group-only reconciliation must retire the old address even though it
    # deliberately keeps unrelated index scopes.
    group = await service.group_usage(owner_name="swarm", group_id="group")
    assert group["activity"]["totals"]["input_tokens"] == 15
    with closing(sqlite3.connect(index.index_path)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM stat_sessions WHERE session_id = ?", (session.id,)
        ).fetchone() == (1,)
        assert connection.execute("SELECT SUM(calls) FROM agg_usage").fetchone() == (3,)

    activity = service.run_activity(since=BASE, until=BASE + timedelta(seconds=3))
    assert activity.runs[0].agent_id == "main"
    assert activity.runs[0].measured_input_tokens == 15
    assert activity.runs[0].measured_output_tokens == 3
    assert activity.runs[0].models == ["chat/m", "task/m"]
    group = await service.group_usage(owner_name="swarm", group_id="group")
    assert group["activity"]["totals"]["calls"] == 2
    assert group["activity"]["totals"]["input_tokens"] == 15
    usage = _usage(service)
    assert (usage["totals"]["calls"], usage["totals"]["input_tokens"]) == (3, 115)
    chat = next(row for row in usage["recent_calls"] if row["model"] == "chat/m")
    assert (chat["agent_id"], chat["session_title"]) == ("before", "Moved title")
    charged = await recorder.execution_totals("swarm", "group")
    assert (charged["calls"], charged["input_tokens"]) == (2, 15)
    assert [
        record.session_owner_name for record in read_ledger(recorder)[1] if record.owner_name
    ] == ["", ""]

    # Reusing the old address and Run id creates no association with the moved
    # generation, even when new requests have no saved Assistant Usage.
    replacement = manager.create("before", session_id=session.id)
    manager.set_title(replacement.address, "Replacement title")
    await manager.start_run(Run(run_id="owned", agent_id="before", session_id=session.id))
    call = await recorder.start(
        model="task/new", kind="decision", agent_id="before", session_id=session.id, run_id="owned"
    )
    await recorder.finish(call, {"input_tokens": 7})
    complete_run(
        replacement.for_run("owned"),
        _run_summary(
            status="completed", at=BASE + timedelta(seconds=2), duration_ms=2000, run_id="owned"
        ),
    )
    rows = {
        row.agent_id: row
        for row in service.run_activity(since=BASE, until=BASE + timedelta(seconds=3)).runs
    }
    assert (rows["main"].measured_input_tokens, rows["before"].measured_input_tokens) == (15, 7)
    assert rows["before"].models == ["task/new"]

    # Missing provenance cannot borrow a later Session at that public address.
    unrelated = manager.create("main", session_id="unrelated")
    manager.set_title(unrelated.address, "Unrelated replacement")
    usage = _usage(service)
    unknown = next(row for row in usage["recent_calls"] if row["session_id"] == "unrelated")
    assert unknown["session_title"] == "Saved unavailable title"
    titles = {
        row["model"]: row["session_title"]
        for row in usage["recent_calls"]
        if row["session_id"] == session.id
    }
    assert titles["chat/m"] == titles["task/m"] == "Moved title"
    assert titles["task/new"] == "Replacement title"
    related = [row for row in usage["top_sessions"] if row["session_id"] == session.id]
    assert {(row["session_title"], row["input_tokens"]) for row in related} == {
        ("Moved title", 15),
        ("Replacement title", 7),
    }
    manager.set_title(moved_address, "")
    calls = _usage(service)["recent_calls"]
    assert next(row["session_title"] for row in calls if row["model"] == "chat/m") is None
    manager.delete(moved_address)
    index.discard()
    calls = _usage(service)["recent_calls"]
    assert next(row["agent_id"] for row in calls if row["model"] == "chat/m") == "before"


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["incoming", "saved"])
async def test_partial_counters_remain_incomplete_and_count_what_they_report(accounting, legacy):
    service, _manager, recorder = accounting
    partial = await recorder.start(model="task/m", kind="speech_to_text")
    counters = {"input_tokens": 12, "input_tokens_estimated": True, "output_tokens": 2**64}
    saved = await recorder.finish(partial, counters)
    assert "output_tokens" not in saved
    if legacy:
        # An older recorder could store the unsupported integer as JSON.
        await recorder.database.write_async(
            lambda connection: connection.execute(
                "UPDATE usage_calls SET usage_json = ? WHERE id = ?",
                (json.dumps(counters), partial),
            )
        )
    details = await recorder.start(model="task/m", kind="live_voice")
    await recorder.finish(details, {"cache_read_tokens": 7, "reasoning_tokens": 4})

    totals = _usage(service)["totals"]

    assert (totals["calls"], totals["unreported_calls"]) == (2, 2)
    assert (totals["input_tokens"], totals["estimated_input_tokens"]) == (12, 12)
    assert totals["output_tokens"] == 0
    assert (totals["cache_read_tokens"], totals["reasoning_tokens"]) == (7, 4)


@pytest.mark.asyncio
async def test_restored_ledger_revision_rebuilds_its_projection(accounting, monkeypatch):
    service, _manager, recorder = accounting
    first = await recorder.start(model="task/m", kind="decision")
    await recorder.finish(first, {"input_tokens": 10, "output_tokens": 1})
    saved_revision, saved_records = read_ledger(recorder)
    second = await recorder.start(model="task/m", kind="decision")
    await recorder.finish(second, {"input_tokens": 20, "output_tokens": 2})
    assert _usage(service)["totals"]["calls"] == 2

    def restored(revision=0):
        # The same ledger id with a shorter history, as after an outside file copy.
        return iter(
            [
                UsagePage(
                    saved_revision,
                    tuple(record for record in saved_records if record.revision > revision),
                )
            ]
        )

    monkeypatch.setattr(recorder, "read_since", restored)
    totals = _usage(service)["totals"]
    assert (totals["calls"], totals["input_tokens"]) == (1, 10)


@pytest.mark.asyncio
async def test_windowed_extension_activity_includes_requests_without_saved_output(accounting):
    service, manager, recorder = accounting
    binding = manager.create_bound_temporary_session(
        SessionAddress(None, "temporary", "participant"),
        owner_name="swarm",
        group_id="group",
        participant_id="peer",
        config={},
    )
    call = await recorder.start(
        model="task/m",
        kind="decision",
        agent_id=binding.address.agent_id,
        session_id=binding.address.session_id,
    )
    await recorder.finish(call, {"input_tokens": 10, "output_tokens": 2})

    report = service.report(since=BASE, until=BASE + timedelta(seconds=1))

    assert _session_records(report) == 0
    assert report["usage"]["totals"]["calls"] == 1
    activity = report["extensions"]["extensions"][0]["activity"]
    assert (activity["totals"]["calls"], activity["totals"]["input_tokens"]) == (1, 10)
    assert activity["last_activity"] == format_canonical_timestamp(BASE)


def _models(service: StatisticsService) -> set[str]:
    return {row["key"] for row in _usage(service)["breakdowns"]["model"]}


@pytest.mark.asyncio
async def test_a_restart_continues_the_projection_and_a_restore_rebuilds_it(
    accounting, index: StatisticsIndex, statistics: StatisticsFactory, monkeypatch
):
    service, manager, recorder = accounting
    root = recorder.database.path.parent
    for model in ("task/a", "task/b"):
        call = await recorder.start(model=model, kind="decision")
        await recorder.finish(call, {"input_tokens": 10, "output_tokens": 1})
    snapshot = create_data_snapshot(
        root, reason="test", databases=(recorder.database, manager.database)
    )
    assert snapshot is not None
    later = await recorder.start(model="task/c", kind="decision")
    await recorder.finish(later, {"input_tokens": 10, "output_tokens": 1})
    assert _models(service) == {"task/a", "task/b", "task/c"}
    projected = read_ledger(recorder)[0]
    path = recorder.database.path
    recorder.close()

    # A restarted service over the same index reads only after its revision and
    # leaves the unchanged projection untouched.
    reopened = UsageRecorder(path)
    try:
        reads: list[int] = []
        read_since = reopened.read_since

        def recorded(revision: int = 0) -> Iterator[UsagePage]:
            reads.append(revision)
            return read_since(revision)

        monkeypatch.setattr(reopened, "read_since", recorded)
        restarted = statistics(usage_recorder=reopened, index=index)
        with closing(sqlite3.connect(index.index_path)) as observer:
            before = observer.execute("PRAGMA data_version").fetchone()[0]
            assert _models(restarted) == {"task/a", "task/b", "task/c"}
            assert observer.execute("PRAGMA data_version").fetchone()[0] == before
        assert reads == [projected]
    finally:
        reopened.close()

    # The restored ledger keeps its identity, and new work catches up with the
    # projected revision before the next report: only the restore tells them apart.
    restore_data_snapshot(root, snapshot, names=("model_usage",))
    restored = UsageRecorder(path)
    try:
        call = await restored.start(model="task/d", kind="decision")
        await restored.finish(call, {"input_tokens": 10, "output_tokens": 1})
        assert read_ledger(restored)[0] == projected
        rebuilt = statistics(usage_recorder=restored, index=index)
        assert _models(rebuilt) == {"task/a", "task/b", "task/d"}
    finally:
        restored.close()
