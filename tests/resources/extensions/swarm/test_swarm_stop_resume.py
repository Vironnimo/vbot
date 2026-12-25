"""Swarm stop and resume: retained Sessions, replayed requests and continued work."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from resources.extensions.swarm.store import SwarmStoreError
from tests.core.chat.chat_loop_support import StubAdapter
from tests.resources.extensions.swarm.swarm_test_support import (
    SWARM_COORDINATION_TIMEOUT_SECONDS,
    PausedSwarmAdapter,
    delivery_request,
    settled,
    single_participant_profile,
    wait_idle,
)


@pytest.mark.asyncio
async def test_pending_start_does_not_block_stopping_another_swarm(
    lifecycle, tmp_path, monkeypatch
):
    service = lifecycle.service
    profile = await single_participant_profile(lifecycle, tmp_path)
    other = await service.management.operation(
        "swarms.start",
        {"profile_id": profile["id"], "prompt": "other", "request_id": "other"},
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    original = lifecycle.groups.start

    async def held(handle, participant_id, run_input):
        entered.set()
        await release.wait()
        return await original(handle, participant_id, run_input)

    monkeypatch.setattr(lifecycle.groups, "start", held)
    starting = asyncio.create_task(
        service.management.operation(
            "swarms.start",
            {"profile_id": profile["id"], "prompt": "pending", "request_id": "pending"},
        )
    )
    try:
        async with asyncio.timeout(SWARM_COORDINATION_TIMEOUT_SECONDS):
            await entered.wait()
            stopped = await service.management.operation(
                "swarms.stop",
                {"swarm_id": other["swarm_id"], "request_id": "stop-other"},
            )
            assert stopped["state"] in {"stopped", "cancelled"}
            assert not starting.done()
    finally:
        release.set()
        await starting


@pytest.mark.asyncio
async def test_stop_waiting_on_a_wake_scan_precedes_the_next_scan(board, monkeypatch):
    sid = board.swarm["id"]
    await board.store.set_swarm_state(sid, "idle")
    scanning, release = asyncio.Event(), asyncio.Event()
    open_group = board.groups.open_group
    scans = 0

    async def held(group_id):
        nonlocal scans
        scans += 1
        scanning.set()
        await release.wait()
        return await open_group(group_id)

    monkeypatch.setattr(board.groups, "open_group", held)
    board.service._enqueue_wakes(sid)
    await scanning.wait()
    # A busy Board keeps requesting scans while the current one is admitting Runs.
    board.service._enqueue_wakes(sid)
    asyncio.get_running_loop().call_soon(release.set)
    await board.service.management.operation("swarms.stop", {"swarm_id": sid, "request_id": "stop"})
    assert scans == 1


@pytest.mark.asyncio
async def test_resume_during_wake_admission_keeps_the_active_participant(
    lifecycle, tmp_path, monkeypatch
):
    service = lifecycle.service
    adapter = PausedSwarmAdapter(pause_at=2)
    lifecycle.runtime.adapter = adapter
    profile = await single_participant_profile(lifecycle, tmp_path)
    started = await service.management.operation(
        "swarms.start",
        {"profile_id": profile["id"], "prompt": "goal", "request_id": "start"},
    )
    sid = started["swarm_id"]
    await lifecycle.runtime.chat_run_manager.get(started["runs"][0]["run_id"]).wait()
    await wait_idle(service, sid)
    entered = asyncio.Event()
    release = asyncio.Event()
    original = lifecycle.groups.start

    async def held(handle, participant_id, run_input):
        # The facade has admitted the Run, but Swarm has not recorded it yet.
        result = await original(handle, participant_id, run_input)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(lifecycle.groups, "start", held)
    await service.store.post_human(sid, text="wake sentinel", request_id="post")
    waking = asyncio.create_task(service._schedule_wakes(sid))
    resuming = None
    try:
        async with asyncio.timeout(SWARM_COORDINATION_TIMEOUT_SECONDS):
            await entered.wait()
            await adapter.started.wait()
            resuming = asyncio.create_task(
                service.management.operation(
                    "swarms.resume",
                    {"swarm_id": sid, "request_id": "resume"},
                )
            )
            release.set()
            await waking
            result = await resuming
            assert all("error" not in item for item in result["runs"])
            snapshot = await service.store.get_swarm(sid)
            assert snapshot["participants"][0]["state"] == "running"
            assert (
                len(
                    lifecycle.runtime.chat_sessions.owned_runs(
                        owner_name="swarm",
                        group_id=sid,
                    )
                )
                == 2
            )
    finally:
        release.set()
        adapter.release.set()
        await asyncio.gather(waking, *([resuming] if resuming else []), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("reminder_enabled", [True, False])
async def test_stop_resume_preserves_one_initial_input_for_unfinished_participant(
    lifecycle, tmp_path, monkeypatch, reminder_enabled
):
    """A stopped waiting participant resumes from its Session without replaying the initial goal."""
    from resources.extensions.swarm.agent_text import DEFAULT_REMINDERS, REMINDER_TEXTS

    monkeypatch.setitem(REMINDER_TEXTS, "resume", "resume-guidance-sentinel")

    lifecycle.runtime.adapter = StubAdapter(
        [
            {"content": "Run finished"},
            {"content": "Run finished"},
            {"content": "completion recorded"},
        ]
    )
    profile = await lifecycle.service.store.save_profile(
        {
            "schema_version": 1,
            "slug": "resume",
            "reminders": {**DEFAULT_REMINDERS, "resume": reminder_enabled},
            "name": "Resume participant",
            "participants": [{"model": "fixture/model", "count": 1}],
            "working_directory": {"kind": "directory", "path": str(tmp_path)},
            "tool_access": {"mode": "selected", "allowed": []},
        },
        expected_revision=None,
    )
    started = await lifecycle.service.management.operation(
        "swarms.start",
        {"profile_id": profile["id"], "prompt": "shared goal", "request_id": "initial"},
    )
    await lifecycle.runtime.chat_run_manager.get(started["runs"][0]["run_id"]).wait()
    await lifecycle.service.management.operation(
        "swarms.stop", {"swarm_id": started["swarm_id"], "request_id": "stop"}
    )
    assert (await lifecycle.service.store.get_swarm(started["swarm_id"]))["state"] == "cancelled"

    resumed = await lifecycle.service.management.operation(
        "swarms.resume", {"swarm_id": started["swarm_id"], "request_id": "resume"}
    )
    resumed_run_id = resumed["runs"][0]["run_id"]
    await lifecycle.runtime.chat_run_manager.get(resumed_run_id).wait()
    binding = (await lifecycle.groups.list(started["swarm_id"]))[0]
    history = lifecycle.runtime.chat_sessions.get(binding.address).load()
    inputs = [message.content for message in history if message.role == "user"]
    assert len(inputs) == 1 and '"message_id": "#0"' in inputs[0]
    assert "shared goal" not in inputs[0]
    resumed_messages = lifecycle.runtime.adapter.requests[-1]["messages"]
    assert (
        any(
            "resume-guidance-sentinel" in str(message.get("content", ""))
            for message in resumed_messages
        )
        is reminder_enabled
    )
    assert all(
        message.get("content") != "<system-reminder>\n\n</system-reminder>"
        for message in resumed_messages
    )
    assert (
        await lifecycle.groups.owned_run(started["swarm_id"], resumed_run_id)
    ).record.terminal_status == ("completed")


class SlowClosingAdapter(StubAdapter):
    """Keeps a successful Run active while the Provider connection closes."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        super().__init__(responses)
        self.close_started = asyncio.Event()
        self.release_close = asyncio.Event()

    async def aclose(self) -> None:
        self.close_started.set()
        await self.release_close.wait()


