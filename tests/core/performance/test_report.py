"""The ranked report over stored windows: findings, comparison and the open window."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from core.performance import PerformanceService, record_duration, record_source
from core.performance._history import append_window
from core.performance._metrics import HistogramData, bucket_index

OLD = {"version": "1.0.0", "revision": "a" * 40, "branch": None, "release": True}
NEW = {"version": "1.1.0", "revision": "b" * 40, "branch": None, "release": True}


def _metric(*values: float, buckets: bool = True) -> dict[str, Any]:
    data = HistogramData()
    for value in values:
        data.add(value, bucket_index(value))
    return {**data.summary(), **({"buckets": data.distribution()} if buckets else {})}


def _stall(started_at: datetime, duration_ms: float, **fields: Any) -> dict[str, Any]:
    return {
        "started_at": started_at.isoformat(),
        "duration_ms": duration_ms,
        "gc_ms": 0.0,
        "loop_cpu_ms": 0.0,
        "cpu_window_ms": duration_ms,
        "awaited_by": [],
        "samples": [],
        "threads": [],
        **fields,
    }


def _slow_request(waited_ms: float, **fields: Any) -> dict[str, Any]:
    return {
        "waited_ms": waited_ms,
        "prepare_ms": 1000.0,
        "retry_ms": 0.0,
        "send_ms": None,
        "reply_ms": None,
        "output_ms": waited_ms - 1000.0,
        **fields,
    }


class _Store:
    """Writes windows of one server process that started a day before ``now``."""

    def __init__(self, directory: Path) -> None:
        self.now = datetime.now(UTC)
        self._directory = directory / "history"

    def add(self, hours_ago: float, **fields: Any) -> datetime:
        started = self.now - timedelta(hours=hours_ago)
        window = {
            "started_at": started.isoformat(),
            "ended_at": (started + timedelta(minutes=10)).isoformat(),
            "reason": "interval",
            "process_started_at": (self.now - timedelta(days=1)).isoformat(),
            "metrics": {},
            "counters": {},
            "gauges": {},
            "gauges_max": {},
            "stalls": [],
            "stalls_dropped": 0,
            **fields,
        }
        append_window(self._directory, window, retention_days=14, max_bytes=1 << 20)
        return started


@pytest.fixture
def store(tmp_path: Path) -> _Store:
    return _Store(tmp_path)


@pytest.mark.asyncio
async def test_report_ranks_what_stands_out(tmp_path: Path, store: _Store) -> None:
    frames = ["threading.py:5 wait", "core/utils/workers.py:9 run", "core/a.py:7 read"]
    at = store.now - timedelta(hours=3)
    store.add(
        3,
        build=NEW,
        gauges={"memory.server.uss_mb": 700.0},
        gauges_max={"memory.server.uss_mb": 900.0, "memory.total.uss_mb": 1000.0},
        stalls_dropped=2,
        slow_requests=[_slow_request(12_000.0), _slow_request(50_000.0)],
        slow_requests_dropped=1,
        stalls=[
            _stall(at, 900, gc_ms=800.0),
            _stall(at, 400, loop_cpu_ms=390.0, samples=[{"count": 1, "stack": frames}]),
            _stall(at, 300, loop_cpu_ms=290.0, samples=[{"count": 1, "stack": frames[1:]}]),
            _stall(at, 500, threads=[{"name": "vbot-db_3", "cpu_ms": 450.0, "samples": []}]),
            _stall(at, 350, samples=[{"count": 1, "stack": ["server/main.py:1 run"]}]),
            _stall(store.now - timedelta(days=1), 5000),
        ],
    )
    store.add(
        2,
        build=NEW,
        metrics={
            "rpc.storm": {**_metric(1.0), "count": 6000, "sum_ms": 6000.0},
            "sqlite.sessions.read": _metric(2.0, 9000.0),
            "worker_pool.images.wait": _metric(4000.0),
            "chat.run": _metric(900_000.0),
        },
        counters={"events.resource_changed.runs": 900, "events.sse": 90_000},
        sources={
            "sqlite.sessions.read": {
                "other": {"count": 9, "sum_ms": 9500.0, "max_ms": 9000.0},
                "core.a.read": {"count": 2, "sum_ms": 9002.0, "max_ms": 9000.0},
            },
            "provider.first_output": {
                "openai/a": {"count": 4, "sum_ms": 20_000.0, "max_ms": 9000.0},
                "other/b": {"count": 1, "sum_ms": 3000.0, "max_ms": 3000.0},
            },
            "provider.hidden_work": {
                "openai/a": {"count": 2, "sum_ms": 12_000.0, "max_ms": 8000.0}
            },
        },
        gauges={"memory.server.uss_mb": 1300.0},
        gauges_max={
            "memory.server.uss_mb": 1400.0,
            "memory.total.uss_mb": 1900.0,
            "runs.active": 4.0,
            "worker_pool.images.waiting": 7.0,
        },
    )

    report = await PerformanceService(tmp_path).report(hours=12)

    assert report["baseline"] is None and report["complete"] is True
    period = report["period"]
    assert (period["runs"], period["stalls"], period["stalls_without_detail"]) == (1, 8, 2)
    assert [(build["version"], build["hours"]) for build in period["builds"]] == [("1.1.0", 0.33)]
    assert [
        (row["cause"], row["thread"], row["place"], row["count"], row["sum_ms"])
        for row in report["stalls"]
    ] == [
        ("startup", "", "", 1, 5000),
        ("garbage_collection", "", "", 1, 900),
        ("loop_code", "", "core/a.py read", 2, 700),
        ("other_thread", "vbot-db", "", 1, 500),
        ("waiting", "", "", 1, 350),
    ]
    # Runs last as long as their Models; they are no slow operation of vBot.
    assert [row["name"] for row in report["operations"]] == ["sqlite.sessions.read", "rpc.storm"]
    assert [row["source"] for row in report["operations"][0]["sources"]] == ["core.a.read", "other"]
    assert [(row["name"], row["peak_per_second"]) for row in report["storms"]] == [
        ("rpc.storm", 10.0),
        ("events.resource_changed.runs", 1.5),
    ]
    assert [(row["name"], row["longest_queue"]) for row in report["queues"]] == [
        ("worker_pool.images.wait", 7.0)
    ]
    assert [(row["source"], row["mean_ms"], row["hidden_mean_ms"]) for row in report["models"]] == [
        ("openai/a", 5000.0, 3000.0),
        ("other/b", 3000.0, None),
    ]
    slow = report["slow_requests"]
    assert (period["slow_requests"], slow["count"]) == (3, 3)
    assert [row["waited_ms"] for row in slow["requests"]] == [50_000.0, 12_000.0]
    assert (slow["phases"]["prepare_ms"], slow["phases"]["output_ms"]) == (2_000.0, 60_000.0)
    memory = report["memory"]
    assert (memory["peak"]["mb"], memory["peak"]["groups"]) == (1900.0, {"server": 1400.0})
    assert [(row["from_mb"], row["to_mb"], row["runs"]) for row in memory["jumps"]] == [
        (700.0, 1400.0, 4.0)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("compare", "hours", "before_mean"),
    [(None, 4, 10.0), ("v1.0.0", 4, 10.0), ("aaaaaaa", 24, 10.0), ("1.1.0", 1, 100.0)],
)
async def test_report_compares_with_the_period_before_or_a_build(
    tmp_path: Path, store: _Store, compare: str | None, hours: int, before_mean: float
) -> None:
    # A window from before distributions were stored still has its percentiles.
    store.add(6, build=OLD, metrics={"rpc.op": _metric(*[10.0] * 50, buckets=False)})
    store.add(2, build=NEW, metrics={"rpc.op": _metric(*[100.0] * 50)})
    service = PerformanceService(tmp_path, build={**NEW, "version": "1.2.0", "revision": "c" * 40})
    service.start()
    for _ in range(50):
        record_duration("rpc.op", 200.0)
    record_source("rpc.op", "core.b.op", 200.0)

    report = await service.report(hours=hours, compare=compare)

    await service.aclose()
    # These windows come from before slow requests were kept: unknown, not none.
    assert report["baseline"]["slow_requests"] is None
    (operation,) = [row for row in report["operations"] if row["name"] == "rpc.op"]
    assert operation["before"]["mean_ms"] == before_mean
    assert operation["before"]["p99_ms"] == pytest.approx(before_mean, rel=0.1)
    # The window still being measured counts, without ending.
    assert operation["sources"][0]["source"] == "core.b.op"
    assert "rpc.op" in [row["name"] for row in report["slower"]]


@pytest.mark.asyncio
async def test_report_names_the_stored_builds_and_survives_damaged_windows(
    tmp_path: Path, store: _Store
) -> None:
    store.add(2, build=NEW)
    store.add(1, metrics={"rpc.op": {"count": 1}})
    service = PerformanceService(tmp_path)

    assert (await service.report())["complete"] is False
    with pytest.raises(ValueError, match=r"stored: 1\.1\.0 b{40}"):
        await service.report(compare="bbbb")
    for hours in (0, 337, True):
        with pytest.raises(ValueError, match="hours must be"):
            await service.report(hours=hours)
