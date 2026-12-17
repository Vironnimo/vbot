from __future__ import annotations

import asyncio
import gc
import json
import logging
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path

import pytest

from core.performance import PerformanceService
from core.performance.performance import reset_for_tests
from core.utils.errors import VBotError
from core.utils.workers import (
    BoundedWorkerPool,
    CancellationGraceExpiredError,
    OrderedWorker,
    OwnerWorkerPools,
    SharedRefresh,
    cancel_and_wait,
    finish_despite_cancel,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("finish", [True, False])
async def test_finish_despite_cancel_obeys_the_owners_policy(allowed: bool, finish: bool) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    stopped = asyncio.Event()

    async def work() -> int:
        started.set()
        try:
            await release.wait()
            return 42
        finally:
            stopped.set()

    owned = asyncio.create_task(work())
    caller = asyncio.create_task(
        finish_despite_cancel(
            owned,
            cancellation_allowed=lambda: allowed,
            grace_seconds=0,
        )
    )
    await started.wait()
    if finish:
        release.set()
        await owned
    caller.cancel()
    if not allowed:
        with pytest.raises(asyncio.CancelledError):
            await caller
    elif finish:
        assert await caller == 42
    else:
        with pytest.raises(CancellationGraceExpiredError):
            await caller
    assert stopped.is_set()
    assert owned.done()


@pytest.mark.asyncio
async def test_finish_despite_cancel_keeps_the_work_timeout_distinct() -> None:
    error = TimeoutError("transport timeout")

    async def work() -> None:
        raise error

    with pytest.raises(TimeoutError) as caught:
        await finish_despite_cancel(work(), grace_seconds=0)
    assert caught.value is error


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_caller", [False, True])
@pytest.mark.parametrize("child_fails", [False, True])
async def test_cancel_and_wait_drains_children_and_preserves_caller_cancellation(
    cancel_caller: bool, child_fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def child() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            if child_fails:
                raise ValueError("child cleanup failed")

    owned = asyncio.create_task(child())
    await started.wait()
    closing = asyncio.create_task(cancel_and_wait(owned))
    await cleaning.wait()
    if cancel_caller:
        for _ in range(2):
            closing.cancel()
            await asyncio.sleep(0)
            assert not closing.done()
            assert not owned.done()
    release.set()
    if cancel_caller:
        with pytest.raises(asyncio.CancelledError):
            await closing
    elif child_fails:
        with pytest.raises(ValueError):
            await closing
    else:
        await closing
    assert owned.done()
    assert owned.cancelled() is not child_fails
    if cancel_caller and child_fails:
        assert any(
            isinstance(record.exc_info[1], ValueError)
            for record in caplog.records
            if record.exc_info
        )


@pytest.fixture
def performance(tmp_path: Path) -> Iterator[PerformanceService]:
    reset_for_tests()
    yield PerformanceService(tmp_path / "performance")
    reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("ordered", [False, True], ids=["bounded", "ordered"])
async def test_rejected_worker_submission_has_no_effect_after_retry(
    monkeypatch: pytest.MonkeyPatch, ordered: bool
) -> None:
    bounded = BoundedWorkerPool(name="submission", max_workers=1)
    submit = OrderedWorker(name="submission").call_async if ordered else bounded.run
    applied: list[str] = []

    def unavailable(_thread: threading.Thread) -> None:
        raise RuntimeError("no thread available")

    try:
        with monkeypatch.context() as transient:
            transient.setattr(threading.Thread, "start", unavailable)
            with pytest.raises(RuntimeError, match="no thread available"):
                await submit(lambda: applied.append("rejected"))
        await submit(lambda: applied.append("accepted"))
        assert applied == ["accepted"]
    finally:
        bounded.shutdown()


@pytest.mark.asyncio
async def test_owned_worker_pool_shutdown_rejects_new_work() -> None:
    pool = BoundedWorkerPool(name="test-shutdown", max_workers=1)
    assert await pool.run(lambda: 7) == 7
    pool.shutdown()
    pool.shutdown()
    with pytest.raises(RuntimeError, match="shutdown"):
        await pool.run(lambda: 8)


@pytest.mark.asyncio
async def test_bounded_workers_keep_the_delegated_ssh_directory() -> None:
    from core.computers.ssh import SshDirectory
    from core.utils.ssh_authority import admitted_ssh_scope, require_ssh_work, ssh_work_scope

    target = SshDirectory("devbox", "/app")
    other = SshDirectory(target.host, "/different")
    pool = BoundedWorkerPool(name="test-ssh-scope", max_workers=1)
    try:
        with ssh_work_scope(False), admitted_ssh_scope(target), ssh_work_scope(True):
            await pool.run(require_ssh_work, target)
            with pytest.raises(PermissionError):
                await pool.run(require_ssh_work, other)
            with ssh_work_scope(False), pytest.raises(PermissionError):
                await pool.run(require_ssh_work, target)
        await pool.run(require_ssh_work, other)
    finally:
        pool.shutdown()


@pytest.mark.asyncio
async def test_worker_pool_applies_backpressure_before_submission() -> None:
    pool = BoundedWorkerPool(name="test-backpressure", max_workers=1)
    release_first = threading.Event()
    first_started: Future[None] = Future()
    second_started = threading.Event()

    def first() -> str:
        first_started.set_result(None)
        release_first.wait(timeout=5)
        return "first"

    def second() -> str:
        second_started.set()
        return "second"

    first_task = asyncio.create_task(pool.run(first))
    await asyncio.wrap_future(first_started)
    second_task = asyncio.create_task(pool.run(second))
    await asyncio.sleep(0)

    assert second_started.is_set() is False

    release_first.set()
    assert await first_task == "first"
    assert await second_task == "second"


def test_worker_pool_releases_a_closed_loop_after_contention() -> None:
    pool = BoundedWorkerPool(name="test-loop-lifetime", max_workers=1)

    async def contend() -> weakref.ReferenceType[asyncio.AbstractEventLoop]:
        # Both callers enter before the loop can process the first release.
        assert await asyncio.gather(pool.run(int, 1), pool.run(int, 2)) == [1, 2]
        return weakref.ref(asyncio.get_running_loop())

    try:
        closed = asyncio.run(contend())
        gc.collect()
        assert closed() is None
    finally:
        pool.shutdown()


@pytest.mark.asyncio
async def test_owner_workers_release_idle_threads_and_isolate_a_stalled_owner() -> None:
    pools = OwnerWorkerPools[str](name="test-owner", max_workers=1)
    entered = Future[threading.Thread]()
    release = threading.Event()

    def hold() -> None:
        entered.set_result(threading.current_thread())
        release.wait(5)

    blocked = asyncio.create_task(pools.for_owner("busy").run(hold))
    worker = await asyncio.wrap_future(entered)
    later = asyncio.create_task(pools.for_owner("busy").run(lambda: 1))
    try:
        async with asyncio.timeout(3):
            assert await pools.for_owner("independent").run(lambda: 2) == 2
        assert not later.done()
    finally:
        release.set()
        await asyncio.gather(blocked, later)
    await asyncio.to_thread(worker.join, 3)
    assert not worker.is_alive()


@pytest.mark.asyncio
async def test_guarded_worker_cancelled_during_guard_releases_admission() -> None:
    pool = BoundedWorkerPool(name="test-guard-cancel", max_workers=1)
    entered = asyncio.Event()
    worker_started = False

    async def guard() -> None:
        entered.set()
        await asyncio.Event().wait()

    def worker() -> None:
        nonlocal worker_started
        worker_started = True

    try:
        task = asyncio.create_task(pool.run_guarded(guard, worker))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert worker_started is False
        assert await pool.run(lambda: 7) == 7
    finally:
        pool.shutdown()


@pytest.mark.asyncio
async def test_worker_pool_waits_for_started_mutation_before_cancellation() -> None:
    pool = BoundedWorkerPool(name="test-cancellation", max_workers=1)
    started = threading.Event()
    release = threading.Event()
    mutation_finished = threading.Event()

    def mutate() -> None:
        started.set()
        release.wait(timeout=5)
        mutation_finished.set()

    task = asyncio.create_task(pool.run(mutate))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0)

    assert task.done() is False
    assert mutation_finished.is_set() is False

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mutation_finished.is_set() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", [False, True])
async def test_worker_pool_keeps_cancellation_authoritative_after_worker_failure(
    caplog: pytest.LogCaptureFixture, expected: bool
) -> None:
    pool = BoundedWorkerPool(name="test-cancelled-failure", max_workers=1)
    started = threading.Event()
    release = threading.Event()
    failure = VBotError("late worker failure") if expected else RuntimeError("late worker failure")

    def fail_after_release() -> None:
        started.set()
        release.wait(timeout=5)
        raise failure

    task = asyncio.create_task(pool.run(fail_after_release))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    task.cancel()
    await asyncio.sleep(0)

    assert task.done() is False

    release.set()
    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        await task

    # Nobody receives the late failure, so it is reported once, never swallowed.
    [record] = [entry for entry in caplog.records if entry.name == "vbot.utils.workers"]
    assert record.levelno == (logging.WARNING if expected else logging.ERROR)
    assert "fail_after_release" in record.getMessage()
    assert (record.exc_info is not None) is not expected
    assert not [entry for entry in caplog.records if entry.name == "asyncio"]


@pytest.mark.asyncio
async def test_worker_pool_records_admission_wait_run_time_and_occupancy(
    performance: PerformanceService,
) -> None:
    pool = BoundedWorkerPool(name="test-metrics", max_workers=1)
    release_first = threading.Event()
    first_started: Future[None] = Future()

    def hold_first_slot() -> str:
        first_started.set_result(None)
        release_first.wait(timeout=5)
        return "first"

    performance.start_recording()
    first_task = asyncio.create_task(pool.run(hold_first_slot))
    await asyncio.wrap_future(first_started)
    second_task = asyncio.create_task(pool.run(lambda: "second"))
    await asyncio.sleep(0.05)
    # An independent owner publishes under the same metric label.
    sibling = BoundedWorkerPool(name="test-metrics", max_workers=1)
    assert await sibling.run(lambda: "independent") == "independent"
    sibling.shutdown()
    occupied = (await performance.snapshot())["gauges"]

    release_first.set()
    assert await first_task == "first"
    assert await second_task == "second"
    result = await performance.stop_recording()
    snapshot = await performance.snapshot()

    assert occupied["worker_pool.test-metrics.active"] == 1
    assert occupied["worker_pool.test-metrics.waiting"] == 1
    assert snapshot["gauges"]["worker_pool.test-metrics.active"] == 0
    assert snapshot["gauges"]["worker_pool.test-metrics.waiting"] == 0
    assert snapshot["metrics"]["worker_pool.test-metrics.wait"]["count"] == 3
    assert snapshot["metrics"]["worker_pool.test-metrics.run"]["count"] == 3
    assert snapshot["metrics"]["worker_pool.test-metrics.wait"]["max_ms"] >= 25
    events = json.loads(Path(result["trace_path"]).read_text(encoding="utf-8"))["traceEvents"]
    track_pid = next(
        event["pid"]
        for event in events
        if event["name"] == "process_name" and event["args"]["name"] == "worker pool test-metrics"
    )
    spans = [event for event in events if event["ph"] == "X" and event["pid"] == track_pid]
    names = sorted(span["name"] for span in spans)
    # Only the second call waited long enough for a wait span.
    assert names == [
        "test_worker_pool_records_admission_wait_run_time_and_occupancy.<locals>.<lambda>",
        "test_worker_pool_records_admission_wait_run_time_and_occupancy.<locals>.<lambda>",
        "test_worker_pool_records_admission_wait_run_time_and_occupancy.<locals>.hold_first_slot",
        "wait",
    ]
    assert {span["cat"] for span in spans} == {"worker_pool"}

    # The run time is the callable's own, not the Event Loop's delay in taking
    # its result back.
    quick = BoundedWorkerPool(name="test-run-time", max_workers=1)
    finished = threading.Event()
    quick_task = asyncio.create_task(quick.run(finished.set))
    await asyncio.sleep(0)
    assert finished.wait(timeout=5)
    time.sleep(0.1)  # The loop is busy while the result waits for it.
    await quick_task
    run = (await performance.snapshot())["metrics"]["worker_pool.test-run-time.run"]
    assert run["count"] == 1
    assert run["max_ms"] < 50


@pytest.mark.asyncio
async def test_ordered_worker_runs_operations_in_submission_order() -> None:
    worker = OrderedWorker(name="test-ordered")
    first_started = threading.Event()
    release_first = threading.Event()
    ran: list[str] = []

    def first() -> str:
        first_started.set()
        release_first.wait(timeout=5)
        ran.append("first")
        return "first"

    try:
        first_task = asyncio.create_task(worker.call_async(first))
        assert await asyncio.to_thread(first_started.wait, 5)
        assert worker.hand_off(lambda: ran.append("handed off"), limit=1) is True
        assert worker.hand_off(lambda: ran.append("over the limit"), limit=1) is False
        third_task = asyncio.create_task(worker.call_async(lambda: ran.append("third")))
        await asyncio.sleep(0.01)
        assert ran == []
    finally:
        release_first.set()

    assert await first_task == "first"
    await third_task
    await worker.drain()
    assert ran == ["first", "handed off", "third"]


@pytest.mark.asyncio
async def test_ordered_worker_runs_a_cancelled_callers_operation_before_cancelling() -> None:
    worker = OrderedWorker(name="test-ordered-cancel")
    first_started = threading.Event()
    release_first = threading.Event()
    written: list[str] = []

    def first() -> None:
        first_started.set()
        release_first.wait(timeout=5)

    try:
        first_task = asyncio.create_task(worker.call_async(first))
        assert await asyncio.to_thread(first_started.wait, 5)
        queued = asyncio.create_task(worker.call_async(lambda: written.append("snapshot")))
        await asyncio.sleep(0)
        queued.cancel()
        queued.cancel()
        await asyncio.sleep(0.01)
        assert queued.done() is False
    finally:
        release_first.set()

    await first_task
    with pytest.raises(asyncio.CancelledError):
        await queued
    assert written == ["snapshot"]


@pytest.mark.asyncio
async def test_ordered_worker_call_runs_inline_on_its_own_thread() -> None:
    worker = OrderedWorker(name="test-ordered-nested")

    def outer() -> tuple[str, str]:
        inner_thread = worker.call(lambda: threading.current_thread().name)
        return threading.current_thread().name, inner_thread

    outer_thread, inner_thread = await worker.call_async(outer)

    assert outer_thread == inner_thread
    assert outer_thread.startswith("vbot-test-ordered-nested")


class _HeldRefreshes:
    """A refresh whose runs each wait for their own release and return their number."""

    def __init__(self) -> None:
        self.releases: list[asyncio.Event] = []

    async def __call__(self) -> int:
        release = asyncio.Event()
        self.releases.append(release)
        await release.wait()
        return len(self.releases)

    async def started(self, count: int) -> None:
        await _until(lambda: len(self.releases) == count)


async def _until(condition: Callable[[], bool]) -> None:
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


@pytest.mark.asyncio
async def test_shared_refresh_gives_each_caller_a_run_that_started_after_it() -> None:
    refresh = _HeldRefreshes()
    shared = SharedRefresh(refresh, name="test-refresh")

    # Callers arriving before a run starts share it.
    first = [asyncio.create_task(shared.run()) for _ in range(2)]
    await refresh.started(1)
    # Callers arriving during it share one follow-up, however many come.
    later = [asyncio.create_task(shared.run()) for _ in range(3)]
    await asyncio.sleep(0)
    # A cancelled caller waits for its run but never cancels it for the others.
    later[0].cancel()
    refresh.releases[0].set()

    assert await asyncio.gather(*first) == [1, 1]
    await refresh.started(2)
    assert not later[0].done()
    refresh.releases[1].set()
    assert await asyncio.gather(*later[1:]) == [2, 2]
    with pytest.raises(asyncio.CancelledError):
        await later[0]
    assert len(refresh.releases) == 2


def test_shared_refresh_keeps_a_running_refresh_per_event_loop() -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def refresh() -> int:
        nonlocal calls
        calls += 1
        number = calls
        if number == 1:
            started.set()
            await release.wait()
        return number

    shared = SharedRefresh(refresh, name="test-loop-refresh", start_mark=lambda: 1)
    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        first = loop.create_task(shared.run(current_mark=1))
        runner.run(started.wait())
        # Another loop must neither join nor displace the first loop's run.
        assert asyncio.run(shared.run(current_mark=1)) == 2
        joined = loop.create_task(shared.run(current_mark=1))
        loop.call_soon(release.set)
        assert runner.run(first) == runner.run(joined) == 1
        assert calls == 2


@pytest.mark.asyncio
async def test_shared_refresh_joins_the_running_run_while_its_mark_is_current() -> None:
    refresh = _HeldRefreshes()
    mark = 0
    shared = SharedRefresh(refresh, name="test-marked-refresh", start_mark=lambda: mark)

    first = asyncio.create_task(shared.run(current_mark=0))
    await refresh.started(1)
    joined = asyncio.create_task(shared.run(current_mark=0))
    mark = 1
    fresh = asyncio.create_task(shared.run(current_mark=mark))
    refresh.releases[0].set()

    assert (await first, await joined) == (1, 1)
    await refresh.started(2)
    refresh.releases[1].set()
    assert await fresh == 2