@pytest.mark.asyncio
async def test_run_completion_never_closes_the_swarm(lifecycle, tmp_path, monkeypatch):
    """A completed Run leaves its execution group open, including after slow cleanup."""

    adapter = SlowClosingAdapter(
        [
            {"content": "Run finished"},
            {"content": "completion recorded"},
        ]
    )
    lifecycle.runtime.adapter = adapter
    close_calls: list[str] = []
    original_close_group = lifecycle.groups.close_group

    async def close_group(group_id: str, reason: str = "extension"):
        close_calls.append(group_id)
        return await original_close_group(group_id, reason)

    monkeypatch.setattr(lifecycle.groups, "close_group", close_group)
    profile = await lifecycle.service.store.save_profile(
        {
            "schema_version": 1,
            "slug": "slow-close",
            "name": "Slow close",
            "participants": [{"model": "fixture/model", "count": 1}],
            "working_directory": {"kind": "directory", "path": str(tmp_path)},
            "tool_access": {"mode": "selected", "allowed": []},
        },
        expected_revision=None,
    )
    started = await lifecycle.service.management.operation(
        "swarms.start",
        {"profile_id": profile["id"], "prompt": "shared goal", "request_id": "initial"},
    )
    run = lifecycle.runtime.chat_run_manager.get(started["runs"][0]["run_id"])
    await adapter.close_started.wait()
    for _ in range(10):
        await asyncio.sleep(0)
    assert close_calls == []
    assert run.status.value == "running"
    adapter.release_close.set()
    await run.wait()

    assert (await wait_idle(lifecycle.service, started["swarm_id"]))["state"] == "idle"
    assert close_calls == []


