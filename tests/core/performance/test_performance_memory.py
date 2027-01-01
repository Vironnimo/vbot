"""Process memory samples and bounded diagnosis through PerformanceService."""

import asyncio
import threading
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from core.performance import (
    AllocationsActiveError,
    AllocationsInactiveError,
    AllocationsUnavailableError,
    PerformanceService,
    _allocations,
    _process_memory,
)


@pytest.mark.asyncio
async def test_public_memory_readings_record_only_observed_phases_and_fresh_peaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = threading.get_ident()
    queued = 0
    size: int | None = 500
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def sample() -> dict[str, float]:
        assert threading.get_ident() != owner
        if size is None:
            return {"memory.complete": 0}
        reading = size
        if reading in (400, 350):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(2)
        return {"memory.complete": 1, "memory.total.uss_mb": reading}

    monkeypatch.setattr(_process_memory, "sample_memory", sample)
    service = PerformanceService(
        tmp_path,
        samplers={"runs.active": lambda: 0, "runs.queued": lambda: queued},
        sample_interval_s=3600,
    )
    service.start()
    try:
        assert (await service.memory())["gauges"]["memory.idle.uss_mb"] == 500
        size = 400
        pending = asyncio.create_task(service.memory())
        await started.wait()
        queued, size = 1, 300
        service.start_recording()
        release.set()
        crossing = (await pending)["gauges"]
        assert "memory.active.uss_mb" not in crossing and "memory.idle.uss_mb" not in crossing
        assert (await service.memory())["gauges"]["memory.active.uss_mb"] == 300
        size = None
        assert (await service.memory())["gauges"]["memory.complete"] == 0
        assert "memory.total.uss_mb" not in (await service.snapshot())["gauges"]
        # A read crossing a History boundary still belongs to the Recording.
        size = 350
        started.clear()
        release.clear()
        pending = asyncio.create_task(service.memory())
        await started.wait()
        await service._write_window("interval")  # noqa: SLF001 - advance the boundary.
        release.set()
        await pending
        summary = (await service.stop_recording())["summary"]
        assert summary["gauges_max"]["memory.total.uss_mb"] == 350
        assert "memory.idle.uss_mb" not in summary["gauges_max"]
        assert summary["counters"]["memory.incomplete"] == 1
        queued, size = 0, 125
        await service.memory()
    finally:
        release.set()
        await service.aclose()
    reader = PerformanceService(tmp_path)
    try:
        first, second = (await reader.history())["windows"]
    finally:
        await reader.aclose()
    assert first["gauges"]["memory.idle.uss_mb"] == 500
    assert first["gauges"]["memory.active.uss_mb"] == 300
    assert "memory.total.uss_mb" not in first["gauges"]
    assert first["gauges_max"]["memory.total.uss_mb"] == 500
    assert second["gauges_max"]["memory.total.uss_mb"] == 125
    assert "memory.active.uss_mb" not in second["gauges_max"] | second["gauges"]
    assert second["counters"]["memory.samples"] == 1


@pytest.mark.asyncio
async def test_shutdown_drains_direct_memory_read_before_releasing_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    running = asyncio.Event()
    release = threading.Event()

    def read() -> dict[str, float]:
        loop.call_soon_threadsafe(running.set)
        assert release.wait(2)
        return {"memory.complete": 0}

    monkeypatch.setattr(_process_memory, "sample_memory", read)
    runs = Mock(return_value=0)
    service = PerformanceService(tmp_path, samplers={"runs.active": runs})
    pending = asyncio.create_task(service.memory())
    await running.wait()
    closing = asyncio.create_task(service.aclose())
    try:
        async with asyncio.timeout(1):
            while not service._memory._closed:  # noqa: SLF001 - wait for admission to close.
                await asyncio.sleep(0)
        assert not closing.done()
    finally:
        release.set()
        await asyncio.gather(closing, pending)
    runs.assert_called_once()


@pytest.mark.asyncio
async def test_allocation_timeout_publishes_one_result_and_releases_the_sampler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    timer = loop.call_later
    expired = []

    def schedule(delay: float, callback: Any, *args: Any) -> asyncio.TimerHandle:
        if delay == 123:
            expired.append(lambda: callback(*args))
        return timer(delay, callback, *args)

    sampler = Mock()
    sampler.stop.return_value = {"samples": 12}
    monkeypatch.setattr(_allocations, "AllocationCapture", lambda: sampler)
    monkeypatch.setattr(_process_memory, "sample_memory", lambda: {"memory.complete": 0})
    service = PerformanceService(tmp_path)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(loop, "call_later", schedule)
            await service.start_allocations(max_seconds=123)
        with pytest.raises(AllocationsActiveError):
            await service.start_allocations()
        assert (await service.snapshot())["allocations"]["state"] == "active"
        expired[0]()
        async with asyncio.timeout(2):
            while (await service.snapshot())["allocations"]["state"] != "ready":
                await asyncio.sleep(0)
        with pytest.raises(AllocationsActiveError):
            await service.start_allocations()
        result = await service.stop_allocations()
        assert result["samples"] == 12 and result["stopped_reason"] == "max_seconds"
        assert result["before"]["gauges"] == result["after"]["gauges"] == {"memory.complete": 0}
        with pytest.raises(AllocationsInactiveError):
            await service.stop_allocations()
        sampler.start.side_effect = RuntimeError()
        with pytest.raises(AllocationsUnavailableError):
            await service.start_allocations()
        sampler.start.side_effect = None
        await service.start_allocations()
        sampler.stop.side_effect = PermissionError()
        with pytest.raises(AllocationsUnavailableError):
            await service.stop_allocations()
        sampler.stop.side_effect = None
        await service.start_allocations()
        assert (await service.stop_allocations())["stopped_reason"] == "requested"
        await service.start_allocations()
        sampler.reset_mock()
    finally:
        await service.aclose()
    sampler.discard.assert_called()
    sampler.stop.assert_not_called()
