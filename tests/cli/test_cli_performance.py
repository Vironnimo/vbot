"""Tests for the ``vbot performance`` commands: RPC requests and printed output."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, override
from zoneinfo import ZoneInfo

import httpx
import pytest

from cli.server_management import ServerInstance
from tests.cli.cli_test_support import FakeRpc, RunCli

METRIC = {
    "count": 4,
    "sum_ms": 80.0,
    "min_ms": 5.0,
    "max_ms": 40.0,
    "p50_ms": 10.5,
    "p90_ms": 38.1,
    "p99_ms": 40.0,
}
RPC_CHAT_ROW = "- rpc.chat.send count=4 p50_ms=10.5 p90_ms=38.1 p99_ms=40.0 max_ms=40.0 sum_ms=80.0"
SQLITE_ROW = "- sqlite.write count=4 p50_ms=10.5 p90_ms=38.1 p99_ms=3.0 max_ms=40.0 sum_ms=900.0"
RAM = {
    "memory.server.uss_mb": 201.5,
    "memory.embedding.uss_mb": 412.0,
    "memory.mcp.uss_mb": 90.0,
    "memory.shell.uss_mb": 91.5,
    "memory.other.uss_mb": 0.0,
    "memory.total.uss_mb": 795.0,
    "memory.complete": 1,
}


def test_status_shows_slowest_metrics_gauges_stalls_and_recording(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "performance.snapshot",
        {
            "started_at": "2026-09-24T10:00:00+00:00",
            "uptime_seconds": 120.5,
            "metrics": {
                "rpc.chat.send": METRIC,
                "sqlite.write": {**METRIC, "p99_ms": 3.0, "sum_ms": 900.0},
            },
            "gauges": {**RAM, "process.rss_mb": 210.4, "runs.active": 1, "worker_pool.x.active": 0},
            "counters": {"events.resource_changed": 40, "events.sse": 900},
            "stalls": [
                {
                    "started_at": "2026-09-24T10:01:00+00:00",
                    "duration_ms": 320.0,
                    "gc_ms": 250.0,
                    "cpu_window_ms": 200.0,
                    "loop_cpu_ms": 15.6,
                    "samples": [
                        {"count": 1, "stack": ["core/a.py:1 other"]},
                        {
                            "count": 5,
                            "stack": ["core/x.py:10 work", "core/y.py:5 caller", "a", "b"],
                        },
                    ],
                    "awaited_by": ["asyncio/tasks.py:1 gather", "core/r.py:7 run", "c", "d"],
                    "threads": [
                        {
                            "name": "performance_0",
                            "cpu_ms": 187.5,
                            "samples": [{"count": 4, "stack": ["core/z.py:3 census"]}],
                        }
                    ],
                }
            ],
            "recording": {
                "recording_id": "perf_abc",
                "label": "baseline",
                "started_at": "2026-09-24T10:00:30+00:00",
                "elapsed_seconds": 12.5,
                "max_seconds": 300,
                "event_count": 1234,
                "truncated": False,
            },
        },
    )

    code, out, _err = run_cli("performance", "status")

    assert code == 0
    assert rpc.calls == [("performance.snapshot", {})]
    assert out.splitlines() == [
        "started_at=2026-09-24T10:00:00+00:00 uptime_seconds=120.5",
        "recording: id=perf_abc label=baseline elapsed_seconds=12.5 max_seconds=300 "
        "events=1234 truncated=no",
        "gauges: process.rss_mb=210.4 runs.active=1",
        "private RAM (USS, MiB) complete=yes total=795.0 server=201.5 embedding=412.0 "
        "mcp=90.0 shell=91.5 other=0.0",
        "top metrics by p99:",
        RPC_CHAT_ROW,
        SQLITE_ROW,
        "top metrics by total time:",
        SQLITE_ROW,
        RPC_CHAT_ROW,
        "top counters:",
        "- events.sse=900",
        "- events.resource_changed=40",
        "recent stalls (newest first, 1 retained):",
        "- started_at=2026-09-24T10:01:00+00:00 duration_ms=320.0 gc_ms=250.0 "
        "loop_cpu_ms=15.6/200.0 samples=6",
        "    core/x.py:10 work",
        "    core/y.py:5 caller",
        "    a",
        "  awaited by",
        "    asyncio/tasks.py:1 gather",
        "    core/r.py:7 run",
        "    c",
        "  thread performance_0 cpu_ms=187.5/200.0",
        "    core/z.py:3 census",
    ]


def test_memory_distinguishes_unreadable_processes_from_zero_usage(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    partial = {
        "taken_at": "2026-09-24T10:00:00+00:00",
        "gauges": {
            "memory.complete": 0,
            "memory.total.processes": 2,
            "memory.server.uss_mb": 201.5,
            "memory.mcp.processes": 1,
            "memory.other.uss_mb": 0,
            "memory.other.processes": 0,
            "runs.active": 3,
            "runs.queued": 1,
        },
    }
    rpc.reply("performance.memory", partial).reply("performance.memory", partial)
    code, out, _ = run_cli("perf", "memory")
    assert code == 0 and rpc.calls == [("performance.memory", {})]
    assert "runs.active=3 runs.queued=1" in out and "complete=no" in out
    assert "total uss_mb=- processes=2" in out
    assert "mcp uss_mb=- processes=1" in out and "other uss_mb=0 processes=0" in out
    code, out, _ = run_cli("performance", "memory", "--json")
    assert code == 0 and json.loads(out)["result"] == partial


def test_allocation_sampling_targets_the_same_server_and_preserves_reports(
    rpc: FakeRpc, run_cli: RunCli, instance: ServerInstance
) -> None:
    status = {"state": "active", "max_seconds": 13}
    report = {
        "stopped_reason": "max_seconds",
        "rss_before_bytes": 1048576,
        "rss_after_bytes": 2097152,
        "rss_peak_bytes": 3145728,
        "before": {"gauges": RAM},
        "after": {"gauges": {**RAM, "memory.total.uss_mb": 805}},
        "locations": [
            {
                "file": "core/test.py",
                "line": 123,
                "function": "probe\x1b",
                "samples": 4,
                "observed_growth_bytes": 512,
            },
        ],
        "containers": [{"name": "list", "bytes": 1024, "change_bytes": 256}],
        "growth": [{"name": "test.Tracked", "count": 120, "change": 95}],
    }
    rpc.reply("performance.allocations_start", status)
    rpc.reply("performance.allocations_stop", report).reply("performance.allocations_stop", report)
    code, out, _ = run_cli("perf", "allocations", "start", "--max-seconds", "13")
    assert code == 0 and rpc.calls == [("performance.allocations_start", {"max_seconds": 13})]
    assert f"vbot performance allocations stop --host {instance.host} --port {instance.port}" in out
    code, out, _ = run_cli("perf", "allocations", "stop")
    assert code == 0 and rpc.calls[-1] == ("performance.allocations_stop", {})
    assert "total=795.0" in out and "total=805" in out
    assert "sampled_peak=3145728" in out
    assert "core/test.py:123" in out and "observed_growth_bytes=512" in out and "\x1b" not in out
    assert "change_bytes=256" in out and "test.Tracked count=120 change=+95" in out
    code, out, _ = run_cli("perf", "allocations", "stop", "--json")
    assert code == 0 and json.loads(out)["result"] == report


def test_status_reports_an_idle_server_without_samples(
    rpc: FakeRpc, run_cli: RunCli, instance: ServerInstance
) -> None:
    rpc.reply(
        "performance.snapshot",
        {
            "started_at": "2026-09-24T10:00:00+00:00",
            "uptime_seconds": 1.0,
            "metrics": {},
            "gauges": {},
            "stalls": [],
            "recording": None,
        },
    )

    rpc.reply(
        "performance.snapshot",
        {
            "metrics": {},
            "gauges": {},
            "stalls": [],
            "recording": None,
            "recording_writes": [{"recording_id": "perf_unsaved", "state": "failed"}],
        },
    )

    code, out, _err = run_cli("perf", "status")

    assert code == 0
    assert out.splitlines()[1:] == [
        "recording: none",
        "gauges: -",
        "top metrics by p99: -",
        "top metrics by total time: -",
        "top counters: -",
        "recent stalls: none",
    ]
    code, out, _err = run_cli("perf", "status")
    assert code == 0
    assert "perf_unsaved" in out
    assert f"vbot performance record stop --host {instance.host} --port {instance.port}" in out
    assert str(instance.data_dir) in out


@pytest.mark.parametrize(
    ("options", "params"),
    [
        pytest.param(
            ("--label", "baseline", "--max-seconds", "60"),
            {"max_seconds": 60, "label": "baseline"},
            id="label-and-limit",
        ),
        pytest.param((), {"max_seconds": 300}, id="defaults"),
    ],
)
def test_record_start_sends_the_label_and_limit(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], params: dict[str, Any]
) -> None:
    rpc.reply(
        "performance.recording_start",
        {
            "recording_id": "perf_abc",
            "label": "baseline",
            "started_at": "2026-09-24T10:00:00+00:00",
            "elapsed_seconds": 0.0,
            "max_seconds": 60,
            "event_count": 0,
            "truncated": False,
        },
    )

    code, out, _err = run_cli("perf", "record", "start", *options)

    assert code == 0
    assert rpc.calls == [("performance.recording_start", params)]
    assert out.splitlines()[0] == "recording started: id=perf_abc label=baseline max_seconds=60"
    assert "vbot performance record stop" in out


def test_record_stop_prints_the_trace_path_and_perfetto_hint(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "performance.recording_stop",
        {
            "recording_id": "perf_abc",
            "label": None,
            "started_at": "2026-09-24T10:00:00+00:00",
            "duration_seconds": 12.5,
            "event_count": 800,
            "truncated": True,
            "stopped_reason": "max_seconds",
            "trace_path": "C:/data/artifacts/performance/perf_abc.trace.json",
            "summary": {"metrics": {"rpc.chat.send": METRIC}, "gauges_max": {}, "stalls": []},
        },
    )

    code, out, _err = run_cli("performance", "record", "stop")

    assert code == 0
    assert rpc.calls == [("performance.recording_stop", {})]
    assert out.splitlines() == [
        "recording stopped: id=perf_abc reason=max_seconds duration_seconds=12.5 events=800 "
        "truncated=yes stalls=0",
        "trace: C:/data/artifacts/performance/perf_abc.trace.json",
        "open the trace file at https://ui.perfetto.dev",
        "top metrics by p99:",
        RPC_CHAT_ROW,
    ]
    # Writing a large trace may exceed the default RPC timeout.
    assert isinstance(rpc.timeouts[0], httpx.Timeout) and rpc.timeouts[0].read is None


def test_record_stop_without_recording_explains_the_error(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.fail(
        "performance.recording_stop",
        "performance_recording_inactive",
        "No performance recording is active",
    )

    code, out, _err = run_cli("performance", "record", "stop")

    assert code == 1
    assert "performance_recording_inactive: No performance recording is active" in out


@pytest.mark.parametrize(
    ("options", "recordings", "expected"),
    [
        pytest.param(
            ("--limit", "5"),
            [
                {
                    "recording_id": "perf_abc",
                    "label": "baseline",
                    "started_at": "2026-09-24T10:00:00+00:00",
                    "duration_seconds": 12.5,
                    "event_count": 800,
                    "truncated": False,
                    "stopped_reason": "requested",
                    "trace_path": "C:/data/artifacts/performance/perf_abc.trace.json",
                }
            ],
            [
                "Showing 1–1 of 1.",
                "recordings:",
                "- id=perf_abc started_at=2026-09-24T10:00:00+00:00 duration_seconds=12.5 "
                "events=800 truncated=no reason=requested label=baseline",
                "  trace=C:/data/artifacts/performance/perf_abc.trace.json",
            ],
            id="stored",
        ),
        pytest.param((), [], ["no performance recordings stored"], id="empty"),
    ],
)
def test_recordings_lists_the_stored_recordings(
    rpc: FakeRpc,
    run_cli: RunCli,
    options: tuple[str, ...],
    recordings: list[dict[str, Any]],
    expected: list[str],
) -> None:
    rpc.reply("performance.recording_list", {"recordings": recordings})

    code, out, _err = run_cli("performance", "recordings", *options)

    assert code == 0
    assert rpc.calls == [("performance.recording_list", {"limit": 20})]
    assert out.splitlines() == expected


@pytest.mark.parametrize(
    ("previous", "growth", "expected_tail"),
    [
        pytest.param(
            None,
            [],
            ["growth: first census of this server process; run it again later to compare"],
            id="first",
        ),
        pytest.param(
            "2026-09-24T09:00:00+00:00",
            [{"name": "core.runs.RunEvent", "count": 900, "change": 400}],
            [
                "largest growth since 2026-09-24T09:00:00+00:00:",
                "- core.runs.RunEvent count=900 change=+400",
            ],
            id="compared",
        ),
    ],
)
def test_heap_prints_generations_top_types_modules_and_growth(
    rpc: FakeRpc,
    run_cli: RunCli,
    previous: str | None,
    growth: list[dict[str, Any]],
    expected_tail: list[str],
) -> None:
    change = None if previous is None else -5
    rpc.reply(
        "performance.heap",
        {
            "taken_at": "2026-09-24T10:00:00+00:00",
            "duration_ms": 412.5,
            "previous_taken_at": previous,
            "tracked": 1500,
            "generations": [
                {"objects": 100, "collections": 50, "collected": 7, "uncollectable": 0},
                {"objects": 0, "collections": 5, "collected": 1, "uncollectable": 0},
                {"objects": 1400, "collections": 2, "collected": 0, "uncollectable": 0},
            ],
            "frozen": 9000,
            "types": [{"name": "builtins.dict", "count": 600, "change": change}],
            "modules": [{"name": "builtins", "count": 1100, "change": change}],
            "growth": growth,
        },
    )

    code, out, _err = run_cli("performance", "heap", "--top", "5")

    change_text = "" if change is None else " change=-5"
    assert code == 0
    assert rpc.calls == [("performance.heap", {"top": 5})]
    assert out.splitlines() == [
        "heap census: taken_at=2026-09-24T10:00:00+00:00 duration_ms=412.5 tracked=1500 "
        "frozen=9000",
        "generations: gen0 objects=100 collections=50 | gen1 objects=0 collections=5 "
        "| gen2 objects=1400 collections=2",
        "top types:",
        f"- builtins.dict count=600{change_text}",
        "top modules:",
        f"- builtins count=1100{change_text}",
        *expected_tail,
    ]


def _local(value: str, pattern: str = "%Y-%m-%d %H:%M") -> str:
    return datetime.fromisoformat(value).astimezone().strftime(pattern)


HISTORY_WINDOW: dict[str, Any] = {
    "started_at": "2026-09-28T14:30:00+00:00",
    "ended_at": "2026-09-28T14:40:00+00:00",
    "reason": "interval",
    "process_started_at": "2026-09-28T14:00:00+00:00",
    "metrics": {
        "event_loop.lag": {**METRIC, "p99_ms": 41.0},
        "gc.gen2": {**METRIC, "count": 12, "max_ms": 350.0},
    },
    "counters": {"events.sse": 90},
    "gauges": {"process.rss_mb": 700.0},
    "gauges_max": {"process.rss_mb": 812.5, "process.cpu_percent": 95.0, "runs.active": 5},
    "stalls": [{"started_at": "2026-09-28T14:35:00+00:00", "duration_ms": 900.0, "gc_ms": 0.0}],
    "stalls_dropped": 0,
}
WINDOW_START = datetime.fromisoformat(HISTORY_WINDOW["started_at"]).astimezone()
WINDOW_END = datetime.fromisoformat(HISTORY_WINDOW["ended_at"]).astimezone()
WINDOW_SPAN = (
    f"{WINDOW_START.isoformat(sep=' ', timespec='minutes')} to "
    f"{WINDOW_END.isoformat(timespec='minutes').split('T', 1)[1]}"
)
PROCESS_STARTED = datetime.fromisoformat(HISTORY_WINDOW["process_started_at"]).astimezone()
STARTED_LINE = f"server started {PROCESS_STARTED.isoformat(sep=' ', timespec='seconds')}"


@pytest.mark.parametrize(
    ("options", "names", "expected"),
    [
        pytest.param(
            (),
            [
                "process.rss_mb",
                "process.cpu_percent",
                "runs.active",
                "event_loop.lag",
                "gc.gen2",
                "memory.total.uss_mb",
                "memory.idle.uss_mb",
                "memory.active.uss_mb",
                "memory.samples",
                "memory.incomplete",
            ],
            [
                f"- {WINDOW_SPAN} rss_mb_max=812.5 uss_mb_last=795.0 uss_mb_max=900.0 "
                "idle_uss_mb_last=760.0 active_uss_mb_max=900.0 ram_samples=60 incomplete=2 "
                "cpu_percent_max=95.0 runs_active_max=5 "
                "lag_p99_ms=41.0 gc_gen2=12x max_ms=350.0 stalls=37"
            ],
            id="health",
        ),
        pytest.param(
            ("--metric", "gc.gen2", "--metric", "events.sse", "--metric", "process.rss_mb"),
            ["gc.gen2", "events.sse", "process.rss_mb"],
            [
                f"- {WINDOW_SPAN} gc.gen2 count=12 p50_ms=10.5 p90_ms=38.1 p99_ms=40.0 "
                "max_ms=350.0 sum_ms=80.0",
                f"- {WINDOW_SPAN} events.sse=+90",
                f"- {WINDOW_SPAN} process.rss_mb last=700.0 max=812.5",
            ],
            id="series",
        ),
    ],
)
def test_history_prints_window_health_or_metric_series(
    rpc: FakeRpc,
    run_cli: RunCli,
    options: tuple[str, ...],
    names: list[str],
    expected: list[str],
) -> None:
    rpc.reply(
        "performance.history",
        {
            "interval_seconds": 600,
            "retention_days": 14,
            "complete": True,
            "windows": [
                {
                    **HISTORY_WINDOW,
                    "stalls": HISTORY_WINDOW["stalls"] * 20,
                    "stalls_dropped": 17,
                    "gauges": {**HISTORY_WINDOW["gauges"], **RAM, "memory.idle.uss_mb": 760.0},
                    "gauges_max": {
                        **HISTORY_WINDOW["gauges_max"],
                        "memory.active.uss_mb": 900.0,
                        "memory.total.uss_mb": 900.0,
                    },
                    "counters": {"events.sse": 90, "memory.samples": 60, "memory.incomplete": 2},
                }
            ],
        },
    )

    code, out, _err = run_cli("performance", "history", "--hours", "6", *options)

    assert code == 0
    ((method, params),) = rpc.calls
    assert method == "performance.history"
    assert params["names"] == names and params["limit"] == 2016
    until = datetime.fromisoformat(params["until"])
    assert until - datetime.fromisoformat(params["since"]) == timedelta(hours=6)
    assert timedelta(0) <= datetime.now(UTC) - until < timedelta(minutes=1)
    lines = out.splitlines()
    assert lines[0].startswith("performance history: 1 windows of 600 s, oldest first")
    assert lines[1:] == [STARTED_LINE, *expected]


def test_history_reads_through_the_inclusive_server_limit(
    rpc: FakeRpc, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli import performance_management

    class FixedTime(datetime):
        @classmethod
        @override
        def now(cls, tz: tzinfo | None = None) -> FixedTime:
            return cls(2026, 9, 29, 14, 5, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(performance_management, "datetime", FixedTime)
    monkeypatch.setattr(performance_management, "MAX_HISTORY_WINDOWS", 3)
    windows = [
        {**HISTORY_WINDOW, "started_at": f"2026-09-28T14:{minute}:00+00:00"}
        for minute in ("00", "10", "20", "30", "40")
    ]
    rpc.reply(
        "performance.history",
        {"windows": windows[2:], "complete": False, "incomplete_days": ["2026-09-29"]},
    ).reply("performance.history", {"windows": windows[:3]})
    code, out, _ = run_cli("performance", "history", "--all", "--json")
    assert code == 0
    result = json.loads(out)["result"]
    assert result["windows"] == windows
    assert not result["complete"] and result["incomplete_days"] == ["2026-09-29"]
    assert len(rpc.calls) == 2
    assert rpc.calls[-1][1]["until"] == windows[2]["started_at"]


def test_unreadable_history_identifies_the_missing_day(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("performance.history", {"windows": []})
    rpc.reply(
        "performance.history", {"windows": [], "complete": False, "incomplete_days": ["2026-09-29"]}
    )
    code, out, _ = run_cli("performance", "history", "--json")
    assert code == 0 and json.loads(out)["result"]["complete"] is None
    code, out, _ = run_cli("performance", "history")
    assert code == 0 and "2026-09-29" in out


def test_history_at_prints_the_full_windows_containing_a_local_time(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "performance.history",
        {
            "interval_seconds": 600,
            "retention_days": 14,
            "complete": True,
            "windows": [HISTORY_WINDOW],
        },
    )
    moment = _local("2026-09-28T14:35:00+00:00")

    code, out, _err = run_cli("performance", "history", "--at", moment)

    assert code == 0
    ((_method, params),) = rpc.calls
    assert params == {
        "limit": 2016,
        "since": datetime.fromisoformat(moment).astimezone().isoformat(),
        "until": datetime.fromisoformat(moment).astimezone().isoformat(),
    }
    lines = out.splitlines()
    assert lines[1:5] == [
        STARTED_LINE,
        f"window {WINDOW_SPAN} reason=interval",
        "gauges max: process.cpu_percent=95.0 process.rss_mb=812.5 runs.active=5",
        "top metrics by p99:",
    ]
    assert "top counters:" in lines and "- events.sse=90" in lines
    assert "stalls (newest first, 1 stored):" in lines
    code, out, _ = run_cli("performance", "history", "--at", moment, "--metric", "events.sse")
    assert code == 0 and rpc.calls[-1][1]["names"] == ["events.sse"]
    assert "events.sse=+90" in out and "gauges max:" not in out


def test_history_distinguishes_offsets_during_clock_change_and_dates_at_midnight(
    rpc: FakeRpc, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    berlin = ZoneInfo("Europe/Berlin")
    monkeypatch.setattr(
        "cli.performance_management._local_datetime",
        lambda value: datetime.fromisoformat(value).astimezone(berlin),
    )
    rpc.reply(
        "performance.history",
        {
            "interval_seconds": 600,
            "windows": [
                {
                    **HISTORY_WINDOW,
                    "started_at": "2026-10-25T00:55:00+00:00",
                    "ended_at": "2026-10-25T01:05:00+00:00",
                },
                {
                    **HISTORY_WINDOW,
                    "started_at": "2026-10-25T22:55:00+00:00",
                    "ended_at": "2026-10-25T23:05:00+00:00",
                },
                {
                    **HISTORY_WINDOW,
                    "started_at": "2026-10-26T11:00:00.250000+00:00",
                    "ended_at": "2026-10-26T11:00:42+00:00",
                },
            ],
        },
    )

    code, out, _err = run_cli("performance", "history")

    assert code == 0
    assert "2026-10-25 02:55+02:00 to 02:05+01:00" in out
    assert "2026-10-25 23:55+01:00 to 2026-10-26 00:05+01:00" in out
    assert "2026-10-26 12:00:00.250000+01:00 to 12:00:42+01:00" in out

    class BerlinLocalTime(datetime):
        @override
        def astimezone(self, tz: tzinfo | None = None) -> BerlinLocalTime:
            return self.replace(tzinfo=berlin) if self.tzinfo is None else super().astimezone(tz)

    monkeypatch.setattr("cli.performance_management.datetime", BerlinLocalTime)
    count = len(rpc.calls)
    code, out, err = run_cli("performance", "history", "--at", "2026-10-25 02:30")
    assert code == 2
    assert "2026-10-25 02:30:00+02:00" in out + err and "2026-10-25 02:30:00+01:00" in out + err
    assert len(rpc.calls) == count
    code, out, err = run_cli("performance", "history", "--at", "2026-03-29 02:30")
    assert code == 2 and "02:30" in out + err and len(rpc.calls) == count
    for offset in ("+02:00", "+01:00"):
        moment = f"2026-10-25T02:30:00{offset}"
        code, *_ = run_cli("performance", "history", "--at", moment)
        assert code == 0 and rpc.calls[-1][1]["since"] == moment


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param((), "no performance history stored for this period", id="empty"),
        pytest.param(("--at", "yesterday"), "invalid --at time: yesterday", id="bad-time"),
    ],
)
def test_history_reports_an_empty_period_or_an_unreadable_time(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], expected: str
) -> None:
    rpc.reply(
        "performance.history",
        {"interval_seconds": 600, "retention_days": 14, "complete": True, "windows": []},
    )

    _code, out, _err = run_cli("performance", "history", *options)

    assert expected in out

    calls = len(rpc.calls)
    code, _, _ = run_cli("performance", "history", "--hours", "999999999999")
    assert code == 2 and len(rpc.calls) == calls


OPERATION = {
    "name": "sqlite.sessions.read",
    "count": 7_908_601,
    "sum_ms": 14_356_539.9,
    "mean_ms": 1.815,
    "p99_ms": 46.1,
    "max_ms": 16_028.1,
    "approximate": False,
    "sourced_ms": 9_000.0,
    "sources": [
        {"source": "core.sessions.load", "count": 9, "sum_ms": 9_000.0, "max_ms": 1.0},
    ],
    "before": {"count": 1, "mean_ms": 1.011, "p99_ms": 17.0},
}
SLOW_REQUEST = {
    "model": "openai/gpt-5.2",
    "waited_ms": 32_000.0,
    "usual_ms": 7_500.0,
    "answered": True,
    "cancelled": False,
    "started_at": "2026-09-29T10:00:00+00:00",
    "run_id": "run-1",
    "iteration": 3,
    "attempts": 2,
    "prepare_ms": 400.0,
    "retry_ms": 0.0,
    "send_ms": None,
    "reply_ms": 1_600.0,
    "start_ms": 9_000.0,
    "output_ms": 21_000.0,
    "provider_total_ms": 34_000.0,
    "provider_generating_ms": 21_000.0,
    "input_tokens": 90_000,
    "cache_read_tokens": 80_000,
    "trace_ids": ["abc123"],
}
REPORT: dict[str, Any] = {
    "hours": 48,
    "compare": None,
    "complete": True,
    "period": {
        "started_at": "2026-09-28T10:00:00+00:00",
        "ended_at": "2026-09-30T10:00:00+00:00",
        "measured_hours": 20.0,
        "server_processes": 1,
        "builds": [{"version": "1.1.0", "revision": "b" * 40, "hours": 20.0}],
        "runs": 12,
        "stalls": 40,
        "longest_stall_ms": 6_861.3,
        "slow_requests": 3,
    },
    "baseline": None,
    "slower": [],
    "stalls": [
        {
            "cause": "garbage_collection",
            "thread": "",
            "place": "",
            "count": 30,
            "sum_ms": 60_000.0,
            "max_ms": 6_861.3,
            "longest_at": "2026-09-29T10:00:00+00:00",
        }
    ],
    "slow_requests": {
        "count": 3,
        "phases": {"prepare_ms": 800.0, "retry_ms": 0.0, "output_ms": 60_000.0},
        "requests": [
            SLOW_REQUEST,
            {**SLOW_REQUEST, "answered": False, "usual_ms": None, "trace_ids": []},
        ],
    },
    "operations": [OPERATION] * 7,
    "models": [
        {
            "source": "openai/a",
            "count": 4,
            "mean_ms": 5_000.0,
            "max_ms": 9_000.0,
            "hidden_mean_ms": 3_000.0,
        },
        {
            "source": "other/b",
            "count": 1,
            "mean_ms": 3_000.0,
            "max_ms": 3_000.0,
            "hidden_mean_ms": None,
        },
    ],
    "memory": {"peak": None, "jumps": [], "idle_growth": []},
    "evidence": [],
}
EVIDENCE = {
    "evidence_id": "stall-20260929T100000Z",
    "kind": "stall",
    "taken_at": "2026-09-29T10:00:00+00:00",
    "trigger": {"duration_ms": 6_861.3, "gc_ms": 6_000.0},
}


@pytest.mark.parametrize("evidence", [[], [EVIDENCE]])
def test_report_ranks_findings_in_units_and_points_to_the_worst_moment(
    rpc: FakeRpc, run_cli: RunCli, evidence: list[dict[str, Any]]
) -> None:
    rpc.reply("performance.report", {**REPORT, "evidence": evidence})

    code, out, _err = run_cli("performance", "report", "--hours", "48", "--compare", "1.0.0")

    assert code == 0
    assert rpc.calls == [("performance.report", {"hours": 48, "compare": "1.0.0"})]
    lines = out.splitlines()
    assert lines[0].startswith("Performance report for the last 48 hours: 20.0 hours measured")
    assert "Event Loop stalls: 40 (2.0 per hour), longest 6.9 s" in lines
    assert (
        "Unusually slow Model requests: 3. Their waits together: preparing 800 ms, "
        "from then to the first output 60.0 s"
    ) in lines
    slow = next(index for index, line in enumerate(lines) if "openai/gpt-5.2" in line)
    assert lines[slow].endswith("32.0 s to the first output (usually 7.5 s)")
    assert lines[slow + 1 : slow + 4] == [
        "  preparing 400 ms, until the Provider's first reply 1.6 s, from then until the "
        "Model started 9.0 s, from then to the first output 21.0 s; 90000 input tokens, "
        "80000 from cache; 2 attempts",
        "  the Provider reports 34.0 s for the whole answer, 21.0 s of it generating",
        "  Run run-1, Model step 3, debug trace abc123",
    ]
    assert lines[slow + 4].endswith("failed after 32.0 s without output")
    assert "Operations by total time (5 of 7):" in lines
    operation = next(line for line in lines if line.startswith("- sqlite.sessions.read"))
    assert "4.0 h total" in operation and "mean 1.8 ms (before 1.0 ms)" in operation
    assert "  from (known for 9.0 s of it) core.sessions.load 9.0 s" in lines
    models = lines.index("Time to the first readable output, by total time:")
    assert lines[models + 1].endswith("mean 5.0 s, 3.0 s of it after the Model started")
    assert lines[models + 2].endswith("mean 3.0 s, start of the Model unknown")
    command = (
        "performance evidence stall-20260929T100000Z"
        if evidence
        else "performance history --at 2026-09-29T10:00:00+00:00"
    )
    assert lines[-1].startswith(f"Next: vbot {command}")


def test_report_fits_one_page_with_long_names(rpc: FakeRpc, run_cli: RunCli) -> None:
    long = {**OPERATION, "name": "n" * 300}
    rpc.reply(
        "performance.report",
        {
            **REPORT,
            "operations": [long] * 20,
            "slowest": [long] * 20,
            "queues": [long] * 20,
            "waits": [long] * 20,
            "storms": [long] * 20,
            "slower": [long] * 20,
            "faster": [long] * 20,
            "slow_requests": {"requests": [{**SLOW_REQUEST, "model": "m" * 300}] * 20},
        },
    )

    code, out, _err = run_cli("performance", "report")

    assert code == 0 and len(out) <= 10_000
    assert "Operations by total time" in out and "garbage collection: 30 stalls" in out


def test_report_says_when_nothing_was_measured(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("performance.report", {"hours": 24, "period": {"measured_hours": 0, "stalls": 0}})

    assert run_cli("performance", "report")[:2] == (
        0,
        "No performance measurements stored for the last 24 hours.\n",
    )
    assert run_cli("performance", "report", "--hours", "0")[0] == 2


def test_evidence_lists_shows_and_refuses_an_unknown_id(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("performance.evidence", {"evidence": [EVIDENCE]})
    code, out, _err = run_cli("performance", "evidence")
    assert code == 0 and "Saved diagnoses: 1" in out
    assert "stall-20260929T100000Z: the Event Loop stalled for 6.9 s, 6.0 s of it" in out

    code, out, err = run_cli("performance", "evidence", "stall-2")
    assert code == 1 and "stall-20260929T100000Z" in out + err

    full = {
        **EVIDENCE,
        "gauges": {"runs.active": 3},
        "tasks": [{"name": "run_agent", "count": 4}],
        "stall": {"duration_ms": 6_861.3, "samples": [{"count": 2, "stack": ["core/x.py:1 f"]}]},
        "census": {
            "container_mb": {"dict": 120.5},
            "types": [{"name": "dict", "count": 9}],
            "modules": [],
            "previous_taken_at": None,
        },
    }
    rpc.reply("performance.evidence", full)
    code, out, _err = run_cli("performance", "evidence", EVIDENCE["evidence_id"])
    assert code == 0
    for fact in ("runs.active=3", "core/x.py:1 f", "run_agent count=4", "dict=120.5"):
        assert fact in out


def test_evidence_explains_an_empty_list(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("performance.evidence", {"evidence": []})

    code, out, _err = run_cli("performance", "evidence")

    assert code == 0 and out.startswith("No saved diagnoses.")