@pytest.mark.asyncio
async def test_old_stop_retry_preserves_a_new_resume(lifecycle, tmp_path):
    adapter = PausedSwarmAdapter()
    lifecycle.runtime.adapter = adapter
    profile = await single_participant_profile(lifecycle, tmp_path)
    started = await lifecycle.service.management.operation(
        "swarms.start", {"profile_id": profile["id"], "prompt": "goal", "request_id": "start"}
    )
    await lifecycle.runtime.chat_run_manager.get(started["runs"][0]["run_id"]).wait()
    stop = {"swarm_id": started["swarm_id"], "request_id": "old-stop"}
    stopped = await lifecycle.service.management.operation("swarms.stop", stop)
    resumed = await lifecycle.service.management.operation(
        "swarms.resume", {"swarm_id": started["swarm_id"], "request_id": "new-resume"}
    )
    # Wait for the ordering barrier.
    await asyncio.wait_for(adapter.started.wait(), timeout=SWARM_COORDINATION_TIMEOUT_SECONDS)
    run = lifecycle.runtime.chat_run_manager.get(resumed["runs"][0]["run_id"])
    replay = await lifecycle.service.management.operation("swarms.stop", stop)
    assert replay == {**stopped, "replayed": True}
    assert run.status.value == "running"
    replay = await lifecycle.service.management.operation(
        "swarms.resume", {"swarm_id": started["swarm_id"], "request_id": "new-resume"}
    )
    assert replay == {**resumed, "replayed": True}
    assert run.status.value == "running"
    adapter.pause_at = 3
    adapter.started.clear()
    await lifecycle.service.management.operation(
        "swarms.stop", {"swarm_id": started["swarm_id"], "request_id": "second-stop"}
    )
    latest = await lifecycle.service.management.operation(
        "swarms.resume", {"swarm_id": started["swarm_id"], "request_id": "latest-resume"}
    )
    await asyncio.wait_for(adapter.started.wait(), timeout=SWARM_COORDINATION_TIMEOUT_SECONDS)
    current = lifecycle.runtime.chat_run_manager.get(latest["runs"][0]["run_id"])
    for operation, arguments, original in [
        ("swarms.stop", stop, stopped),
        (
            "swarms.resume",
            {"swarm_id": started["swarm_id"], "request_id": "new-resume"},
            resumed,
        ),
        (
            "swarms.start",
            {"profile_id": profile["id"], "prompt": "goal", "request_id": "start"},
            started,
        ),
    ]:
        replay = await lifecycle.service.management.operation(operation, arguments)
        assert replay == {**original, "replayed": True}
        assert current.status.value == "running"
    assert (
        len(
            lifecycle.runtime.chat_sessions.owned_runs(
                owner_name="swarm", group_id=started["swarm_id"]
            )
        )
        == 3
    )


@pytest.mark.asyncio
async def test_selective_resume_rejects_callbacks_from_the_stopped_epoch(board):
    sid = board.swarm["id"]
    first, second = (delivery_request(board, peer) for peer in (0, 1))
    await board.runtime.before_request(first)
    await board.runtime.before_request(second)
    await board.service.management.operation("swarms.stop", {"swarm_id": sid, "request_id": "stop"})
    peer = second.binding.participant_id
    resumed = await board.store.begin_resume(
        sid, request_id="resume", actor="user", participant_id=peer
    )
    handle = await board.groups.open_group(sid)
    await board.store.bind_execution_epoch(
        sid, expected_epoch=resumed["epoch"], execution_epoch=handle.epoch
    )
    await board.store.set_swarm_state(sid, "running")
    await board.store.record_run_started(
        sid, peer, run_id="current", expected_epoch=resumed["epoch"]
    )

    await board.runtime.run_finished(first, outcome="success")
    with pytest.raises(SwarmStoreError, match="stale_epoch"):
        await board.runtime.before_request(second)
    participants = (await board.store.get_swarm(sid))["participants"]
    assert participants[0]["state"] == "cancelled"
    assert participants[1]["lifecycle_run_id"] == "current"


