"""Run queue admission, waiting-work limits, mutation, draining order and steering delivery."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest

import core.runs.runs as runs_module
from core.runs import (
    RUN_STARTED_EVENT,
    ActiveRunError,
    ChatRunManager,
    QueuedRunItem,
    Run,
    RunAdmission,
    RunAdmissionBlockedError,
    RunExecutionOwner,
    RunExecutor,
    RunStatus,
    WaitingWorkLimitError,
)
from core.sessions import SessionAddress
from tests.core.runs.runs_test_support import SESSION, held

pytestmark = pytest.mark.asyncio


async def test_busy_session_rejects_start_and_an_idle_enqueue_starts_at_once() -> None:
    manager = ChatRunManager()
    active_execute, active_release = held("active")
    active_run = await manager.start(SESSION, active_execute)
    with pytest.raises(ActiveRunError):
        await manager.start(SESSION, active_execute)
    active_release.set()
    assert await active_run.wait() == "active"

    execute, release = held()
    item = await manager.enqueue(SESSION, execute, display_content="Queued hello")
    run = await item.future
    await asyncio.sleep(0)

    assert run.status == RunStatus.RUNNING
    assert manager.active_run(agent_id="coder", session_id="session-one", project_id=None) is run
    assert manager.list_queued("coder", "session-one", project_id=None) == []
    assert item.to_dict()["content"] == "Queued hello"
    [started] = [event for event in run.events if event.type == RUN_STARTED_EVENT]
    assert started.payload == {"status": RunStatus.RUNNING.value, "queue_item_id": item.item_id}
    release.set()
    assert await run.wait() == "done"


async def test_busy_session_queues_input_and_drains_it_with_its_admission() -> None:
    manager = ChatRunManager()
    active_execute, active_release = held("active")
    queued_execute, queued_release = held("queued")
    active_run = await manager.start(SESSION, active_execute)
    prepared: list[RunExecutor] = []

    def prepare(executor: RunExecutor) -> RunExecutor:
        assert active_release.is_set()
        prepared.append(executor)
        return executor

    admission = RunAdmission(
        work_id="sub-work-one",
        contributes_to_agent_activity=False,
        source_session_id="source",
        parent_source=active_run.capture_continuation_source(),
        expected_session_generation_id="generation-one",
        prepare_executor=prepare,
        history_edit=True,
    )
    item = await manager.enqueue(
        SESSION, queued_execute, display_content="Queued next", admission=admission
    )

    assert item.future.done() is False
    assert prepared == []
    assert item.admission is admission
    assert [
        queued.item_id for queued in manager.list_queued("coder", "session-one", project_id=None)
    ] == [item.item_id]

    active_release.set()
    assert await active_run.wait() == "active"
    queued_run = await asyncio.wait_for(item.future, timeout=1)
    assert prepared == [queued_execute]
    await asyncio.sleep(0)

    assert queued_run.status == RunStatus.RUNNING
    assert queued_run.work_id == "sub-work-one"
    assert queued_run.source_session_id == "source"
    assert queued_run.parent_source == admission.parent_source
    assert queued_run.expected_session_generation_id == "generation-one"
    assert queued_run.history_edit
    assert manager.list_queued("coder", "session-one", project_id=None) == []
    [started] = [event for event in queued_run.events if event.type == RUN_STARTED_EVENT]
    assert started.payload == {"status": RunStatus.RUNNING.value, "queue_item_id": item.item_id}
    queued_release.set()
    assert await queued_run.wait() == "queued"
    assert queued_run.contributes_to_agent_activity is False
    assert all(event.contributes_to_agent_activity is False for event in queued_run.events)


async def test_waiting_work_limit_rejects_the_next_queued_run(monkeypatch) -> None:
    manager = ChatRunManager(waiting_work_limit=2)
    release = asyncio.Event()
    created_items = []

    def record_item(**kwargs):
        item = QueuedRunItem(**kwargs)
        created_items.append(item)
        return item

    monkeypatch.setattr(runs_module, "QueuedRunItem", record_item)

    async def execute(_run: Run) -> str:
        await release.wait()
        return "done"

    active_run = await manager.start(
        SESSION,
        execute,
    )
    first = await manager.enqueue(
        SESSION,
        execute,
    )
    second = await manager.enqueue(
        SESSION,
        execute,
    )

    assert manager.waiting_work_count() == 2
    with pytest.raises(WaitingWorkLimitError):
        await manager.enqueue(
            SESSION,
            execute,
        )

    assert created_items[-1].future.cancelled()
    assert manager.waiting_work_count() == 2
    release.set()
    assert await active_run.wait() == "done"
    assert await (await first.future).wait() == "done"
    assert await (await second.future).wait() == "done"


@pytest.mark.parametrize("outcome", ["accepted", "failed", "cancelled"])
@pytest.mark.parametrize("reserved", [False, True], ids=["accessor", "channel"])
async def test_waiting_work_limit_covers_durable_acceptance(outcome: str, reserved: bool) -> None:
    manager = ChatRunManager(waiting_work_limit=2 if reserved else 1)
    active_execute, _ = held()
    await manager.start(SESSION, active_execute)
    entered = asyncio.Event()
    release = asyncio.Event()
    reservation = manager.reserve_waiting_work(scope="channel", scope_limit=1) if reserved else None

    async def persist() -> None:
        entered.set()
        await release.wait()
        if outcome == "failed":
            raise OSError("acceptance failed")

    task = asyncio.create_task(
        manager.enqueue(
            SESSION,
            active_execute,
            admission=RunAdmission(accessor_input_id="input"),
            waiting_work_admission=reservation,
            persist_input=persist,
        )
    )
    try:
        await entered.wait()
        assert manager.waiting_work_count() == 1
        with pytest.raises(WaitingWorkLimitError):
            manager.reserve_waiting_work(scope="channel" if reserved else "other", scope_limit=1)
        if reserved:
            other = manager.reserve_waiting_work(scope="other", scope_limit=1)
            assert manager.waiting_work_count() == 2
            assert manager.release_waiting_work(other)
        if outcome == "cancelled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            if outcome == "failed":
                with pytest.raises(OSError):
                    await task
            else:
                await task
        assert manager.waiting_work_count() == (1 if outcome == "accepted" else 0)
    finally:
        await manager.aclose()


@pytest.mark.parametrize("fault", ["preparer", "persistence", "cancellation"])
async def test_idle_enqueue_releases_its_reservation_on_failure(fault: str) -> None:
    manager = ChatRunManager(waiting_work_limit=1)
    reservation = manager.reserve_waiting_work(scope="channel", scope_limit=1)
    persisting = asyncio.Event()

    def prepare(executor: RunExecutor) -> RunExecutor:
        if fault == "preparer":
            raise ValueError("cannot prepare executor")
        return executor

    async def persist() -> None:
        persisting.set()
        if fault == "persistence":
            raise OSError("cannot persist input")
        await asyncio.Event().wait()

    execute, _ = held()
    pending = asyncio.create_task(
        manager.enqueue(
            SESSION,
            execute,
            waiting_work_admission=reservation,
            admission=RunAdmission(accessor_input_id="input", prepare_executor=prepare),
            persist_input=persist,
        )
    )
    try:
        if fault == "cancellation":
            await persisting.wait()
            other = SessionAddress(SESSION.project_id, SESSION.agent_id, "independent")
            # This Session can start before the first Session's receipt commits.
            await asyncio.wait_for(manager.start(other, execute), timeout=1)
            with pytest.raises(RunAdmissionBlockedError):
                async with manager.session_admission_guard(SESSION):
                    pytest.fail("Session transitioned during durable acceptance")
            pending.cancel()
        expected = {
            "preparer": ValueError,
            "persistence": OSError,
            "cancellation": asyncio.CancelledError,
        }
        with pytest.raises(expected[fault]):
            await pending
        assert persisting.is_set() == (fault != "preparer")
        assert manager.waiting_work_count() == 0
        assert (
            manager.active_run(
                agent_id=SESSION.agent_id, session_id=SESSION.session_id, project_id=None
            )
            is None
        )
    finally:
        await manager.aclose()


async def test_waiting_work_admission_transfers_to_a_queued_run() -> None:
    manager = ChatRunManager(waiting_work_limit=1)
    release = asyncio.Event()

    async def execute(_run: Run) -> str:
        await release.wait()
        return "done"

    active_run = await manager.start(
        SESSION,
        execute,
    )
    admission = manager.reserve_waiting_work(scope="channel:chat", scope_limit=8)

    queued = await manager.enqueue(
        SESSION,
        execute,
        waiting_work_admission=admission,
    )

    assert manager.waiting_work_count() == 1
    assert manager.release_waiting_work(admission) is False
    with pytest.raises(WaitingWorkLimitError):
        manager.reserve_waiting_work(scope="other:chat", scope_limit=8)

    release.set()
    assert await active_run.wait() == "done"
    started_queued_run = await queued.future
    assert manager.waiting_work_count() == 0
    assert await started_queued_run.wait() == "done"


async def test_waiting_work_admission_enforces_its_scope_limit() -> None:
    manager = ChatRunManager(waiting_work_limit=4)

    first = manager.reserve_waiting_work(scope="channel:chat", scope_limit=2)
    second = manager.reserve_waiting_work(scope="channel:chat", scope_limit=2)

    with pytest.raises(WaitingWorkLimitError):
        manager.reserve_waiting_work(scope="channel:chat", scope_limit=2)

    assert manager.release_waiting_work(first) is True
    assert manager.release_waiting_work(second) is True


async def test_all_queued_returns_fresh_cross_session_snapshot_in_fifo_order() -> None:
    manager = ChatRunManager()
    release = asyncio.Event()

    async def execute(_run: Run) -> str:
        await release.wait()
        return "done"

    identity_run = await manager.start(
        SESSION,
        execute,
    )
    project_run = await manager.start(
        SessionAddress(project_id="project-a", agent_id="writer", session_id="session-two"),
        execute,
    )
    identity_item = await manager.enqueue(
        SESSION,
        execute,
        display_content="identity",
    )
    project_item = await manager.enqueue(
        SessionAddress(project_id="project-a", agent_id="writer", session_id="session-two"),
        execute,
        display_content="internal",
        internal=True,
    )

    snapshot = manager.all_queued()
    assert snapshot == [
        (
            SESSION,
            identity_item,
        ),
        (
            SessionAddress(project_id="project-a", agent_id="writer", session_id="session-two"),
            project_item,
        ),
    ]
    snapshot.clear()
    assert manager.all_queued() == [
        (
            SESSION,
            identity_item,
        ),
        (
            SessionAddress(project_id="project-a", agent_id="writer", session_id="session-two"),
            project_item,
        ),
    ]

    release.set()
    assert await identity_run.wait() == "done"
    assert await project_run.wait() == "done"
    assert await (await identity_item.future).wait() == "done"
    assert await (await project_item.future).wait() == "done"


async def test_multiple_enqueued_items_drain_in_fifo_order() -> None:
    manager = ChatRunManager()
    active_release = asyncio.Event()
    started: list[str] = []
    started_events = {
        "first": asyncio.Event(),
        "second": asyncio.Event(),
        "third": asyncio.Event(),
    }
    queued_releases = {
        "first": asyncio.Event(),
        "second": asyncio.Event(),
        "third": asyncio.Event(),
    }

    async def active_execute(_run: Run) -> str:
        await active_release.wait()
        return "active"

    def make_executor(label: str) -> Any:
        async def execute(_run: Run) -> str:
            started.append(label)
            started_events[label].set()
            await queued_releases[label].wait()
            return label

        return execute

    active_run = await manager.start(
        SESSION,
        active_execute,
    )
    first_item = await manager.enqueue(
        SESSION,
        make_executor("first"),
        display_content="first",
    )
    second_item = await manager.enqueue(
        SESSION,
        make_executor("second"),
        display_content="second",
    )
    third_item = await manager.enqueue(
        SESSION,
        make_executor("third"),
        display_content="third",
    )

    assert [
        item.display_content
        for item in manager.list_queued("coder", "session-one", project_id=None)
    ] == [
        "first",
        "second",
        "third",
    ]

    active_release.set()
    assert await active_run.wait() == "active"

    first_run = await asyncio.wait_for(first_item.future, timeout=1)
    await started_events["first"].wait()
    assert started == ["first"]
    queued_releases["first"].set()
    assert await first_run.wait() == "first"

    second_run = await asyncio.wait_for(second_item.future, timeout=1)
    await started_events["second"].wait()
    assert started == ["first", "second"]
    queued_releases["second"].set()
    assert await second_run.wait() == "second"

    third_run = await asyncio.wait_for(third_item.future, timeout=1)
    await started_events["third"].wait()
    assert started == ["first", "second", "third"]
    queued_releases["third"].set()
    assert await third_run.wait() == "third"

    # A new admission already waiting for the manager lock cannot overtake an
    # older item when the active Run publishes its terminal event.
    active_release = asyncio.Event()
    active_run = await manager.start(SESSION, active_execute)
    old = await manager.enqueue(SESSION, make_executor("first"))
    async with manager.queued_input_mutation(SESSION):
        new_task = asyncio.create_task(manager.enqueue(SESSION, make_executor("second")))
        await asyncio.sleep(0)
        active_release.set()
        await active_run.wait()
    new = await new_task
    old_run = await asyncio.wait_for(old.future, timeout=1)
    assert await old_run.wait() == "first"
    new_run = await asyncio.wait_for(new.future, timeout=1)
    assert await new_run.wait() == "second"
    assert started[-2:] == ["first", "second"]


async def test_remove_queued_item_cancels_future_and_removes_from_queue() -> None:
    manager = ChatRunManager()
    active_release = asyncio.Event()

    async def active_execute(_run: Run) -> str:
        await active_release.wait()
        return "active"

    async def queued_execute(_run: Run) -> str:
        return "queued"

    active_run = await manager.start(
        SESSION,
        active_execute,
    )
    item = await manager.enqueue(
        SESSION,
        queued_execute,
        display_content="remove me",
    )

    assert manager.remove_queued("coder", "session-one", item.item_id, project_id=None) is True
    assert manager.list_queued("coder", "session-one", project_id=None) == []
    assert item.future.cancelled() is True
    assert manager.remove_queued("coder", "session-one", item.item_id, project_id=None) is False

    active_release.set()
    assert await active_run.wait() == "active"
    assert manager.active_run(agent_id="coder", session_id="session-one", project_id=None) is None


async def test_cancelling_queue_waiter_removes_item_and_prevents_execution() -> None:
    manager = ChatRunManager()
    active_release = asyncio.Event()
    queued_executed = asyncio.Event()

    async def active_execute(_run: Run) -> str:
        await active_release.wait()
        return "active"

    async def queued_execute(_run: Run) -> str:
        queued_executed.set()
        return "queued"

    active_run = await manager.start(
        SESSION,
        active_execute,
    )
    item = await manager.enqueue(
        SESSION,
        queued_execute,
        display_content="abandoned",
    )

    async def wait_for_start() -> Run:
        return await item.future

    waiter = asyncio.create_task(wait_for_start())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.sleep(0)

    assert item.future.cancelled() is True
    assert manager.list_queued("coder", "session-one", project_id=None) == []

    active_release.set()
    assert await active_run.wait() == "active"
    await asyncio.sleep(0)

    assert queued_executed.is_set() is False
    assert manager.active_run(agent_id="coder", session_id="session-one", project_id=None) is None


async def test_queue_drain_skips_future_cancelled_in_same_tick() -> None:
    manager = ChatRunManager()
    active_release = asyncio.Event()
    queued_executed = asyncio.Event()
    queued_item: QueuedRunItem | None = None

    async def active_execute(_run: Run) -> str:
        await active_release.wait()
        assert queued_item is not None
        queued_item.future.cancel()
        return "active"

    async def queued_execute(_run: Run) -> str:
        queued_executed.set()
        return "queued"

    active_run = await manager.start(
        SESSION,
        active_execute,
    )
    queued_item = await manager.enqueue(
        SESSION,
        queued_execute,
        display_content="cancel during drain",
    )

    active_release.set()
    assert await active_run.wait() == "active"
    await asyncio.sleep(0)

    assert queued_item.future.cancelled() is True
    assert queued_executed.is_set() is False
    assert manager.list_queued("coder", "session-one", project_id=None) == []


@pytest.mark.parametrize(
    "fault",
    [
        "validator",
        "preparer",
        "withdrawal",
        "preparer-cancelled",
        "withdrawal-cancelled",
        "withdrawal-shutdown",
        "release-cancelled",
        "release-failed",
    ],
)
async def test_drain_failure_resolves_item_and_keeps_draining_unless_closed(
    caplog: pytest.LogCaptureFixture,
    fault: str,
) -> None:
    broken_work_id = "broken"
    closing: asyncio.Task[None] | None = None
    owner = RunExecutionOwner("fixture", "group", "member", "gen", "epoch")
    release_fault = fault.startswith("release")
    withdrawn: list[str] = []

    def admission_validator(_address: SessionAddress, admission: RunAdmission) -> None:
        if admission.work_id == broken_work_id and active_release.is_set():
            if fault == "validator":
                raise RuntimeError("admission failed")
            if fault.startswith("withdrawal") or release_fault:
                raise RunAdmissionBlockedError("admission failed")

    async def reserve(
        _owner: RunExecutionOwner,
    ) -> Callable[[Run | None], Awaitable[None]]:
        async def release(run: Run | None) -> None:
            assert run is None
            if fault == "release-cancelled":
                raise asyncio.CancelledError
            raise RuntimeError("owner failed to release reservation")

        return release

    def prepare(_executor: RunExecutor) -> RunExecutor:
        if fault == "preparer-cancelled":
            raise asyncio.CancelledError("admission failed")
        raise RuntimeError("admission failed")

    async def withdraw(_address: SessionAddress, input_id: str) -> bool:
        nonlocal closing
        if release_fault:
            withdrawn.append(input_id)
            return True
        if fault == "withdrawal-shutdown":
            closing = asyncio.create_task(manager.aclose())
            while not manager._closed:
                await asyncio.sleep(0)
            return True
        if fault == "withdrawal-cancelled":
            raise asyncio.CancelledError("withdrawal failed")
        raise OSError("withdrawal failed")

    manager = ChatRunManager(admission_validator=admission_validator, input_withdrawer=withdraw)
    active_release = asyncio.Event()
    address = SESSION

    async def active_execute(_run: Run) -> str:
        await active_release.wait()
        return "active"

    async def queued_execute(_run: Run) -> str:
        return "queued"

    active_run = await manager.start(address, active_execute)
    broken_item = await manager.enqueue(
        address,
        queued_execute,
        admission=RunAdmission(
            work_id=broken_work_id,
            prepare_executor=prepare if fault.startswith("preparer") else None,
            accessor_input_id="input" if fault.startswith("withdrawal") or release_fault else None,
            owner=owner if release_fault else None,
            reserve_start=reserve if release_fault else None,
        ),
    )
    healthy_item = await manager.enqueue(
        address, queued_execute, admission=RunAdmission(accessor_input_id="next")
    )

    with caplog.at_level(logging.ERROR, logger="vbot.runs"):
        active_release.set()
        assert await active_run.wait() == "active"

    expected = {
        "withdrawal": RunAdmissionBlockedError,
        "withdrawal-cancelled": RunAdmissionBlockedError,
        "withdrawal-shutdown": RunAdmissionBlockedError,
        "preparer-cancelled": asyncio.CancelledError,
        "release-cancelled": RunAdmissionBlockedError,
        "release-failed": RunAdmissionBlockedError,
    }.get(fault, RuntimeError)
    with pytest.raises(expected, match="admission failed"):
        await asyncio.wait_for(broken_item.future, 1)
    if release_fault:
        assert withdrawn == ["input"]
    if fault == "withdrawal-shutdown":
        assert closing is not None
        await closing
        assert healthy_item.future.cancelled()
        return
    healthy_run = await asyncio.wait_for(healthy_item.future, 1)
    assert await healthy_run.wait() == "queued"
    assert manager.list_queued("coder", "session-one", project_id=None) == []
    assert any(
        record.levelno == logging.ERROR and record.exc_info is not None for record in caplog.records
    )


async def test_update_queued_item_replaces_executor_and_display_content() -> None:
    manager = ChatRunManager()
    active_release = asyncio.Event()
    updated_started = asyncio.Event()
    queued_release = asyncio.Event()
    executed: list[str] = []

    async def active_execute(_run: Run) -> str:
        await active_release.wait()
        return "active"

    async def original_execute(_run: Run) -> str:
        executed.append("original")
        return "original"

    async def updated_execute(_run: Run) -> str:
        executed.append("updated")
        updated_started.set()
        await queued_release.wait()
        return "updated"

    active_run = await manager.start(
        SESSION,
        active_execute,
    )
    item = await manager.enqueue(
        SESSION,
        original_execute,
        display_content="original",
        editable=True,
    )

    assert (
        manager.update_queued(
            "coder",
            "session-one",
            item.item_id,
            updated_execute,
            "updated",
            project_id=None,
            editable=False,
        )
        is True
    )
    assert (
        manager.list_queued("coder", "session-one", project_id=None)[0].display_content == "updated"
    )
    assert manager.list_queued("coder", "session-one", project_id=None)[0].editable is False
    assert not manager.update_queued(
        "coder",
        "session-one",
        item.item_id,
        original_execute,
        "stale edit",
        project_id=None,
        editable=True,
    )
    assert item.display_content == "updated"
    assert item.editable is False
    assert (
        manager.update_queued(
            "coder", "session-one", "missing", updated_execute, "updated", project_id=None
        )
        is False
    )

    active_release.set()
    assert await active_run.wait() == "active"

    queued_run = await asyncio.wait_for(item.future, timeout=1)
    await updated_started.wait()
    assert executed == ["updated"]
    queued_release.set()
    assert await queued_run.wait() == "updated"


@pytest.mark.parametrize("selection", ["at-admission", "after-admission", "while-paused"])
async def test_only_pending_steering_releases_existing_and_later_tool_waits(
    selection: str,
) -> None:
    manager = ChatRunManager()
    execute, _release = held()
    run = await manager.start(SESSION, execute)
    calls: list[str] = []

    def background(reason: str) -> bool:
        calls.append(reason)
        return True

    try:
        run.register_tool_background("first", background)
        item = await manager.enqueue(
            SESSION, execute, steerable=True, steering=selection == "at-admission"
        )
        if selection == "after-admission":
            assert calls == []
            manager.steer_queued("coder", "session-one", item.item_id, project_id=None)
        elif selection == "while-paused":
            async with manager.pause_queue(SESSION):
                manager.steer_queued("coder", "session-one", item.item_id, project_id=None)
                run.register_tool_background("second", background)
                assert calls == []
        assert calls == ["steering"] * (2 if selection == "while-paused" else 1)
        assert not item.future.done()
        assert not run.background_tool_call("first")
        calls.clear()
        run.register_tool_background("later", background)
        assert calls == ["steering"]
        assert run.controls()["background_tool_call_ids"] == []

        # A cancelled transient waiter is abandoned before the removal callback runs.
        item.future.cancel()
        run.register_tool_background("normal", background)
        assert run.background_tool_call("normal")
        assert calls == ["steering", "user"]
    finally:
        await manager.aclose()


async def test_a_failed_or_declined_handoff_keeps_manual_control_and_other_waits_release() -> None:
    manager = ChatRunManager()
    execute, _release = held()
    run = await manager.start(SESSION, execute)

    def failed(reason: str) -> bool:
        if reason == "steering":
            raise asyncio.CancelledError
        return True

    try:
        run.register_tool_background("failed", failed)
        run.register_tool_background("sibling", lambda reason: reason == "steering")
        item = await manager.enqueue(SESSION, execute, steerable=True, steering=True)
        run.register_tool_background("declined", lambda reason: reason == "user")
        assert run.controls()["background_tool_call_ids"] == ["failed", "declined"]
        assert run.background_tool_call("failed")
        assert run.background_tool_call("declined")
        assert manager.pending_steering(run) == [item]
    finally:
        await manager.aclose()


async def test_steering_append_failure_retains_input_and_blocks_mid_append_edits() -> None:
    manager = ChatRunManager()
    release = asyncio.Event()
    address = SessionAddress(project_id=None, agent_id="coder", session_id="one")

    async def execute(_run: Run) -> str:
        await release.wait()
        return "done"

    run = await manager.start(address, execute)
    previous_source = run.capture_continuation_source()
    run.parent_source = previous_source
    await asyncio.sleep(0)
    item = await manager.enqueue(address, execute, steerable=True, editable=True)
    manager.steer_queued("coder", "one", item.item_id, project_id=None)

    async def fail_append(_item: QueuedRunItem) -> None:
        assert not manager.remove_queued("coder", "one", item.item_id, project_id=None)
        assert not manager.update_queued(
            "coder", "one", item.item_id, execute, "Changed", project_id=None
        )
        raise OSError("append failed")

    try:
        with pytest.raises(OSError):
            await manager.deliver_steering(run, fail_append)
        assert manager.pending_steering(run) == [item]
        assert run.parent_source is previous_source
        assert not item.future.done()
        assert manager.remove_queued("coder", "one", item.item_id, project_id=None)
    finally:
        await manager.aclose()


@pytest.mark.parametrize("cleared", [True, False], ids=["queue-cleared", "queue-kept"])
async def test_cancel_during_a_steering_append_starts_a_successor_only_for_kept_input(
    cleared: bool,
) -> None:
    manager = ChatRunManager()
    address = SessionAddress(project_id=None, agent_id="coder", session_id="one")
    steered = asyncio.Event()
    appending = asyncio.Event()

    async def append(_item: QueuedRunItem) -> None:
        appending.set()
        await asyncio.Event().wait()

    async def execute(run: Run) -> str:
        await steered.wait()
        await manager.deliver_steering(run, append)
        return "done"

    successor_started = asyncio.Event()

    async def successor(_run: Run) -> str:
        successor_started.set()
        return "successor"

    run = await manager.start(address, execute)
    item = await manager.enqueue(address, successor, steerable=True)
    manager.steer_queued("coder", "one", item.item_id, project_id=None)
    steered.set()
    try:
        await asyncio.wait_for(appending.wait(), timeout=1)
        if cleared:
            assert await manager.clear_queued_async("coder", "one", project_id=None) == 1
        await manager.cancel(run.id)
        for _ in range(5):
            await asyncio.sleep(0)

        assert run.status == RunStatus.CANCELLED
        assert successor_started.is_set() is not cleared
        if cleared:
            assert manager.list_queued("coder", "one", project_id=None) == []
            assert item.future.cancelled()
    finally:
        await manager.aclose()


@pytest.mark.parametrize("accepted", [False, True], ids=["transient", "accepted"])
async def test_removing_second_steer_during_first_append_does_not_deliver_it(
    accepted: bool,
) -> None:
    manager = ChatRunManager()
    release = asyncio.Event()
    address = SessionAddress(project_id=None, agent_id="coder", session_id="one")

    async def execute(_run: Run) -> str:
        await release.wait()
        return "done"

    run = await manager.start(address, execute)
    await asyncio.sleep(0)
    first = await manager.enqueue(address, execute, steerable=True)
    second = await manager.enqueue(
        address,
        execute,
        steerable=True,
        admission=RunAdmission(accessor_input_id="second-input" if accepted else None),
    )
    for item in [first, second]:
        manager.steer_queued("coder", "one", item.item_id, project_id=None)
    delivered = []

    async def append(item: QueuedRunItem) -> None:
        delivered.append(item.item_id)
        assert manager.remove_queued("coder", "one", second.item_id, project_id=None)
        await asyncio.sleep(0)

    try:
        assert await manager.deliver_steering(run, append)
        assert delivered == [first.item_id]
        assert first.future.result() is run
        assert second.future.cancelled()
    finally:
        await manager.aclose()


async def test_steering_skips_parked_input_after_an_owner_change() -> None:
    manager = ChatRunManager()
    execute, _release = held()
    owner = RunExecutionOwner("swarm", "group", "member", "gen", "epoch")
    admission = RunAdmission(owner=owner, expected_session_generation_id="gen")
    run = await manager.start(SESSION, execute, admission=admission)

    async def defer(_owner: RunExecutionOwner) -> None:
        return None

    async def append(item: QueuedRunItem) -> bool:
        assert item is first
        await manager.bind_owned_inputs(SESSION, replace(owner, epoch=""))
        return False

    try:
        first, second = [
            await manager.enqueue(
                SESSION,
                execute,
                steerable=True,
                steering=True,
                admission=replace(admission, accessor_input_id=name, reserve_start=defer),
            )
            for name in ("first", "second")
        ]
        assert manager.pending_steering(run) == [first, second]
        assert not await manager.deliver_steering(run, append)
        assert manager.pending_steering(run) == []
        assert all(item.parked and not item.future.done() for item in (first, second))
    finally:
        await manager.aclose()


async def test_selected_input_no_run_took_starts_first_in_queue_order() -> None:
    manager = ChatRunManager()
    active_execute, active_release = held("active")
    active_run = await manager.start(SESSION, active_execute)
    ordinary, first, second = [
        await manager.enqueue(SESSION, held(label)[0], steerable=True, display_content=label)
        for label in ["ordinary", "first", "second"]
    ]
    for item in [second, first]:
        manager.steer_queued("coder", "session-one", item.item_id, project_id=None)

    try:
        active_release.set()
        assert await active_run.wait() == "active"
        successor = await asyncio.wait_for(first.future, timeout=1)
        queued = manager.list_queued("coder", "session-one", project_id=None)
        assert [item.display_content for item in queued] == ["second", "ordinary"]
        assert manager.pending_steering(active_run) == []
        assert manager.pending_steering(successor) == [second]
        assert not ordinary.steering
    finally:
        await manager.aclose()


@pytest.mark.parametrize(
    "admission, cancel",
    [
        (RunAdmission(owner=RunExecutionOwner("swarm", "group", "member", "gen", "epoch")), False),
        (RunAdmission(working_project_id="other"), False),
        (RunAdmission(), True),
    ],
    ids=["extension-owned-run", "other-working-project", "stopping-run"],
)
async def test_input_an_active_run_cannot_take_stays_selected(
    admission: RunAdmission, cancel: bool
) -> None:
    manager = ChatRunManager()
    execute, _release = held()
    run = await manager.start(SESSION, execute, admission=admission)
    item = await manager.enqueue(SESSION, execute, steerable=True)
    try:
        released = asyncio.Event()

        def background(_reason: str) -> bool:
            released.set()
            return True

        run.register_tool_background("existing", background)
        if cancel:
            run.request_cancel(reason="user")
        manager.steer_queued("coder", "session-one", item.item_id, project_id=None)
        run.register_tool_background("later", background)
        assert not released.is_set()
        assert manager.pending_steering(run) == []
        assert item.steering
    finally:
        await manager.aclose()
