"""Process-wide recording API and the PerformanceService recording lifecycle."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, override

import pytest

from core.performance import (
    PerformanceError,
    PerformanceService,
    RecordingActiveError,
    RecordingInactiveError,
    count,
    measure,
    record_duration,
    record_span,
    session_track,
    set_gauge,
)
from core.performance import performance as performance_module
from core.performance.performance import (
    DROPPED_METRICS_GAUGE,
    MAX_METRIC_NAMES,
)

SNAPSHOT_KEYS = {
    "started_at",
    "uptime_seconds",
    "metrics",
    "gauges",
    "counters",
    "stalls",
    "recording",
}
STATUS_KEYS = {
    "recording_id",
    "label",
    "started_at",
    "elapsed_seconds",
    "max_seconds",
    "event_count",
    "truncated",
}
STOP_KEYS = {
    "recording_id",
    "label",
    "started_at",
    "duration_seconds",
    "event_count",
    "truncated",
    "stopped_reason",
    "trace_path",
    "summary",
}
METRIC_KEYS = {"count", "sum_ms", "min_ms", "max_ms", "p50_ms", "p90_ms", "p99_ms"}


def _service(tmp_path: Path, **kwargs) -> PerformanceService:
    return PerformanceService(tmp_path / "performance", **kwargs)


async def _metrics(service: PerformanceService) -> dict[str, Any]:
    metrics: dict[str, Any] = (await service.snapshot())["metrics"]
    return metrics


def _trace_events(result: dict[str, Any]) -> list[dict[str, Any]]:
    trace = json.loads(Path(result["trace_path"]).read_text(encoding="utf-8"))
    events: list[dict[str, Any]] = trace["traceEvents"]
    return events


def _complete_spans(result: dict) -> list[dict]:
    return [event for event in _trace_events(result) if event["ph"] == "X"]


@pytest.mark.asyncio
async def test_measure_records_sync_and_async_blocks_including_failures(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with measure("test.sync"):
        pass
    with pytest.raises(ValueError), measure("test.sync"):
        raise ValueError("still measured")
    with measure("test.async"):
        await asyncio.sleep(0.05)
    with measure("test.discarded") as timer:
        timer.discard()

    metrics = await _metrics(service)

    assert metrics["test.sync"]["count"] == 2
    assert set(metrics["test.sync"]) == METRIC_KEYS
    # Wall-clock across the await; the lower bound tolerates coarse timers.
    assert metrics["test.async"]["sum_ms"] >= 25
    assert "test.discarded" not in metrics


@pytest.mark.asyncio
async def test_record_duration_span_and_gauges_feed_the_snapshot(tmp_path: Path) -> None:
    service = _service(tmp_path)
    record_duration("test.duration", 4.0)
    record_span("test.span", time.perf_counter() - 0.002)
    set_gauge("test.gauge", 3)
    set_gauge("test.gauge", 5)
    count("test.count")
    count("test.count", 2)

    snapshot = await service.snapshot()

    assert set(snapshot) == SNAPSHOT_KEYS
    assert snapshot["metrics"]["test.duration"]["max_ms"] == 4.0
    assert snapshot["metrics"]["test.span"]["count"] == 1
    assert snapshot["gauges"]["test.gauge"] == 5
    assert snapshot["counters"] == {"test.count": 3}
    assert snapshot["recording"] is None
    assert snapshot["stalls"] == []
    assert snapshot["uptime_seconds"] >= 0
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_drop", [False, True])
async def test_new_metric_names_beyond_the_cap_are_dropped_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, prior_drop: bool
) -> None:
    service = _service(tmp_path)
    with caplog.at_level(logging.WARNING, logger="vbot.performance"):
        for index in range(MAX_METRIC_NAMES):
            record_duration(f"test.name{index}", 1.0)
            count(f"test.count{index}")
            set_gauge(f"test.gauge{index}", 0)
        if prior_drop:
            set_gauge("test.rejected_gauge", 1)
        service.start_recording()
        count("test.rejected_count", track="t")
        record_span("test.rejected_span", time.perf_counter(), track="t")
        with measure("test.rejected_block", track="t"):
            pass
        count("test.count0", track="t")
        with measure("test.name0", track="t"):
            pass
        result = await service.stop_recording()

    snapshot = await service.snapshot()

    assert len(snapshot["metrics"]) == MAX_METRIC_NAMES
    assert len(snapshot["counters"]) == MAX_METRIC_NAMES
    events = _trace_events(result)
    assert [event["name"] for event in events if event["ph"] in {"i", "X"}] == [
        "test.count0",
        "test.name0",
    ]
    peak = 4 if prior_drop else 3
    assert result["summary"]["gauges_max"][DROPPED_METRICS_GAUGE] == peak
    assert len(result["summary"]["gauges_max"]) == MAX_METRIC_NAMES + 1
    assert [
        event["args"]["value"] for event in events if event["name"] == DROPPED_METRICS_GAUGE
    ] == list(range(1, peak + 1))
    # The snapshot's own worker-pool wait is one more new name beyond the cap.
    assert snapshot["gauges"][DROPPED_METRICS_GAUGE] >= peak
    assert caplog.text.count("metric name limit") == 1
    await service.aclose()


def test_session_tracks_name_the_session_address() -> None:
    assert session_track("main", "ses_1") == "main/ses_1"
    assert session_track("main", "ses_1", "vbot") == "main@vbot/ses_1"


@pytest.mark.asyncio
async def test_recording_start_status_and_stop_result_follow_the_contract(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = _service(tmp_path)
    with caplog.at_level(logging.INFO, logger="vbot.performance"):
        status = service.start_recording(label="secret label text", max_seconds=60)
        args: dict[str, Any] = {"run_id": "run_1"}
        with measure("chat.run", track="main/ses_1", name="run", args=args):
            await asyncio.sleep(0)
        args.clear()
        args["subscribers"] = [1, 2]
        set_gauge("runs.active", 1)
        count("events.test", track="events", args=args)
        args["subscribers"].append(3)
        result = await service.stop_recording()

    assert set(status) == STATUS_KEYS
    assert status["recording_id"].startswith("perf_")
    assert status["label"] == "secret label text"
    assert status["max_seconds"] == 60
    assert status["truncated"] is False
    assert set(result) == STOP_KEYS
    assert result["recording_id"] == status["recording_id"]
    assert result["stopped_reason"] == "requested"
    assert set(result["summary"]) == {"metrics", "gauges_max", "counters", "stalls"}
    assert result["summary"]["metrics"]["chat.run"]["count"] == 1
    assert result["summary"]["counters"] == {"events.test": 1}
    assert result["summary"]["gauges_max"]["runs.active"] == 1
    span = next(span for span in _complete_spans(result) if span["name"] == "run")
    assert span["cat"] == "chat" and span["args"] == {"run_id": "run_1"}
    instant = next(event for event in _trace_events(result) if event["ph"] == "i")
    assert instant["name"] == "events.test" and instant["args"] == {"subscribers": [1, 2]}
    summary_file = Path(result["trace_path"].replace(".trace.json", ".summary.json"))
    assert json.loads(summary_file.read_text(encoding="utf-8"))["stopped_reason"] == "requested"
    assert service.recording_status() is None
    started, stopped = (r for r in caplog.records if r.name == "vbot.performance")
    assert status["recording_id"] in started.getMessage()
    assert "secret label text" not in caplog.text
    assert "reason=requested" in stopped.getMessage()
    await service.aclose()


@pytest.mark.asyncio
async def test_only_one_recording_is_active_and_stop_requires_one(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with pytest.raises(RecordingInactiveError):
        await service.stop_recording()
    service.start_recording()
    with pytest.raises(RecordingActiveError):
        service.start_recording()
    with pytest.raises(RecordingActiveError):
        _service(tmp_path).start_recording()

    await service.stop_recording()

    with pytest.raises(RecordingInactiveError):
        await service.stop_recording()
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"label": ""},
        {"label": "   "},
        {"label": "x" * 201},
        {"max_seconds": 0},
        {"max_seconds": 3601},
        {"max_seconds": True},
    ],
)
async def test_recording_requests_are_validated(tmp_path: Path, kwargs: dict) -> None:
    service = _service(tmp_path)
    with pytest.raises(ValueError):
        service.start_recording(**kwargs)
    assert service.recording_status() is None


@pytest.mark.asyncio
async def test_measurements_are_emitted_only_within_one_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    now = 100.0
    monkeypatch.setattr(performance_module, "perf_counter", lambda: now)
    before = measure("test.before", track="t")
    before.__enter__()
    reserve = performance_module.new_recording_id

    def delayed_id(*args: Any, **kwargs: Any) -> str:
        nonlocal now
        now += 1
        return reserve(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(performance_module, "new_recording_id", delayed_id)
        assert service.start_recording()["elapsed_seconds"] == 0
    now += 1
    before.__exit__(None, None, None)
    across = measure("test.across", track="t")
    across.__enter__()
    with measure("test.inside", track="t"):
        pass
    record_span("test.late", 90.0, ended=98.0, track="t")
    record_span("test.overlap", 100.0, ended=101.5)
    record_span("test.boundary", 101.0, ended=101.5, track="t")
    # Switch captures after the worker has counted the occurrence but before
    # the public count() call returns.
    recording = service._recording
    assert recording is not None
    add = recording.count
    counted, release = threading.Event(), threading.Event()

    def pause_after_count(*args: Any, **kwargs: Any) -> None:
        add(*args, **kwargs)
        counted.set()
        assert release.wait(5)

    monkeypatch.setattr(recording, "count", pause_after_count)
    worker = threading.Thread(target=count, args=("test.counter",), kwargs={"track": "t"})
    worker.start()
    try:
        assert counted.wait(5)
        first = await service.stop_recording()
        now += 1
        service.start_recording()
    finally:
        release.set()
        worker.join()
    across.__exit__(None, None, None)
    record_span("test.untracked", now)
    second = await service.stop_recording()

    assert [span["name"] for span in _complete_spans(first)] == ["test.inside", "test.boundary"]
    assert set(first["summary"]["metrics"]) == {"test.inside", "test.boundary"}
    assert first["summary"]["counters"] == {"test.counter": 1}
    assert [e["name"] for e in _trace_events(first) if e["ph"] == "i"] == ["test.counter"]
    assert _complete_spans(second) == []
    assert not any(e["ph"] == "i" for e in _trace_events(second))
    assert set(second["summary"]["metrics"]) == {"test.untracked"}
    process_metrics = await _metrics(service)
    assert process_metrics["test.late"]["sum_ms"] == 8000
    assert {"test.before", "test.across", "test.overlap"} <= process_metrics.keys()
    await service.aclose()


@pytest.mark.asyncio
async def test_concurrent_measures_on_one_track_use_different_lanes(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_recording()

    async def step(name: str) -> None:
        with measure("tool.read", track="main/ses_1", name=name):
            await asyncio.sleep(0.01)

    await asyncio.gather(step("a"), step("b"), step("c"))
    result = await service.stop_recording()

    lanes = {span["name"]: span["tid"] for span in _complete_spans(result)}
    assert sorted(lanes.values()) == [0, 1, 2]
    await service.aclose()


@pytest.mark.asyncio
async def test_recording_seeds_current_gauges_on_their_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    set_gauge("worker_pool.test.active", 2, track="worker pool test")
    sink = performance_module._SINK
    lock = sink.lock
    now = 10.0
    monkeypatch.setattr(performance_module, "perf_counter", lambda: now)

    @contextmanager
    def update_at_publication() -> Iterator[None]:
        nonlocal now
        with lock:
            yield
        # First writer after the start boundary, before start_recording returns.
        monkeypatch.setattr(sink, "lock", lock)
        now += 1
        set_gauge("worker_pool.test.active", 0)
        set_gauge("new", 1, track="new pool")

    monkeypatch.setattr(sink, "lock", update_at_publication())
    service.start_recording()
    result = await service.stop_recording()

    events = _trace_events(result)
    processes = {
        event["pid"]: event["args"]["name"] for event in events if event["name"] == "process_name"
    }
    assert [
        (processes[e["pid"]], e["ts"], e["args"]["value"]) for e in events if e["ph"] == "C"
    ] == [
        ("worker pool test", 0, 2),
        ("worker pool test", 1_000_000, 0),
        ("new pool", 1_000_000, 1),
    ]
    assert result["summary"]["gauges_max"] == {"worker_pool.test.active": 2, "new": 1}
    assert (await service.snapshot())["gauges"]["worker_pool.test.active"] == 0
    await service.aclose()


@pytest.mark.asyncio
async def test_recording_stops_itself_after_max_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    loop = asyncio.get_running_loop()
    real_call_later = loop.call_later
    delays: list[float] = []

    def call_later_now(delay: float, callback: Any, *args: Any) -> asyncio.TimerHandle:
        # Record the requested limit, then let the limit expire at once.
        delays.append(delay)
        return real_call_later(0, callback, *args)

    with monkeypatch.context() as patch:
        patch.setattr(loop, "call_later", call_later_now)
        status = service.start_recording(max_seconds=1)
    assert delays == [1]

    deadline = time.monotonic() + 10
    while not (recordings := await service.list_recordings()) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)

    assert service.recording_status() is None
    assert [entry["recording_id"] for entry in recordings] == [status["recording_id"]]
    assert recordings[0]["stopped_reason"] == "max_seconds"
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["queued", "writing"])
async def test_requested_recording_stop_settles_on_cancellation_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    service = _service(tmp_path, history_interval_s=None)
    entered, release = asyncio.Event(), asyncio.Event()
    thread_release = threading.Event()
    loop = asyncio.get_running_loop()
    write = performance_module.write_recording
    worker_run = service._workers.run

    async def held_admission(function: Any, *args: Any, **kwargs: Any) -> Any:
        if function is write:
            entered.set()
            await release.wait()
        return await worker_run(function, *args, **kwargs)

    def held_write(*args: Any, **kwargs: Any) -> dict[str, Any]:
        loop.call_soon_threadsafe(entered.set)
        assert thread_release.wait(5), "recording writer was not released"
        return write(*args, **kwargs)

    if phase == "queued":
        monkeypatch.setattr(service._workers, "run", held_admission)
    else:
        monkeypatch.setattr(performance_module, "write_recording", held_write)
    status = service.start_recording()
    count("test.events", 4)
    stopping = asyncio.create_task(service.stop_recording())
    closing = None
    try:
        await entered.wait()
        assert (await service.snapshot())["recording_writes"] == [
            {"recording_id": status["recording_id"], "state": "writing"}
        ]
        stopping.cancel()
        closing = asyncio.create_task(service.aclose())
        await asyncio.sleep(0)
        assert not stopping.done()
        assert not closing.done()
    finally:
        release.set()
        thread_release.set()
        stopped = await asyncio.gather(stopping, return_exceptions=True)
        if closing is not None:
            await closing
        else:
            await service.aclose()
    assert isinstance(stopped[0], asyncio.CancelledError)
    summary = json.loads(
        (tmp_path / "performance" / f"{status['recording_id']}.summary.json").read_text(
            encoding="utf-8"
        )
    )
    assert summary["summary"]["counters"]["test.events"] == 4
    assert summary["stopped_reason"] == "requested"


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["atomic_write_stream", "atomic_write_text"])
async def test_stop_retries_the_closed_recording_after_a_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    service = _service(tmp_path, retained_recordings=2)
    original = service.start_recording()["recording_id"]
    count("test.events", 4, track="events")

    def fail_write(*args: Any, **kwargs: Any) -> None:
        raise OSError("storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(f"core.performance._recording.{writer}", fail_write)
        for _ in range(2):
            with pytest.raises(PerformanceError):
                await service.stop_recording()
            status = await service.snapshot()
            assert status["recording"] is None
            assert status["recording_writes"] == [{"recording_id": original, "state": "failed"}]
            assert await service.list_recordings() == []
    successor = service.start_recording()["recording_id"]
    count("test.events", 3)
    assert (await service.stop_recording())["recording_id"] == successor
    result = await service.stop_recording()
    assert result["recording_id"] == original
    assert result["summary"]["counters"]["test.events"] == 4
    assert [event["name"] for event in _trace_events(result) if event["ph"] == "i"] == [
        "test.events"
    ]
    assert "recording_writes" not in await service.snapshot()
    assert [entry["recording_id"] for entry in await service.list_recordings()] == [
        successor,
        original,
    ]
    with pytest.raises(RecordingInactiveError):
        await service.stop_recording()
    await service.aclose()


@pytest.mark.asyncio
async def test_recording_publications_cannot_overlap_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path, retained_recordings=1)
    older = service.start_recording()["recording_id"]
    first_writing, second_finishing = asyncio.Event(), asyncio.Event()
    release_first = threading.Event()
    loop = asyncio.get_running_loop()
    write_recording = performance_module.write_recording
    finish = service._finish
    run = service._workers.run
    write_order: list[str] = []

    def hold_first(recording: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if recording.recording_id == older:
            loop.call_soon_threadsafe(first_writing.set)
            assert release_first.wait(5)
        return write_recording(recording, *args, **kwargs)

    async def observe_finish(recording: Any) -> dict[str, Any]:
        if recording.recording_id != older:
            second_finishing.set()
        return await finish(recording)

    async def observe_write(function: Any, *args: Any, **kwargs: Any) -> Any:
        if function is hold_first:
            write_order.append(args[0].recording_id)
        return await run(function, *args, **kwargs)

    monkeypatch.setattr(performance_module, "write_recording", hold_first)
    monkeypatch.setattr(service, "_finish", observe_finish)
    monkeypatch.setattr(service._workers, "run", observe_write)
    stopping = [asyncio.create_task(service.stop_recording())]
    try:
        await first_writing.wait()
        newer = service.start_recording()["recording_id"]
        stopping.append(asyncio.create_task(service.stop_recording()))
        await second_finishing.wait()
        assert write_order == [older]
        release_first.set()
        await asyncio.gather(*stopping)
        assert write_order == [older, newer]
        assert [record["recording_id"] for record in await service.list_recordings()] == [newer]
    finally:
        release_first.set()
        await asyncio.gather(*stopping, return_exceptions=True)
        await service.aclose()


@pytest.mark.asyncio
async def test_truncated_recordings_stop_buffering_at_the_event_limit(tmp_path: Path) -> None:
    service = _service(tmp_path, max_recording_events=4)
    service.start_recording()
    for _ in range(20):
        with measure("test.many", track="t"):
            pass
    status = service.recording_status()
    result = await service.stop_recording()

    assert status is not None and status["truncated"] is True
    assert result["truncated"] is True
    assert result["event_count"] == 4
    assert len(_trace_events(result)) == 4
    assert result["summary"]["metrics"]["test.many"]["count"] == 20
    await service.aclose()


@pytest.mark.asyncio
async def test_only_the_newest_recordings_are_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path, retained_recordings=2)
    ids = []
    for _ in range(2):
        ids.append(service.start_recording()["recording_id"])
        await service.stop_recording()

    def fail_write(*args: Any, **kwargs: Any) -> None:
        raise OSError("storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("core.performance._recording.atomic_write_text", fail_write)
        for _ in range(2):
            failed = service.start_recording()["recording_id"]
            with pytest.raises(PerformanceError):
                await service.stop_recording()
            assert (await service.snapshot())["recording_writes"] == [
                {"recording_id": failed, "state": "failed"}
            ]
    # An abandoned trace has a separate slot, even on the first recovery save.
    assert len(list((tmp_path / "performance").glob("*.trace.json"))) == 3
    for _ in range(2):
        ids.append(service.start_recording()["recording_id"])
        await service.stop_recording()
        recordings = await service.list_recordings()
        assert [entry["recording_id"] for entry in recordings] == [ids[-1], ids[-2]]
    assert not any(ids[0] in path.name for path in (tmp_path / "performance").iterdir())
    assert len(await service.list_recordings(limit=1)) == 1
    assert "recording_writes" not in await service.snapshot()
    await service.aclose()


@pytest.mark.asyncio
async def test_closing_the_service_discards_its_active_recording(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = _service(tmp_path)
    recording_id = service.start_recording()["recording_id"]

    with caplog.at_level(logging.INFO, logger="vbot.performance"):
        await service.aclose()

    assert service.recording_status() is None
    assert "discarded" in caplog.text and recording_id in caplog.text
    assert not (tmp_path / "performance").exists() or not any((tmp_path / "performance").iterdir())


class _UnhashableType(type):
    @override
    def __hash__(cls) -> int:
        raise TypeError("Objects of this type must still be counted")


class CensusProbe(metaclass=_UnhashableType):
    """A type only this test allocates, so its census rows are exact."""


@pytest.mark.asyncio
async def test_heap_census_counts_types_by_generation_and_reports_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(CensusProbe, "__module__", "census_probe.sample.fixture")
    probe = f"{CensusProbe.__module__}.CensusProbe"

    class GuardedType(type):
        @override
        def __getattribute__(cls, name: str) -> Any:
            if name == "__module__":
                raise AssertionError("The heap census must not run metaclass hooks")
            return super().__getattribute__(name)

    class Nested(metaclass=GuardedType):
        __module__ = "nested_probe"

    generations: list[list[Any]] = [[CensusProbe()], [Nested()], [CensusProbe(), []]]

    def list_generation(generation: int) -> list[Any]:
        # A collection between listings could move a probe into a generation
        # still to be counted. Observe the pause on every listing directly.
        assert not gc.isenabled()
        return generations[generation].copy()

    enabled = gc.isenabled()
    monkeypatch.setattr(gc, "get_objects", list_generation)
    monkeypatch.setattr("core.performance._heap._COUNT_SLICE", 2)
    try:
        first = await service.heap_census(top=100)
        assert gc.isenabled() == enabled
        generations[0].extend([CensusProbe(), CensusProbe()])
        second = await service.heap_census(top=100)
        assert gc.isenabled() == enabled
        with pytest.raises(ValueError, match="top"):
            await service.heap_census(top=0)
    finally:
        if enabled:
            gc.enable()
        else:
            gc.disable()
        await service.aclose()

    assert first["previous_taken_at"] is None and first["growth"] == []
    assert all(row["change"] is None for row in first["types"] + first["modules"])
    assert second["previous_taken_at"] == first["taken_at"]
    assert [entry["objects"] for entry in second["generations"]] == [3, 1, 2]
    assert second["tracked"] == 6
    assert {"objects", "collections", "collected", "uncollectable"} <= set(second["generations"][0])
    grown = {row["name"]: row for row in second["growth"]}
    # Each tracked object is counted exactly once.
    assert grown[probe] == {"name": probe, "count": 4, "change": 2}
    # Modules group types by their first two package segments.
    modules = {row["name"]: row for row in second["modules"]}
    assert modules["census_probe.sample"]["change"] == 2
    assert modules["nested_probe"] == {"name": "nested_probe", "count": 1, "change": 0}