@pytest.mark.asyncio
async def test_stop_does_not_report_expected_late_completion_as_failure(
    lifecycle, tmp_path, caplog
):
    adapter = PausedSwarmAdapter(pause_at=1)
    lifecycle.runtime.adapter = adapter
    profile = await lifecycle.service.store.save_profile(
        {
            "schema_version": 1,
            "slug": "stop-feedback",
            "name": "Stop feedback",
            "participants": [{"model": "fixture/model", "count": 1}],
            "working_directory": {"kind": "directory", "path": str(tmp_path)},
            "tool_access": {"mode": "selected", "allowed": []},
        },
        expected_revision=None,
    )
    started = await lifecycle.service.management.operation(
        "swarms.start", {"profile_id": profile["id"], "prompt": "goal", "request_id": "start"}
    )
    run = lifecycle.runtime.chat_run_manager.get(started["runs"][0]["run_id"])
    async with asyncio.timeout(SWARM_COORDINATION_TIMEOUT_SECONDS):
        while not adapter.requests:
            await asyncio.sleep(0.01)
    await lifecycle.service.management.operation(
        "swarms.stop", {"swarm_id": started["swarm_id"], "request_id": "stop"}
    )
    assert run.status.value == "cancelled"
    assert not [record for record in caplog.records if record.exc_info]


@pytest.mark.asyncio
async def test_participant_inspection_failure_is_not_reported_as_idle(
    lifecycle, tmp_path, monkeypatch
):
    profile = await lifecycle.service.store.save_profile(
        {
            "schema_version": 1,
            "slug": "inspect-feedback",
            "name": "Inspect feedback",
            "participants": [{"model": "fixture/model", "count": 1}],
            "working_directory": {"kind": "directory", "path": str(tmp_path)},
            "tool_access": {"mode": "selected", "allowed": []},
        },
        expected_revision=None,
    )
    started = await lifecycle.service.management.operation(
        "swarms.start", {"profile_id": profile["id"], "prompt": "goal", "request_id": "start"}
    )
    await lifecycle.runtime.chat_run_manager.get(started["runs"][0]["run_id"]).wait()

    async def broken(*_args):
        raise RuntimeError("inspection sentinel")

    monkeypatch.setattr(lifecycle.groups, "owned_runs", broken)
    with pytest.raises(RuntimeError):
        await lifecycle.service.management.operation(
            "swarms.get", {"swarm_id": started["swarm_id"]}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "during_stop"), [("all", False), ("pull", False), ("idle", True)])
async def test_human_post_after_stop_continues_same_session_once(
    lifecycle, tmp_path, monkeypatch, during_stop, mode
):
    adapter = PausedSwarmAdapter(pause_at=1)
    lifecycle.runtime.adapter = adapter
    profile = await single_participant_profile(lifecycle, tmp_path, mode=mode)
    started = await lifecycle.service.management.operation(
        "swarms.start", {"profile_id": profile["id"], "prompt": "goal", "request_id": "start"}
    )
    sid = started["swarm_id"]
    await asyncio.wait_for(adapter.started.wait(), timeout=SWARM_COORDINATION_TIMEOUT_SECONDS)
    before = (await lifecycle.groups.list(sid))[0]
    draining = asyncio.Event()
    release = asyncio.Event()
    close = lifecycle.groups.close_group

    async def delayed_close(*args, **kwargs):
        draining.set()
        await release.wait()
        return await close(*args, **kwargs)

    if during_stop:
        monkeypatch.setattr(lifecycle.groups, "close_group", delayed_close)
    stop = asyncio.create_task(
        lifecycle.service.management.operation(
            "swarms.stop", {"swarm_id": sid, "request_id": "stop"}
        )
    )
    if during_stop:
        await asyncio.wait_for(draining.wait(), timeout=SWARM_COORDINATION_TIMEOUT_SECONDS)
    else:
        await stop
    arguments = {"swarm_id": sid, "text": "continue-sentinel", "request_id": "post"}
    post = asyncio.create_task(lifecycle.service.management.operation("board.post", arguments))
    if during_stop:
        await asyncio.sleep(0)
        assert not post.done()
        release.set()
    await stop
    result = await post
    assert len(result["runs"]) == 1
    await lifecycle.runtime.chat_run_manager.get(result["runs"][0]["run_id"]).wait()
    after = (await lifecycle.groups.list(sid))[0]
    assert after.address == before.address and after.generation_id == before.generation_id
    assert "continue-sentinel" in str(adapter.requests[1]["messages"])
    history = lifecycle.runtime.chat_sessions.get(after.address).load()
    assert len([message for message in history if message.role == "user"]) == 1
    await lifecycle.service.management.operation(
        "swarms.stop", {"swarm_id": sid, "request_id": "stop-again"}
    )
    replay = await lifecycle.service.management.operation("board.post", arguments)
    assert replay["post_id"] == result["post_id"] and replay["replayed"]
    snapshot = await lifecycle.service.store.get_swarm(sid)
    assert snapshot["state"] == "cancelled"
    assert len(lifecycle.runtime.chat_sessions.owned_runs(owner_name="swarm", group_id=sid)) == 2


