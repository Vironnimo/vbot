"""Event Loop lag monitor, resource gauges, stall watchdog and clean shutdown."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import math
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import psutil  # type: ignore[import-untyped]
import pytest

from core.performance import PerformanceService, _gc, _monitor
from core.performance import _monitor as monitor_module
from core.performance._monitor import (
    LoopMonitor,
    StallRecord,
    StallThread,
    code_path,
    render_stack,
    thread_group,
)

WATCHDOG_THREAD = "vbot-performance-watchdog"
SPINNER_THREAD = "test-spinner"
# Windows and Linux report per-thread CPU time; elsewhere stalls carry none.
THREAD_CPU = sys.platform == "win32" or sys.platform.startswith("linux")


def _fast_service(tmp_path: Path, **kwargs) -> PerformanceService:
    return PerformanceService(
        tmp_path / "performance",
        monitor_interval_s=0.02,
        sample_interval_s=0.05,
        stall_threshold_s=0.1,
        watchdog_cadence_s=0.01,
        **kwargs,
    )


async def _wait_for(condition, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not await condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


async def block_in_task_for_test(block: Callable[[], None]) -> None:
    block()


async def await_blocking_task_for_test(block: Callable[[], None]) -> None:
    # As a Run awaits its parallel Tool Tasks: the blocking Task's own stack
    # does not show who started it.
    async with asyncio.TaskGroup() as group:
        group.create_task(block_in_task_for_test(block))


def collect_slowly_for_test() -> None:
    def slow_collection(phase: str, _info: dict) -> None:
        if phase == "start":
            time.sleep(0.3)

    gc.callbacks.append(slow_collection)
    try:
        gc.collect(0)
    finally:
        gc.callbacks.remove(slow_collection)


def _is_test_stall(stall: dict, marker: str) -> bool:
    return any(marker in frame for sample in stall["samples"] for frame in sample["stack"])


@pytest.mark.asyncio
async def test_blocked_loop_records_lag_and_a_stall_with_the_blocking_and_busy_stacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocking = threading.Event()
    sampled = threading.Event()
    worked = threading.Event()
    stop = threading.Event()
    sample = LoopMonitor._sample  # noqa: SLF001 - synchronization around a real sample.

    def observe_sample(
        monitor: LoopMonitor, capture: _monitor._StallCapture, loop: asyncio.AbstractEventLoop
    ) -> None:
        sampling_blocked_loop = blocking.is_set()
        sample(monitor, capture, loop)
        if sampling_blocked_loop:
            sampled.set()

    def spin_until_recorded() -> None:
        sampled.wait()
        # Spend CPU after the first sample, which only establishes a baseline.
        deadline = time.thread_time() + 0.075
        while time.thread_time() < deadline and not stop.is_set():
            pass
        worked.set()
        # The watchdog can still read this thread's CPU when the loop resumes.
        stop.wait()

    def block_until_spinner_runs() -> None:
        blocking.set()
        try:
            assert worked.wait(2), "the watchdog did not sample the blocked loop"
        finally:
            blocking.clear()

    def is_blocking_stall(stall: dict) -> bool:
        return _is_test_stall(stall, block_until_spinner_runs.__name__)

    monkeypatch.setattr(LoopMonitor, "_sample", observe_sample)
    busy_thread = threading.Thread(target=spin_until_recorded, name=SPINNER_THREAD)
    service = _fast_service(tmp_path)
    busy_thread.start()
    try:
        service.start_recording()
        service.start()
        await await_blocking_task_for_test(block_until_spinner_runs)

        async def stalled() -> bool:
            return any(map(is_blocking_stall, (await service.snapshot())["stalls"]))

        await _wait_for(stalled, timeout=1)
        snapshot = await service.snapshot()
        result = await service.stop_recording()
    finally:
        stop.set()
        sampled.set()
        busy_thread.join()
        await service.aclose()

    # A busy test host may add unrelated stalls; select the one this test caused.
    stall = next(filter(is_blocking_stall, snapshot["stalls"]))
    assert set(stall) == {
        "started_at",
        "duration_ms",
        "gc_ms",
        "cpu_window_ms",
        "loop_cpu_ms",
        "samples",
        "awaited_by",
        "threads",
    }
    assert stall["duration_ms"] >= 150
    datetime.fromisoformat(stall["started_at"])
    frames = [frame for sample in stall["samples"] for frame in sample["stack"]]
    blocking_frame = next(frame for frame in frames if block_until_spinner_runs.__name__ in frame)
    assert blocking_frame.startswith("tests/core/performance/test_monitor.py:")
    assert all("\\" not in frame for frame in frames)
    # The Task that awaits the blocking Task is named with its own frames.
    assert not any("await_blocking_task_for_test" in frame for frame in frames)
    awaiter = next(f for f in stall["awaited_by"] if "await_blocking_task_for_test" in f)
    assert awaiter.startswith("tests/core/performance/test_monitor.py:")
    assert sum(sample["count"] for sample in stall["samples"]) >= 1
    if THREAD_CPU:
        # The waiting loop used little CPU; the thread it waited for is named
        # with the stack it computed in.
        assert stall["loop_cpu_ms"] < stall["cpu_window_ms"] / 2
        spinner = next(thread for thread in stall["threads"] if thread["name"] == SPINNER_THREAD)
        assert spinner["cpu_ms"] >= stall["cpu_window_ms"] / 10
        assert any(
            spin_until_recorded.__name__ in frame
            for sample in spinner["samples"]
            for frame in sample["stack"]
        )
        assert WATCHDOG_THREAD not in {thread["name"] for thread in stall["threads"]}
    else:
        assert (stall["cpu_window_ms"], stall["loop_cpu_ms"], stall["threads"]) == (None, None, [])
    assert snapshot["metrics"]["event_loop.lag"]["max_ms"] >= 150
    assert stall in result["summary"]["stalls"]
    assert result["summary"]["metrics"]["event_loop.lag"]["max_ms"] >= 150


@pytest.mark.asyncio
async def test_collection_pauses_are_timed_and_attributed_to_the_stall(tmp_path: Path) -> None:
    service = _fast_service(tmp_path)
    service.start()
    try:
        service.start_recording()
        asyncio.get_running_loop().call_soon(collect_slowly_for_test)

        def is_collection_stall(stall: dict) -> bool:
            return _is_test_stall(stall, "collect_slowly_for_test")

        async def stalled() -> bool:
            snapshot = await service.snapshot()
            return "gc.gen0" in snapshot["metrics"] and any(
                map(is_collection_stall, snapshot["stalls"])
            )

        await _wait_for(stalled)
        snapshot = await service.snapshot()
        result = await service.stop_recording()
    finally:
        await service.aclose()

    stall = next(filter(is_collection_stall, snapshot["stalls"]))
    assert 150 <= stall["gc_ms"] <= stall["duration_ms"]
    # A plain callback runs in no Task, so nothing awaits it.
    assert stall["awaited_by"] == []
    assert snapshot["metrics"]["gc.gen0"]["max_ms"] >= 150
    trace = json.loads(Path(result["trace_path"]).read_text(encoding="utf-8"))
    assert any(
        event["ph"] == "X" and event["name"] == "gc gen0" and event["dur"] >= 150_000
        for event in trace["traceEvents"]
    )


def test_collection_spanning_monitor_ticks_is_counted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # A finalizer on a worker can release the GIL before collection ends.
    now = 10.0
    callbacks: list[Callable[[str, dict], None]] = []
    monkeypatch.setattr(_gc, "gc", SimpleNamespace(callbacks=callbacks))
    monkeypatch.setattr(_gc, "perf_counter", lambda: now)
    observer = _gc.GcObserver()
    observer.install()
    generation = {"generation": 2}
    callbacks[0]("start", generation)
    now = 12.0
    first = observer.total_s
    assert first == 2.0
    assert observer.drain() == []
    now = 13.5
    callbacks[0]("stop", generation)
    now = 14.0
    assert observer.total_s - first == 1.5
    assert observer.drain() == [(2, 10.0, 13.5)]

    # Restarting a monitor mid-collection must leave no running clock.
    callbacks[0]("start", generation)
    now = 14.5
    observer.uninstall()
    observer.install()
    now = 16.0
    callbacks[0]("stop", generation)
    assert observer.total_s == 4.0
    assert observer.drain() == []


@pytest.mark.asyncio
async def test_an_unreadable_call_graph_still_records_the_stall_without_awaiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sampled = threading.Event()

    def block_until_sampled() -> None:
        assert sampled.wait(2), "the watchdog did not read the blocked Task's graph"

    def changed_meanwhile(*_args: object, **_kwargs: object) -> None:
        sampled.set()
        raise RuntimeError("Set changed size during iteration")

    def is_blocking_stall(stall: dict) -> bool:
        return _is_test_stall(stall, block_until_sampled.__name__)

    # The watchdog reads the graph while the loop thread may change it.
    monkeypatch.setattr(asyncio, "capture_call_graph", changed_meanwhile)
    service = _fast_service(tmp_path)
    service.start()
    try:
        await await_blocking_task_for_test(block_until_sampled)

        async def stalled() -> bool:
            return any(map(is_blocking_stall, (await service.snapshot())["stalls"]))

        await _wait_for(stalled)
        snapshot = await service.snapshot()
    finally:
        await service.aclose()

    stall = next(filter(is_blocking_stall, snapshot["stalls"]))
    assert stall["awaited_by"] == []


@pytest.mark.asyncio
async def test_monitor_samples_loop_process_and_injected_gauges(tmp_path: Path) -> None:
    service = _fast_service(tmp_path, samplers={"runs.active": lambda: 2, "runs.queued": lambda: 0})
    service.start()
    try:

        async def sampled() -> bool:
            return "runs.queued" in (await service.snapshot())["gauges"]

        await _wait_for(sampled)
        gauges = (await service.snapshot())["gauges"]
    finally:
        await service.aclose()

    for name in (
        "event_loop.utilization",
        "process.cpu_percent",
        "process.rss_mb",
        "process.python_threads",
        "asyncio.tasks",
    ):
        assert isinstance(gauges[name], int | float), name
    assert gauges["process.rss_mb"] > 0
    # The Event Loop thread plus the stall watchdog.
    assert gauges["process.python_threads"] >= 2
    assert gauges["runs.active"] == 2


@pytest.mark.asyncio
async def test_failing_sampler_is_reported_once_and_others_continue(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    def process_denied(pid: int):
        nonlocal attempts
        attempts += 1
        raise PermissionError()

    monkeypatch.setattr(
        _monitor, "psutil", SimpleNamespace(Process=process_denied, Error=RuntimeError)
    )
    start_thread = threading.Thread.start

    def start_unless_watchdog(thread: threading.Thread) -> None:
        if thread.name == WATCHDOG_THREAD:
            raise RuntimeError("thread unavailable")
        start_thread(thread)

    monkeypatch.setattr(threading.Thread, "start", start_unless_watchdog)

    def broken() -> float:
        raise RuntimeError("sampler broke")

    latest = math.nan
    service = _fast_service(
        tmp_path,
        samplers={"broken": broken, "optional": lambda: latest, "runs.active": lambda: 1},
    )
    with caplog.at_level(logging.WARNING, logger="vbot.performance"):
        service.start()
        try:

            async def sampled_twice() -> bool:
                gauges: dict[str, float] = (await service.snapshot())["gauges"]
                return gauges.get("runs.active") == 1

            await _wait_for(sampled_twice)
            assert "optional" not in (await service.snapshot())["gauges"]
            latest = 7

            async def recovered() -> bool:
                gauges: dict[str, float] = (await service.snapshot())["gauges"]
                return gauges.get("optional") == 7

            await _wait_for(recovered)
        finally:
            await service.aclose()

    assert caplog.text.count("gauge=broken") == 1
    assert caplog.text.count("gauge=optional") == 1
    assert caplog.text.count("gauge=process") == 1
    assert attempts >= 2


def test_long_stall_warnings_are_rate_limited_and_count_suppressions(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = PerformanceService(tmp_path / "performance")
    library = code_path(asyncio.events.__file__)
    project = code_path(__file__)
    stack = (
        f"{code_path(threading.__file__)}:359 Condition.wait",
        f"{library}:88 Handle._run",
        f"{project}:12 blocking_helper",
        f"{library}:90 Handle._run",
        f"{project}:40 caller",
        f"{project}:41 outer_caller",
        f"{project}:42 outermost_caller",
    )
    stall = StallRecord(
        started_perf=time.perf_counter(),
        started_at=datetime.now(UTC),
        duration_ms=1500.0,
        samples=((3, stack),),
        gc_ms=1200.0,
        cpu_window_ms=1250.0,
        loop_cpu_ms=20.0,
        threads=(
            StallThread("performance_0", 1180.0, ((2, (f"{library}:5 dumps", *stack[2:])),)),
            StallThread("performance_1", 300.0, ()),
        ),
        awaited_by=(f"{project}:7 run_tools",),
    )
    short = StallRecord(stall.started_perf, stall.started_at, 400.0, ())
    # A Task running only library code, awaited by vBot code.
    library_task = StallRecord(
        stall.started_perf,
        stall.started_at,
        1100.0,
        ((4, (f"{library}:5 dumps", f"{library}:88 Handle._run")),),
        awaited_by=(
            f"{library}:121 TaskGroup._aexit",
            f"{project}:7 run_tools",
            f"{project}:8 run_step",
        ),
    )

    with caplog.at_level(logging.WARNING, logger="vbot.performance"):
        service._record_stall(stall)  # noqa: SLF001 - watchdog callback.
        service._record_stall(stall)  # noqa: SLF001
        service._record_stall(short)  # noqa: SLF001
        for later in (stall, library_task):
            last_warning = service._last_stall_warning  # noqa: SLF001
            assert last_warning is not None
            service._last_stall_warning = last_warning - 31  # noqa: SLF001 - advance the window.
            service._record_stall(later)  # noqa: SLF001

    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 3
    assert "stalled for 1500 ms (gc_ms=1200 loop_cpu_ms=20/1250 samples=3" in warnings[0]
    assert f"top frames: {' <- '.join(stack[:5])};" in warnings[0]
    # The innermost vBot frames skip library code, however deep it sits.
    assert (
        f"innermost vBot frames: {project}:12 blocking_helper <- {project}:40 caller"
        f" <- {project}:41 outer_caller;"
    ) in warnings[0]
    assert warnings[0].endswith(
        f"busiest other thread: performance_0 (cpu_ms=1180/1250) at {project}:12 blocking_helper"
        f" <- {project}:40 caller <- {project}:41 outer_caller"
    )
    assert "suppressed_warnings=0" in warnings[0]
    assert "suppressed_warnings=1" in warnings[1]
    # The awaiting Tasks name the owner only when the stack itself names none.
    assert "awaited by" not in warnings[0]
    assert (
        f"innermost vBot frames: - (awaited by: {project}:7 run_tools <- {project}:8 run_step);"
    ) in warnings[2]


def _monitor_resources(service: PerformanceService) -> tuple[asyncio.Task, threading.Thread]:
    monitor = service._monitor  # noqa: SLF001 - lifecycle resources under test.
    assert monitor._task is not None and monitor._thread is not None  # noqa: SLF001
    return monitor._task, monitor._thread  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("close", ["stop", "aclose", "cancel_aclose"])
async def test_stop_and_aclose_end_the_monitor_task_and_watchdog_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close: str
) -> None:
    collection_callbacks = len(gc.callbacks)
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    run = LoopMonitor._run  # noqa: SLF001 - controlled monitor cleanup boundary.

    async def monitor_run(monitor: LoopMonitor) -> None:
        started.set()
        try:
            await run(monitor)
        finally:
            cleaning.set()
            await release.wait()

    monkeypatch.setattr(LoopMonitor, "_run", monitor_run)
    if close != "cancel_aclose":
        release.set()
    service = _fast_service(tmp_path)
    service.start()
    await started.wait()
    task, thread = _monitor_resources(service)
    assert service.monitoring
    assert thread.name == WATCHDOG_THREAD and thread.is_alive()

    if close == "cancel_aclose":
        closing = asyncio.create_task(service.aclose())
        await cleaning.wait()
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
    elif close == "aclose":
        await service.aclose()
    else:
        service.stop()
        await asyncio.sleep(0)

    assert not service.monitoring
    assert task.done()
    assert not thread.is_alive()
    assert len(gc.callbacks) == collection_callbacks


def test_watchdog_exits_when_its_event_loop_closes_without_stop(tmp_path: Path) -> None:
    service = _fast_service(tmp_path)
    resources: list[tuple[asyncio.Task, threading.Thread]] = []

    async def run_and_leave() -> None:
        service.start()
        resources.append(_monitor_resources(service))
        await asyncio.sleep(0)

    loop_thread = threading.Thread(target=asyncio.run, args=(run_and_leave(),))
    loop_thread.start()
    loop_thread.join()
    _task, watchdog = resources[0]

    watchdog.join(timeout=5)
    assert not watchdog.is_alive()
    service.stop()


def test_stack_rendering_uses_project_relative_forward_slash_locations() -> None:
    frames = render_stack(__import__("sys")._getframe())  # noqa: SLF001 - current frame.

    assert frames[0].startswith("tests/core/performance/test_monitor.py:")
    assert frames[0].endswith(" test_stack_rendering_uses_project_relative_forward_slash_locations")
    assert code_path(asyncio.__file__) == "asyncio/__init__.py"
    assert code_path("<frozen runpy>") == "<frozen runpy>"


def test_library_roots_hold_without_configured_python_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The installed application's launcher sets the search path itself.
    monkeypatch.setattr(monitor_module.sysconfig, "get_paths", dict)
    roots = monitor_module._library_roots()  # noqa: SLF001 - resolved once at import.
    for module in (asyncio, psutil):
        assert module.__file__ is not None
        assert Path(module.__file__).resolve().parents[1] in roots


def test_threads_of_one_kind_share_a_name() -> None:
    names = ("vbot-db-sessions_3", "vbot-speech-1", "Thread-12 (run)", "MainThread")
    assert [thread_group(name) for name in names] == [
        "vbot-db-sessions",
        "vbot-speech",
        "Thread (run)",
        "MainThread",
    ]
