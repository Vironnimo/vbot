"""Run cancellation, cleanup deadlines and cancellation callbacks."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

import pytest

import core.runs.run as runs_module
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    ChatRunManager,
    Run,
    RunAdmission,
    RunCancelledError,
    RunNotFoundError,
    RunStatus,
)
from core.sessions import SessionAddress
from tests.core.runs.runs_test_support import (
    SESSION,
    RunTimelines,
    assert_timing_payload,
    held,
)

pytestmark = pytest.mark.asyncio
SCENARIO_DEADLINE_SECONDS = 10


@pytest.mark.parametrize(
    ("cancelled", "stage"),
    [
        (False, "activity"),
        (False, "span"),
        (False, "usage"),
        (False, "finalizer"),
        (True, "finalizer"),
        (False, "observer"),
        (True, "observer"),
    ],
)
async def test_completion_observer_abort_cannot_strand_committed_run(cancelled, stage, caplog):
    class ObserverAbort(BaseException):
        pass

    failure = asyncio.CancelledError() if cancelled else ObserverAbort()
    address = SessionAddress(project_id=None, agent_id="coder", session_id="session")
    committed = []

    class Persistence:
        async def record_approval_wait(self, run, request_id, wait):
            return None

        async def record_refused_approval(self, run, refused):
            return None

        async def start_run(self, run):
            pass

        async def finish_run(self, run, status, payload, *, completion_reason):
            committed.append((run.id, status))
            return {}

    manager = ChatRunManager(persistence=Persistence())

    async def observer(status):
        if stage == "observer":
            assert committed[-1] == (run.id, status.value)
        else:
            assert committed == []
        raise failure

    def decide(_status, _result):
        if stage == "activity":
            raise failure
        return True

    if stage == "span":

        def failed_span(_address):
            manager.bind_work_span(None)
            raise failure

        manager.bind_work_span(failed_span)

    class Result:
        @property
        def usage(self):
            if stage == "usage":
                raise failure
            return None

    output = Result()

    async def execute(run):
        if stage == "observer":
            run.add_completion_observer(observer)
        elif stage == "finalizer":
            run.add_completion_finalizer(observer)
        return output

    async def successor(run):
        return "successor"

    run = await manager.start(address, execute, admission=RunAdmission(completion_activity=decide))
    queued = await manager.enqueue(address, successor)
    assert await asyncio.wait_for(run.wait(), 1) is output
    assert committed[0] == (run.id, "completed")
    assert run.status == RunStatus.COMPLETED
    assert run.events[-1].payload["completion_notification_errors"]
    next_run = await asyncio.wait_for(queued.future, 1)
    assert await next_run.wait() == "successor"
    assert any(record.exc_info and record.exc_info[1] is failure for record in caplog.records)
    await manager.aclose()


@pytest.mark.parametrize("grouped", [False, True])
async def test_executor_base_exception_settles_run_before_queue_advances(grouped: bool) -> None:
    class ExecutorAbort(BaseException):
        pass

    failure: BaseException = ExecutorAbort("test abort")
    if grouped:
        failure = BaseExceptionGroup("test group", [failure])
    manager = ChatRunManager()
    release = asyncio.Event()
    address = SessionAddress(project_id=None, agent_id="coder", session_id="session")

    async def execute(_run: Run) -> None:
        await release.wait()
        raise failure

    async def successor(_run: Run) -> str:
        assert run.status == RunStatus.CANCELLED
        assert run.events[-1].type == "run_cancelled"
        return "successor"

    run = await manager.start(address, execute)
    task = run._task
    assert task is not None
    task_done = asyncio.Event()
    task.add_done_callback(lambda _task: task_done.set())
    queued = await manager.enqueue(address, successor)
    release.set()
    with pytest.raises(RunCancelledError):
        await asyncio.wait_for(run.wait(), timeout=1)
    with pytest.raises(type(failure)) as caught:
        await task
    assert caught.value is failure
    await task_done.wait()
    assert run._task is None
    assert await asyncio.wait_for(manager.cancel(run.id), timeout=1) is run
    next_run = await asyncio.wait_for(queued.future, timeout=1)
    assert await next_run.wait() == "successor"
    await manager.aclose()


@pytest.mark.parametrize("resists_cancel", [False, True])
async def test_cleanup_deadline_releases_run_even_when_callback_never_settles(
    monkeypatch: pytest.MonkeyPatch, caplog, resists_cancel: bool
) -> None:
    monkeypatch.setattr(runs_module, "_CANCEL_CLEANUP_TIMEOUT_SECONDS", 0.02)
    manager = ChatRunManager()
    started = asyncio.Event()
    cleanup_cancelled = asyncio.Event()
    release = asyncio.Event()
    cleanup_tasks = []
    late_tasks = []
    address = SessionAddress(project_id=None, agent_id="coder", session_id="session")

    async def cleanup() -> None:
        task = asyncio.current_task()
        assert task is not None
        cleanup_tasks.append(task)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_cancelled.set()
            if resists_cancel:
                late = asyncio.create_task(release.wait())
                late_tasks.append(late)
                run.add_cancel_callback(lambda: late)
                await release.wait()
            raise

    async def execute(run: Run) -> None:
        run.add_cancel_callback(cleanup)
        started.set()
        await asyncio.Event().wait()

    async def successor(_run: Run) -> str:
        return "successor"

    run = await manager.start(address, execute)
    await started.wait()
    queued = await manager.enqueue(address, successor)
    try:
        await asyncio.wait_for(manager.cancel(run.id), timeout=1)
        with pytest.raises(RunCancelledError):
            await asyncio.wait_for(run.wait(), timeout=1)
        await asyncio.wait_for(cleanup_cancelled.wait(), timeout=1)
        next_run = await asyncio.wait_for(queued.future, timeout=1)
        assert await next_run.wait() == "successor"
        assert run.events[-1].type == "run_cancelled"
        assert any(record.levelno == logging.WARNING for record in caplog.records)
        await asyncio.wait_for(manager.aclose(), timeout=1)
    finally:
        release.set()
        await asyncio.gather(*cleanup_tasks, *late_tasks, return_exceptions=True)
    assert all(task.cancelled() for task in late_tasks)


async def test_nested_cleanup_shares_the_original_deadline(monkeypatch) -> None:
    monkeypatch.setattr(runs_module, "_CANCEL_CLEANUP_TIMEOUT_SECONDS", 0.05)
    manager = ChatRunManager()
    started = asyncio.Event()
    nested_completed = False

    async def nested() -> None:
        nonlocal nested_completed
        await asyncio.sleep(0.04)
        nested_completed = True

    async def cleanup() -> None:
        await asyncio.sleep(0.04)
        run.add_cancel_callback(nested)

    async def execute(run: Run) -> None:
        run.add_cancel_callback(cleanup)
        started.set()
        await asyncio.Event().wait()

    run = await manager.start(
        SessionAddress(project_id=None, agent_id="coder", session_id="session"), execute
    )
    await started.wait()
    await asyncio.wait_for(manager.cancel(run.id), timeout=1)
    assert not nested_completed
    assert run.status == RunStatus.CANCELLED
    await manager.aclose()


async def test_immediate_async_cleanup_settles_cancel_and_starts_queued_run() -> None:
    # A regression can starve an event loop itself, so the scenario runs on its own
    # loop in a daemon thread that a failing test abandons once the deadline passes.
    completed: list[str] = []

    async def scenario() -> None:
        manager = ChatRunManager()
        started = asyncio.Event()

        async def cleanup() -> None:
            completed.append("cleanup")

        async def first_executor(run: Run) -> None:
            run.add_cancel_callback(cleanup)
            started.set()
            await asyncio.Event().wait()

        async def second_executor(_run: Run) -> str:
            completed.append("second")
            return "second"

        first = await manager.start(SESSION, first_executor)
        await started.wait()
        queued = await manager.enqueue(SESSION, second_executor)

        await manager.cancel(first.id, reason="user")
        second = await queued.future
        assert await second.wait() == "second"
        assert first.status == RunStatus.CANCELLED
        await manager.aclose()

    failures: list[BaseException] = []

    def run_scenario() -> None:
        try:
            asyncio.run(scenario())
        except BaseException as error:
            failures.append(error)

    thread = threading.Thread(target=run_scenario, daemon=True)
    thread.start()
    await asyncio.to_thread(thread.join, SCENARIO_DEADLINE_SECONDS)

    assert not thread.is_alive(), "the cancelled Run never settled"
    if failures:
        raise failures[0]
    assert completed == ["cleanup", "second"]


async def test_immediate_cancel_reaches_terminal_and_releases_session() -> None:
    manager = ChatRunManager()
    executor_started = False

    async def execute(_run: Run) -> str:
        nonlocal executor_started
        executor_started = True
        return "must not run"

    run = await manager.start(
        SESSION,
        execute,
    )
    run.request_cancel()

    with pytest.raises(RunCancelledError):
        await asyncio.wait_for(run.wait(), timeout=1)
    await asyncio.sleep(0)

    assert executor_started is False
    assert run.status == RunStatus.CANCELLED
    assert run.events[-1].type == "run_cancelled"
    assert manager.active_run(agent_id="coder", session_id="session-one", project_id=None) is None

    replacement = await manager.start(
        SESSION,
        execute,
    )
    assert await replacement.wait() == "must not run"


async def test_repeated_cancel_during_admission_still_persists_the_cancelled_run() -> None:
    # The user can cancel before the Run's durable admission has committed. The
    # admission must not be abandoned half-way: the Run is recorded, then closed
    # as cancelled, and its executor never starts.
    admitting = asyncio.Event()
    release = asyncio.Event()
    finished: list[tuple[str, str]] = []

    class GatedAdmission:
        async def record_approval_wait(
            self, run: Run, request_id: str, wait: dict[str, Any] | None
        ) -> None:
            return None

        async def record_refused_approval(self, run: Run, refused: dict[str, Any]) -> None:
            return None

        async def start_run(self, run: Run) -> None:
            admitting.set()
            await release.wait()

        async def finish_run(
            self, run: Run, status: str, payload: dict, *, completion_reason: str | None
        ) -> dict:
            finished.append((run.id, status))
            return {}

    manager = ChatRunManager(persistence=GatedAdmission())
    entered: list[str] = []

    async def execute(run: Run) -> str:
        entered.append(run.id)
        return "done"

    run = await manager.start(SESSION, execute)
    await admitting.wait()
    run.request_cancel()
    await asyncio.sleep(0)
    assert run._task is not None
    run._task.cancel()
    await asyncio.sleep(0)
    assert run.status == RunStatus.RUNNING
    assert not finished
    release.set()

    with pytest.raises(RunCancelledError):
        await asyncio.wait_for(run.wait(), 1)
    await run.wait_admitted()
    assert finished == [(run.id, "cancelled")]
    assert entered == []


@pytest.mark.parametrize("cancelled", [False, True])
async def test_registrations_while_the_terminal_commit_is_pending(cancelled: bool) -> None:
    committing = asyncio.Event()
    release = asyncio.Event()
    observed = asyncio.Event()
    cleanup_release = asyncio.Event()
    callbacks: list[RunStatus] = []
    cleanup_calls: list[bool] = []

    class Persistence:
        async def record_approval_wait(self, run, request_id, wait):
            return None

        async def record_refused_approval(self, run, refused):
            return None

        async def start_run(self, run):
            pass

        async def finish_run(self, run, status, payload, *, completion_reason):
            committing.set()
            await release.wait()
            return {"history_persisted": True}

    manager = ChatRunManager(persistence=Persistence())

    async def execute(run: Run) -> str:
        if cancelled:
            # No yield before the executor returns. The cancellation must
            # not interrupt the next await in the terminal commit.
            run.request_cancel()
        return "done"

    async def observe(status: RunStatus) -> None:
        callbacks.append(status)
        observed.set()

    async def cleanup() -> None:
        await cleanup_release.wait()
        cleanup_calls.append(True)

    run = await manager.start(SESSION, execute)
    await committing.wait()
    assert run.add_completion_observer(observe)
    run.add_cancel_callback(cleanup)
    assert not callbacks
    release.set()

    expected = RunStatus.CANCELLED if cancelled else RunStatus.COMPLETED
    if cancelled:
        await asyncio.wait_for(observed.wait(), timeout=1)
        assert run.status == RunStatus.RUNNING
        # The notification pass ended before cancellation cleanup finished.
        assert not run.add_completion_observer(observe)
        cleanup_release.set()
        with pytest.raises(RunCancelledError):
            await run.wait()
    else:
        cleanup_release.set()
        assert await run.wait() == "done"
    assert run.events[-1].payload["history_persisted"] is True
    assert not run.add_completion_observer(observe)
    assert callbacks == [expected]
    assert cleanup_calls == ([True] if cancelled else [])
    await manager.aclose()


@pytest.mark.parametrize("mode", ["external", "self", "tool", "stop_during_tool_cleanup"])
async def test_cancel_keeps_session_owned_until_async_cleanup_finishes(mode: str) -> None:
    manager = ChatRunManager()
    first_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    second_started = asyncio.Event()

    async def cleanup() -> None:
        cleanup_started.set()
        await cleanup_release.wait()

    async def first_executor(run: Run) -> str:
        first_started.set()
        if mode in {"tool", "stop_during_tool_cleanup"}:
            run.register_tool_cancel("tool", cleanup)
            assert run.cancel_tool_call("tool")
            run.clear_tool_cancel("tool")
            return "done"
        run.add_cancel_callback(cleanup)
        if mode == "self":
            run.request_cancel()
            return "cancelled"
        await asyncio.Event().wait()
        return "unreachable"

    async def second_executor(_run: Run) -> str:
        second_started.set()
        return "second"

    first = await manager.start(
        SESSION,
        first_executor,
    )
    queued = await manager.enqueue(
        SESSION,
        second_executor,
        display_content="second",
    )

    await first_started.wait()
    if mode == "external":
        first.request_cancel(reason="user")
    await cleanup_started.wait()
    if mode == "stop_during_tool_cleanup":
        first.request_cancel(reason="user")
    await asyncio.sleep(0)

    assert not second_started.is_set()
    assert not queued.future.done()
    assert first.status == RunStatus.RUNNING

    cleanup_release.set()
    if mode == "tool":
        assert await first.wait() == "done"
    else:
        with pytest.raises(RunCancelledError):
            await first.wait()
    second = await queued.future
    assert await second.wait() == "second"
    assert second_started.is_set()


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_cancel_drains_cleanup_registered_by_another_callback(
    cleanup_fails: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = ChatRunManager()
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    nested_started = asyncio.Event()
    nested_release = asyncio.Event()
    completed: list[str] = []
    failure = RuntimeError("nested cleanup failure")
    caplog.set_level(logging.WARNING, logger="vbot.runs")

    async def nested_cleanup() -> None:
        nested_started.set()
        await nested_release.wait()
        completed.append("cleanup")
        if cleanup_fails:
            raise failure

    async def first_executor(run: Run) -> str:
        async def cleanup() -> None:
            cleanup_started.set()
            await cleanup_release.wait()
            run.add_cancel_callback(nested_cleanup)

        run.add_cancel_callback(cleanup)
        started.set()
        await asyncio.Event().wait()
        return "unreachable"

    async def second_executor(_run: Run) -> str:
        completed.append("second")
        return "second"

    address = SESSION
    first = await manager.start(address, first_executor)
    await started.wait()
    queued = await manager.enqueue(address, second_executor)

    cancelling = asyncio.create_task(manager.cancel(first.id, reason="user"))
    await cleanup_started.wait()
    cleanup_release.set()
    await nested_started.wait()

    assert not queued.future.done()
    assert first.status == RunStatus.RUNNING

    nested_release.set()
    assert await cancelling is first
    second = await queued.future
    assert await second.wait() == "second"
    assert first.status == RunStatus.CANCELLED
    assert completed == ["cleanup", "second"]
    logged_failure = any(
        record.exc_info and record.exc_info[1] is failure for record in caplog.records
    )
    assert logged_failure == cleanup_fails


@pytest.mark.parametrize("reason", ["user", None])
async def test_cancel_suppresses_late_output_and_reports_its_reason(reason: str | None) -> None:
    manager = ChatRunManager()
    timelines = RunTimelines(manager)
    output_started = asyncio.Event()
    release = asyncio.Event()

    async def execute(run: Run) -> str:
        run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "before"})
        output_started.set()
        await release.wait()
        run.emit("visible", {"step": "late"})
        return "ignored"

    run = await manager.start(SESSION, execute)
    await output_started.wait()
    run.request_cancel(reason=reason)
    # Output arriving between the cancel request and the terminal state is dropped.
    assert run.status == RunStatus.RUNNING
    assert run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "late"}) is None
    release.set()

    with pytest.raises(RunCancelledError):
        await run.wait()

    assert run.status == RunStatus.CANCELLED
    assert await timelines.types(run) == [
        "run_started",
        ASSISTANT_OUTPUT_DELTA_EVENT,
        "run_cancelled",
    ]
    assert run.cancel_reason == reason
    terminal = run.events[-1].payload
    assert terminal.get("reason") == reason
    assert_timing_payload(terminal)


async def test_cancel_by_session_finds_only_the_active_run_of_its_anchor() -> None:
    manager = ChatRunManager()
    execute, release = held()
    address = SessionAddress(project_id="acme", agent_id="coder", session_id="session-one")
    run = await manager.start(address, execute)
    await asyncio.sleep(0)

    # The identity scope with the same Agent and Session ids does not reach the project Run.
    with pytest.raises(RunNotFoundError):
        manager.cancel_by_session("coder", "session-one", project_id=None)
    cancelled = manager.cancel_by_session("coder", "session-one", project_id="acme", reason="user")

    assert cancelled is run
    assert run.cancel_requested is True
    assert run.cancel_reason == "user"
    release.set()
    with pytest.raises(RunCancelledError):
        await run.wait()
    with pytest.raises(RunNotFoundError):
        manager.cancel_by_session("coder", "session-one", project_id="acme")


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("tool_callback", [False, True])
async def test_cancel_callback_failures_are_logged_without_skipping_later_callbacks(
    caplog: pytest.LogCaptureFixture,
    cancelled: bool,
    tool_callback: bool,
) -> None:
    manager = ChatRunManager()
    entered = asyncio.Event()

    async def execute(_run: Run) -> None:
        entered.set()
        await asyncio.Event().wait()

    async def successor(_run: Run) -> str:
        return "successor"

    run = await manager.start(SESSION, execute)
    queued = await manager.enqueue(SESSION, successor)
    await entered.wait()
    callbacks: list[str] = []
    sync_failure = asyncio.CancelledError() if cancelled else RuntimeError("cancel callback boom")
    async_failure = RuntimeError("async cancel callback boom")

    def fail() -> None:
        callbacks.append("failed")
        raise sync_failure

    async def fail_async() -> None:
        callbacks.append("async-failed")
        raise async_failure

    if tool_callback:
        run.register_tool_cancel("call-one", fail)
    else:
        run.add_cancel_callback(fail)
    run.add_cancel_callback(fail_async)
    run.add_cancel_callback(lambda: callbacks.append("succeeded"))

    caplog.set_level(logging.WARNING, logger="vbot.runs")
    try:
        run.request_cancel()
        with pytest.raises(RunCancelledError):
            await asyncio.wait_for(run.wait(), 1)
        next_run = await asyncio.wait_for(queued.future, 1)
        assert await next_run.wait() == "successor"
    finally:
        # Also drain the pre-fix failure: its callback skipped task cancellation.
        if run._task is not None and not run._task.done():
            run._task.cancel()
        await manager.aclose()

    assert callbacks == ["failed", "succeeded", "async-failed"]
    assert run.cancel_requested is True
    logged = [record.exc_info[1] for record in caplog.records if record.exc_info]
    assert sync_failure in logged
    assert async_failure in logged