@pytest.mark.asyncio
async def test_post_after_partial_start_reaches_unstarted_peer_with_the_goal(
    lifecycle, tmp_path, monkeypatch
):
    service = lifecycle.service
    profile = await service.store.save_profile(
        {
            "schema_version": 1,
            "name": "Partial start",
            "participants": [{"model": "fixture/model", "count": 2}],
            "working_directory": {"kind": "directory", "path": str(tmp_path)},
            "tool_access": {"mode": "selected", "allowed": [], "denied": ["swarm_board"]},
        },
        expected_revision=None,
    )
    create = lifecycle.groups.create
    created = []

    async def fail_second(*args, **kwargs):
        if created:
            raise OSError("second Session unavailable")
        binding = await create(*args, **kwargs)
        created.append(binding)
        return binding

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle.groups, "create", fail_second)
        with pytest.raises(OSError):
            await service.management.operation(
                "swarms.start",
                {"profile_id": profile["id"], "prompt": "goal-sentinel", "request_id": "start"},
            )
    sid = created[0].group_id
    await service.management.operation(
        "board.post", {"swarm_id": sid, "text": "post-sentinel", "request_id": "post"}
    )
    await settled(lifecycle)
    # The wake scan must leave the partial group closed so Resume can complete it.
    await service.management.operation(
        "swarms.resume",
        {"swarm_id": sid, "participant_id": created[0].participant_id, "request_id": "resume"},
    )
    await settled(lifecycle)

    # The second peer starts by automatic wake after the first finishes.
    bindings = await lifecycle.groups.list(sid)
    assert len(bindings) == 2
    for binding in bindings:
        history = lifecycle.runtime.chat_sessions.get(binding.address).load()
        assert [message.role for message in history].count("user") == 1
        assert "goal-sentinel" in history[0].content
        assert any("post-sentinel" in (message.content or "") for message in history)


@pytest.mark.asyncio
@pytest.mark.parametrize("drain_failed", [False, True])
async def test_resume_records_a_participant_session_whose_binding_start_lost(
    lifecycle, tmp_path, monkeypatch, drain_failed
):
    """A participant Session a failed or interrupted Start created is bound again on Resume."""
    profile = await single_participant_profile(lifecycle, tmp_path)
    store = lifecycle.service.store
    arguments = {"profile_id": profile["id"], "prompt": "goal", "request_id": "start"}
    close_group = lifecycle.groups.close_group

    async def lost_binding(binding: Any) -> None:
        raise OSError("the binding was not recorded")

    async def failed_drain(group_id: str) -> None:
        await close_group(group_id)
        raise RuntimeError("test-owned cleanup failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "bind_participant_session", lost_binding)
        if drain_failed:
            patch.setattr(lifecycle.groups, "close_group", failed_drain)
        with pytest.raises(OSError):
            await lifecycle.service.management.operation("swarms.start", arguments)
    swarm_id = (await store.list_swarms()).entries[0]["id"]
    assert len(await lifecycle.groups.list(swarm_id)) == 1
    assert (await store.get_swarm(swarm_id))["state"] == "needs_attention"
    replay = await lifecycle.service.management.operation("swarms.start", arguments)
    assert replay["swarm_id"] == swarm_id
    assert replay["replayed"] and replay["state"] == "needs_attention" and replay["runs"] == []

    resumed = await lifecycle.service.management.operation(
        "swarms.resume", {"swarm_id": swarm_id, "request_id": "resume"}
    )
    await lifecycle.runtime.chat_run_manager.get(resumed["runs"][0]["run_id"]).wait()
    await lifecycle.service.management.operation(
        "swarms.stop", {"swarm_id": swarm_id, "request_id": "stop"}
    )
    posted = await lifecycle.service.management.operation(
        "board.post", {"swarm_id": swarm_id, "text": "continue-sentinel", "request_id": "post"}
    )
    await lifecycle.runtime.chat_run_manager.get(posted["runs"][0]["run_id"]).wait()
    assert "continue-sentinel" in str(lifecycle.runtime.adapter.requests[-1]["messages"])
    assert await lifecycle.service.management.operation("swarms.start", arguments) == replay
