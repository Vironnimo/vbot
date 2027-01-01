"""Window summaries on disk: per-window changes, the shutdown window, reading and retention."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from core.performance import (
    PerformanceService,
    count,
    measure,
    record_duration,
    record_request_wait,
    record_source,
    set_gauge,
)
from core.performance import performance as performance_module
from core.performance._history import append_window
from core.performance._monitor import StallRecord, StallThread

DAY = datetime(2026, 9, 20, 10, 0, tzinfo=UTC)


def _service(tmp_path: Path, **kwargs: Any) -> PerformanceService:
    return PerformanceService(tmp_path / "performance", **{"history_interval_s": 3600, **kwargs})


def _window(started_at: datetime, *, minutes: int = 10, **fields: Any) -> dict[str, Any]:
    return {
        "started_at": started_at.isoformat(),
        "ended_at": (started_at + timedelta(minutes=minutes)).isoformat(),
        "reason": "interval",
        "process_started_at": DAY.isoformat(),
        "metrics": {},
        "counters": {},
        "gauges": {},
        "gauges_max": {},
        "stalls": [],
        "stalls_dropped": 0,
        **fields,
    }


def _append(directory: Path, window: dict[str, Any], **limits: int) -> None:
    append_window(
        directory,
        window,
        retention_days=limits.get("retention_days", 14),
        max_bytes=limits.get("max_bytes", 1 << 20),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("write_failure", [None, "before", "after", "missing-newline"])
async def test_windows_hold_only_their_own_changes_and_outlive_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_failure: str | None
) -> None:
    build = {"version": "1.2.3", "revision": "a" * 40, "branch": None, "release": True}
    service = _service(tmp_path, build=build)
    set_gauge("test.before", 60)
    set_gauge("test.before", 3)
    service.start()
    set_gauge("test.before", 2)
    record_duration("test.op", 100.0)
    record_duration("test.op", 1.0)
    with measure("test.caused", source="core.x.f"):
        pass
    record_source("test.cpu", "pool", 30.0, count=2, max_ms=20.0)
    count("test.events", 3)
    set_gauge("test.level", 7)
    set_gauge("test.level", 2)
    stack = tuple(f"core/x.py:{line} f" for line in range(3))
    samples = tuple((5 - index, (f"core/y\udcff.py:{index} g", *stack)) for index in range(5))
    service._record_stall(  # noqa: SLF001 - watchdog callback.
        StallRecord(
            started_perf=time.perf_counter(),
            started_at=datetime.now(UTC),
            duration_ms=400.0,
            samples=samples,
            threads=(StallThread("performance_0", 150.0, samples),),
            awaited_by=stack,
        )
    )
    with monkeypatch.context() as patch:
        if write_failure is not None:

            def failed_append(*args: Any, **kwargs: Any) -> None:
                if write_failure in {"after", "missing-newline"}:
                    append_window(*args, **kwargs)
                    if write_failure == "missing-newline":
                        (path,) = args[0].glob("*.jsonl")
                        with path.open("r+b") as handle:
                            handle.seek(-1, 2)
                            handle.truncate()
                raise OSError("controlled history write failure")

            patch.setattr(performance_module, "append_window", failed_append)
        await service._write_window("interval")  # noqa: SLF001 - end the window now.
    record_duration("test.op", 5.0)
    count("test.events")
    await service.aclose()

    # A later server process reads the same files.
    later = _service(tmp_path)
    first, second = (await later.history())["windows"]
    await later.aclose()

    assert (first["reason"], second["reason"]) == ("interval", "shutdown")
    assert second["started_at"] == first["ended_at"]
    assert first["process_started_at"] == second["process_started_at"]
    assert first["metrics"]["test.op"]["count"] == 2
    assert first["metrics"]["test.op"]["max_ms"] == 100.0
    assert "buckets" not in first["metrics"]["test.op"]
    assert first["build"] == build
    # Sources belong to one window only.
    assert first["sources"]["test.caused"]["core.x.f"]["count"] == 1
    assert first["sources"]["test.cpu"] == {"pool": {"count": 2, "sum_ms": 30.0, "max_ms": 20.0}}
    assert not {"test.caused", "test.cpu"} & second["sources"].keys()
    assert first["counters"]["test.events"] == 3
    assert (first["gauges"]["test.level"], first["gauges_max"]["test.level"]) == (2, 7)
    assert (first["gauges"]["test.before"], first["gauges_max"]["test.before"]) == (2, 3)
    assert [len(stall["samples"]) for stall in first["stalls"]] == [3]
    assert first["stalls"][0]["samples"][0]["stack"][0] == "core/y\ufffd.py:0 g"
    # Other threads keep only their most frequent stack.
    assert [len(thread["samples"]) for thread in first["stalls"][0]["threads"]] == [1]
    assert first["stalls"][0]["awaited_by"] == list(stack)
    window_op = second["metrics"]["test.op"]
    assert window_op["count"] == 1
    # Extremes the window did not move are bounded by its bucket (about 10%).
    assert 4.5 <= window_op["min_ms"] <= 5.0 <= window_op["max_ms"] <= 5.5
    assert second["counters"]["test.events"] == 1
    # A gauge that did not change reports its level from the window start.
    assert second["gauges_max"]["test.level"] == 2
    assert second["stalls"] == [] and second["stalls_dropped"] == 0


@pytest.mark.asyncio
async def test_a_window_keeps_the_requests_far_slower_than_usual(tmp_path: Path) -> None:
    def wait(model: str, seconds: float, *, answered: bool = True) -> None:
        record_request_wait(
            model, seconds * 1000, answered=answered, describe=lambda: {"run_id": f"{seconds}"}
        )

    service = _service(tmp_path)
    service.start()
    # Without enough answers of its own, a Model's usual wait counts as 10 seconds.
    wait("p/new", 29)
    wait("p/new", 31)
    for _ in range(20):
        wait("p/quick", 2)
        wait("p/slow", 15)
    wait("p/quick", 9)
    wait("p/quick", 11, answered=False)
    wait("p/slow", 40)
    await service._write_window("interval")  # noqa: SLF001 - end the window now.
    for seconds in range(50, 75):
        wait("p/quick", seconds, answered=False)
    await service.aclose()

    first, second = (await _service(tmp_path).history())["windows"]
    assert first["slow_requests"] == [
        {
            "model": "p/new",
            "waited_ms": 31_000,
            "usual_ms": None,
            "answered": True,
            "run_id": "31",
        },
        {
            "model": "p/quick",
            "waited_ms": 11_000,
            "usual_ms": 2_000,
            "answered": False,
            "run_id": "11",
        },
    ]
    assert first["slow_requests_dropped"] == 0
    # A window keeps its longest; waits without an answer never become usual.
    assert [row["run_id"] for row in second["slow_requests"]] == [f"{n}" for n in range(55, 75)]
    assert second["slow_requests_dropped"] == 5
    assert {row["usual_ms"] for row in second["slow_requests"]} == {2_000}


@pytest.mark.asyncio
async def test_a_started_service_ends_a_window_each_interval(tmp_path: Path) -> None:
    service = _service(tmp_path, history_interval_s=0.05)
    service.start()
    deadline = time.monotonic() + 10
    while not (await service.history())["windows"]:
        assert time.monotonic() < deadline, "no interval window written"
        await asyncio.sleep(0.02)
    await service.aclose()

    reader = _service(tmp_path)
    reasons = [window["reason"] for window in (await reader.history())["windows"]]
    await reader.aclose()
    assert reasons[0] == "interval" and reasons[-1] == "shutdown"


@pytest.mark.asyncio
async def test_history_selects_windows_by_time_and_name_and_skips_torn_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "performance" / "history"
    _append(directory, _window(DAY, metrics={"a\u2028b": {"count": 1}, "b": {"count": 2}}))
    with (directory / "2026-09-20.jsonl").open("ab") as handle:
        handle.write(b"decoder-limit\n")
        invalid = {**_window(DAY), "started_at": "2026-09-20T10:10:00+01:72"}
        handle.write(json.dumps(invalid).encode() + b"\n")
        handle.write(json.dumps(_window(DAY, gauges={"a": float("inf")})).encode() + b"\n")
        handle.write(b'{"started_at": "2026-09-20T10:10:00+00:00", "torn": "\xe2\x80')
    load = json.loads

    def decode(source: str, **kwargs: Any) -> Any:
        if source == "decoder-limit":
            raise RecursionError()
        return load(source, **kwargs)

    monkeypatch.setattr(json, "loads", decode)
    _append(directory, _window(DAY + timedelta(minutes=10)))
    _append(directory, _window(DAY + timedelta(hours=14)))
    service = _service(tmp_path)

    def spans(result: dict[str, Any]) -> list[str]:
        return [window["started_at"][11:16] for window in result["windows"]]

    read = await service.history()
    assert spans(read) == ["10:00", "10:10", "00:00"]
    assert not read["complete"] and read["incomplete_days"] == ["2026-09-20"]
    assert spans(await service.history(since=DAY + timedelta(minutes=15))) == ["10:10", "00:00"]
    assert spans(await service.history(until=DAY + timedelta(minutes=5))) == ["10:00"]
    moment = DAY + timedelta(minutes=10)
    assert spans(await service.history(since=moment, until=moment)) == ["10:00", "10:10"]
    assert spans(await service.history(limit=1)) == ["00:00"]
    named = await service.history(until=DAY, names=["a\u2028b"])
    assert named["windows"][0]["metrics"] == {"a\u2028b": {"count": 1}}
    assert (named["interval_seconds"], named["retention_days"]) == (3600, 14)
    with pytest.raises(ValueError):
        await service.history(since=moment, until=DAY)
    with pytest.raises(ValueError, match="offset"):
        await service.history(since=datetime(2026, 9, 20, 10, 0))
    await service.aclose()


@pytest.mark.asyncio
async def test_history_reports_unreadable_days_until_they_can_be_read(
    tmp_path: Path, deny_access: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    directory = tmp_path / "performance" / "history"
    _append(directory, _window(DAY))
    _append(directory, _window(DAY + timedelta(days=1)))
    deny_access(directory / "2026-09-21.jsonl")
    partial = await service.history()
    assert not partial["complete"] and partial["incomplete_days"] == ["2026-09-21"]
    assert partial["windows"] == [_window(DAY)]
    deny_access(directory / "2026-09-20.jsonl")
    missing = await service.history()
    assert not missing["complete"] and missing["windows"] == []
    assert missing["incomplete_days"] == ["2026-09-20", "2026-09-21"]
    deny_access(directory)
    assert not (await service.history())["complete"]
    # A directory can still accept appends while retention cannot list it.
    _append(directory, _window(DAY + timedelta(days=2)))
    monkeypatch.undo()
    recovered = await service.history()
    assert recovered["complete"] and recovered["incomplete_days"] == []
    assert len(recovered["windows"]) == 3
    await service.aclose()


@pytest.mark.asyncio
async def test_history_anchors_backwards_windows_at_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    clock = Mock()
    monkeypatch.setattr(performance_module, "datetime", clock)
    clock.now.return_value = DAY + timedelta(days=1)
    service.start()
    count("test.clock")
    clock.now.return_value = DAY
    await service.aclose()
    directory = tmp_path / "performance" / "history"
    stored = json.loads((directory / "2026-09-20.jsonl").read_bytes())
    assert stored["started_at"] == stored["ended_at"] == DAY.isoformat()
    assert stored["clock_reversed_from"] == (DAY + timedelta(days=1)).isoformat()
    _append(directory, _window(DAY + timedelta(minutes=20), minutes=-20))
    reader = _service(tmp_path)
    current, legacy = (await reader.history(since=DAY, until=DAY))["windows"]
    assert current["counters"]["test.clock"] == 1
    assert legacy["started_at"] == legacy["ended_at"] == DAY.isoformat()
    assert legacy["clock_reversed_from"] == (DAY + timedelta(minutes=20)).isoformat()
    assert not (await reader.history(since=DAY + timedelta(seconds=1)))["windows"]
    # A later append can close earlier on the same day. Select by close
    # time before applying the limit, retaining append order for ties.
    later = _window(DAY + timedelta(minutes=30))
    _append(directory, later)
    _append(directory, _window(DAY + timedelta(minutes=5), minutes=-5))
    latest = (await reader.history(limit=2))["windows"]
    assert latest[0]["clock_reversed_from"] == (DAY + timedelta(minutes=5)).isoformat()
    assert latest[1] == later
    assert (await reader.history(limit=1))["windows"] == [later]
    await reader.aclose()


@pytest.mark.asyncio
async def test_history_days_are_pruned_by_age_and_total_size(tmp_path: Path) -> None:
    directory = tmp_path / "history"
    for day in (1, 2, 10, 14):
        _append(directory, _window(datetime(2026, 9, day, tzinfo=UTC)))
    line_bytes = (directory / "2026-09-14.jsonl").stat().st_size

    _append(directory, _window(datetime(2026, 9, 15, tzinfo=UTC)), retention_days=14)
    after_age = sorted(path.name for path in directory.iterdir())
    _append(
        directory,
        _window(datetime(2026, 9, 15, 1, tzinfo=UTC)),
        max_bytes=round(line_bytes * 3.5),
    )
    after_size = sorted(path.name for path in directory.iterdir())

    assert after_age == [
        "2026-09-02.jsonl",
        "2026-09-10.jsonl",
        "2026-09-14.jsonl",
        "2026-09-15.jsonl",
    ]
    # The current day holds two lines; one more day fits in the limit.
    assert after_size == ["2026-09-14.jsonl", "2026-09-15.jsonl"]

    # After the clock moves back across midnight, protect the day we just
    # appended to, and never prune files outside the writer's naming scheme.
    other = directory / "20260801.jsonl"
    other.write_bytes(b"other data")
    _append(directory, _window(datetime(2026, 9, 14, 23, tzinfo=UTC)), max_bytes=line_bytes)
    assert sorted(path.name for path in directory.iterdir()) == ["2026-09-14.jsonl", other.name]
    assert other.read_bytes() == b"other data"
