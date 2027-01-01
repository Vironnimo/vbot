"""Diagnoses saved by the service itself: what triggers one, what it holds, what is kept."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.performance import PerformanceService, _evidence, record_source
from core.performance._evidence import COOLDOWN_S, EvidenceCollector, write_evidence
from core.performance._limits import RETAINED_EVIDENCE
from core.performance._monitor import StallRecord


def _stall(duration_ms: float, *, gc_ms: float = 0.0) -> StallRecord:
    return StallRecord(
        started_perf=time.perf_counter(),
        started_at=datetime.now(UTC),
        duration_ms=duration_ms,
        samples=((3, ("core/x.py:1 f",)),),
        gc_ms=gc_ms,
    )


async def _saved(service: PerformanceService, count: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    async with asyncio.timeout(10):
        while len(rows := (await service.evidence())["evidence"]) < count:
            await asyncio.sleep(0.01)
    return rows


@pytest.mark.asyncio
async def test_a_long_stall_is_saved_with_its_stack_and_what_was_running(tmp_path: Path) -> None:
    service = PerformanceService(tmp_path, build={"version": "1.2.3"})
    service.start()
    try:
        record_source("test.read", "core.x.f", 12.0)
        service._record_stall(_stall(400.0))  # noqa: SLF001 - watchdog callback.
        service._record_stall(_stall(2_500.0))  # noqa: SLF001
        # Within the cooldown only a far longer stall is worth another one.
        service._record_stall(_stall(3_000.0))  # noqa: SLF001
        (row,) = await _saved(service, 1)
        saved = await service.evidence(row["evidence_id"])
        with pytest.raises(ValueError, match="evidence_id"):
            await service.evidence("../history/2026-09-20")
    finally:
        await service.aclose()

    assert (row["kind"], row["trigger"]["duration_ms"]) == ("stall", 2_500.0)
    assert saved["build"] == {"version": "1.2.3"}
    assert saved["stall"]["samples"][0]["stack"] == ["core/x.py:1 f"]
    assert saved["sources"]["test.read"]["core.x.f"]["sum_ms"] == 12.0
    assert any(task["name"].startswith("LoopMonitor") for task in saved["tasks"])
    # Only a collection pause is explained by the live objects.
    assert saved["census"] is None


@pytest.mark.asyncio
async def test_a_memory_jump_is_saved_with_a_census_once_per_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    service = PerformanceService(tmp_path)
    begun: list[tuple[str, dict[str, Any], bool]] = []
    monkeypatch.setattr(
        EvidenceCollector,
        "_begin",
        lambda _self, kind, trigger, *, census, stall: begun.append((kind, trigger, census)),
    )
    collector = EvidenceCollector(
        tmp_path,
        service._workers,  # noqa: SLF001 - the service's own pool.
        asyncio.Lock(),
        dict,
        clock=lambda: now,
    )
    collector.start()

    def sample(at: float, size: float) -> int:
        nonlocal now
        now = at
        collector.observe_memory({_evidence.SERVER_MEMORY_GAUGE: size})
        return len(begun)

    try:
        assert sample(10, 100) == 0
        assert sample(60, 900) == 0  # Loading after the start.
        assert sample(200, 900) == 0
        assert sample(700, 1_390) == 0
        assert sample(790, 1_410) == 1
        assert sample(800, 2_000) == 1  # Cooldown.
        assert sample(810, 2_900) == 2  # Twice as large as the last one.
        assert sample(1_500, 3_000) == 2
        assert sample(811 + COOLDOWN_S, 3_000) == 2
        assert sample(820 + COOLDOWN_S, 3_600) == 3
    finally:
        await service.aclose()
    assert begun[0] == (
        "memory",
        {"from_mb": 900, "to_mb": 1_410, "within_seconds": 590},
        True,
    )


@pytest.mark.asyncio
async def test_a_collection_stall_takes_a_census_and_old_files_are_pruned(tmp_path: Path) -> None:
    directory = tmp_path / "evidence"
    for index in range(RETAINED_EVIDENCE + 2):
        name = f"memory-20260101T{index:06d}Z"
        write_evidence(directory, {"evidence_id": name, "kind": "memory"})
    service = PerformanceService(tmp_path)
    service.start()
    try:
        before = (await service.evidence())["evidence"]
        service._record_stall(_stall(2_500.0, gc_ms=2_000.0))  # noqa: SLF001
        async with asyncio.timeout(20):
            while (rows := (await service.evidence())["evidence"])[0]["kind"] != "stall":
                await asyncio.sleep(0.01)
        census = (await service.evidence(rows[0]["evidence_id"]))["census"]
        # The user's own census comparison starts fresh.
        own = await service.heap_census(top=1)
    finally:
        await service.aclose()
    assert len(before) == len(rows) == RETAINED_EVIDENCE
    assert census["tracked"] > 0 and "builtins.dict" in census["container_mb"]
    assert own["previous_taken_at"] is None
