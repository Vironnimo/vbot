"""Usage and costs in the Statistics report: tokens, cache figures, prices and Compaction calls.

Saved Session Usage reaches the report through the durable ledger, which
imports it once; the cache diagnostics read the saved Chat steps.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from core.chat.messages import ChatMessage
from core.models.pricing import TokenPricing, price_usage
from core.sessions import ChatSessionManager, SessionAddress
from core.statistics.index import StatisticsIndex
from core.tools import tool_failure
from core.usage import UsageRecorder
from tests.core.sessions.history_fixtures import seed_history
from tests.core.statistics.statistics_test_support import (
    BASE,
    StatisticsFactory,
    _admit,
    _assistant,
    _call,
    _compaction,
    _run_summary,
    _tool,
    _write_session,
)

CLAUDE = "anthropic/claude-sonnet-4"
NOW = datetime(2026, 6, 2, 0, 30, tzinfo=UTC)
Report = dict[str, Any]


def _clock() -> datetime:
    return NOW


def _usage(service: Any, **request: Any) -> Report:
    usage: Report = service.report(sections=["usage"], **request)["usage"]
    return usage


def _rows(usage: Report, dimension: str) -> dict[str, Report]:
    return {row["key"]: row for row in usage["breakdowns"][dimension]}


def test_measured_and_estimated_tokens_stay_separate(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    model = "openrouter/anthropic/claude-sonnet-4"
    _write_session(
        manager,
        "main",
        [
            _assistant(
                model=model,
                at=BASE,
                usage={
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cache_read_tokens": 30,
                    "reasoning_tokens": 12,
                },
            ),
            _assistant(
                model=model,
                at=BASE + timedelta(seconds=1),
                usage={
                    "input_tokens": 7,
                    "output_tokens": 3,
                    "reasoning_tokens": 2,
                    "input_tokens_estimated": True,
                    "output_tokens_estimated": True,
                    "estimated": True,
                },
            ),
            _run_summary(
                status="completed", at=BASE + timedelta(seconds=2), duration_ms=1000, run_id="r1"
            ),
        ],
    )

    usage = _usage(statistics(usage_recorder=ledger, clock=_clock))

    totals = usage["totals"]
    # Token counts include their estimated part, which is reported alongside.
    assert (totals["input_tokens"], totals["estimated_input_tokens"]) == (107, 7)
    assert (totals["output_tokens"], totals["estimated_output_tokens"]) == (23, 3)
    # Every turn counts: reasoning and cache figures include estimated turns.
    assert (totals["reasoning_tokens"], totals["cache_read_tokens"]) == (14, 30)
    model_row = _rows(usage, "model")[model]
    assert (model_row["input_tokens"], model_row["runs"], model_row["sessions"]) == (107, 1, 1)
    assert _rows(usage, "provider")["openrouter"]["reasoning_tokens"] == 14
    assert usage["series"][0]["reasoning_tokens"] == 14


def test_partial_usage_keeps_provider_output_measured(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    _write_session(
        manager,
        "main",
        [
            _assistant(
                model="ollama-cloud/minimax-m3",
                at=BASE,
                usage={
                    "input_tokens": 134_547,
                    "input_tokens_estimated": True,
                    "output_tokens": 2572,
                    "estimated": True,
                },
            ),
            _run_summary(status="completed", at=BASE, duration_ms=1000, run_id="r1"),
        ],
    )

    totals = _usage(statistics(usage_recorder=ledger, clock=_clock))["totals"]

    assert (totals["input_tokens"], totals["estimated_input_tokens"]) == (134_547, 134_547)
    assert (totals["output_tokens"], totals["estimated_output_tokens"]) == (2572, 0)
    assert totals["unreported_calls"] == 0


# -- Breakdowns -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_breakdowns_rank_every_dimension_by_cost_with_runs_and_sessions(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    for project_id, agent_id, run_id, model, cost in [
        (None, "main", "r1", "a/x", 0.3),
        ("vbot", "builder", "p1", "b/y", 0.5),
    ]:
        session = manager.create(agent_id, session_id=f"{run_id}-session", project_id=project_id)
        manager.set_title(session.address, f"Title {run_id}")
        _admit(manager, session.address, run_id)
        seed_history(
            manager.get(session.address),
            [_run_summary(status="completed", at=BASE, duration_ms=100, run_id=run_id)],
        )
        await _call(
            ledger,
            {"input_tokens": 10, "output_tokens": 1, "reported_cost_usd": cost},
            model=model,
            address=session.address,
            run_id=run_id,
        )
    # A standalone Task request belongs to no Agent, Session, Project or Run.
    await _call(
        ledger,
        {"input_tokens": 4, "output_tokens": 0, "reported_cost_usd": 0.1},
        kind="text_embedding",
        model="c/z",
        at=BASE + timedelta(minutes=1),
    )

    usage = _usage(
        statistics(["main"], projects={"vbot": ["builder"]}, clock=_clock, usage_recorder=ledger)
    )

    def ranked(dimension: str) -> list[tuple[str, float | None, int, int]]:
        return [
            (row["key"], row["cost_usd"], row["runs"], row["sessions"])
            for row in usage["breakdowns"][dimension]
        ]

    assert ranked("agent") == [("builder@vbot", 0.5, 1, 1), ("main", 0.3, 1, 1), ("", 0.1, 0, 0)]
    assert ranked("model") == [("b/y", 0.5, 1, 1), ("a/x", 0.3, 1, 1), ("c/z", 0.1, 0, 0)]
    assert ranked("provider") == [("b", 0.5, 1, 1), ("a", 0.3, 1, 1), ("c", 0.1, 0, 0)]
    # Identity (non-Project) usage has the empty Project key.
    assert ranked("project") == [("vbot", 0.5, 1, 1), ("", 0.4, 1, 1)]
    assert ranked("origin") == [("user", 0.8, 2, 2), ("background", 0.1, 0, 0)]
    assert ranked("kind") == [("chat", 0.8, 2, 2), ("text_embedding", 0.1, 0, 0)]
    assert [(row["run_id"], row["session_title"]) for row in usage["top_runs"]] == [
        ("p1", "Title p1"),
        ("r1", "Title r1"),
    ]
    assert [
        (row["agent_id"], row["session_id"], row["session_title"], row["runs"], row["cost_usd"])
        for row in usage["top_sessions"]
    ] == [
        ("builder@vbot", "p1-session", "Title p1", 1, 0.5),
        ("main", "r1-session", "Title r1", 1, 0.3),
    ]
    newest = usage["recent_calls"][0]
    assert newest == {
        "timestamp": "2026-06-01T12:01:00.000000Z",
        "model": "c/z",
        "kind": "text_embedding",
        "status": "completed",
        "origin": "background",
        "agent_id": "",
        "session_id": None,
        "session_title": None,
        "input_tokens": 4,
        "output_tokens": 0,
        "cache_read_tokens": None,
        "estimated_tokens": False,
        "retrospective": False,
        "cost": {"amount_usd": 0.1, "source": "provider"},
        "duration_ms": 0,
        "failure_class": None,
        "http_status": None,
    }
    assert usage["recent_calls"][1]["session_title"] in {"Title p1", "Title r1"}


@pytest.mark.asyncio
async def test_output_speed_keeps_its_basis_and_exact_first_token_percentiles(
    statistics: StatisticsFactory, ledger: UsageRecorder, manager: ChatSessionManager
) -> None:
    def chat(model: str, *, ledger_ms: int = 0, **speed: Any) -> Any:
        usage = {"input_tokens": 10, "output_tokens": 500, "speed": speed}
        return _call(ledger, usage, model=model, at=BASE, duration_ms=ledger_ms)

    await chat(
        "fast/m",
        first_token_ms=200,
        tokens=100,
        window_ms=1000,
        basis="effective",
        provider={"output_tokens_per_second": 200, "window_ms": 500, "tokens": 100},
    )
    await chat(
        "fast/m", first_token_ms=400, tokens=300, window_ms=500, estimated=True, basis="effective"
    )
    # Only the complete retained single response can pair its 500 measured tokens
    # with this old ledger duration. Its stream window measured something else.
    await chat("fast/m", tokens=5, window_ms=200, estimated=True, basis="streaming")
    await chat("fast/m", tokens=35, window_ms=800, estimated=True, basis="streaming")
    historical = await chat(
        "fast/m", first_token_ms=400, tokens=300, window_ms=500, basis="output", ledger_ms=5000
    )
    await _call(ledger, {"output_tokens": 500}, model="orphan/m", at=BASE, duration_ms=5000)
    repaired = await _call(
        ledger, {"output_tokens": 500}, model="repaired/m", at=BASE, duration_ms=5000
    )
    interrupted = await _call(
        ledger, {"output_tokens": 500}, model="interrupted/m", at=BASE, duration_ms=5000
    )

    def retained(model: str, call: str, **extra: Any) -> ChatMessage:
        return _assistant(
            model=model, at=BASE, usage={"usage_call_id": call, "output_tokens": 500, **extra}
        )

    terminal_results = []
    for code in ("tool_call_truncated", "tool_call_rejected"):
        call_id = await chat(
            "partial/m",
            ledger_ms=1000 if code == "tool_call_truncated" else 0,
            tokens=25,
            window_ms=500,
            basis="provider",
        )
        terminal_results.extend(
            [
                retained("partial/m", call_id),
                _tool(
                    name=code,
                    at=BASE,
                    envelope=tool_failure(code, "Terminal response failure"),
                    duration_ms=0,
                ),
                # A later imported copy omits the result and still carries the same id.
                # It cannot undo the terminal outcome already linked to the request.
                retained("partial/m", call_id),
            ]
        )

    restored = await _call(
        ledger,
        {"speed": {"basis": "provider", "tokens": 100, "window_ms": 1000}},
        model="restored/m",
        status="interrupted",
        at=BASE,
    )
    _write_session(
        manager,
        "archive",
        [
            retained("fast/m", historical),
            _tool(
                name="read",
                at=BASE,
                envelope=tool_failure("file_not_found", "Missing file"),
                duration_ms=1,
            ),
            *terminal_results,
            retained("restored/m", restored),
            _tool(
                name="restored",
                at=BASE,
                envelope=tool_failure("tool_call_truncated", "Truncated dispatch"),
                duration_ms=0,
            ),
            _assistant(
                model="imported-partial/m",
                at=BASE,
                usage={
                    "output_tokens": 100,
                    "speed": {
                        "basis": "provider",
                        "tokens": 100,
                        "window_ms": 1000,
                    },
                },
            ),
            _tool(
                name="failed",
                at=BASE,
                envelope=tool_failure("tool_call_truncated", "Truncated dispatch"),
                duration_ms=0,
            ),
            retained("repaired/m", repaired, last_request_usage={"output_tokens": 100}),
            replace(retained("interrupted/m", interrupted), interrupted=True),
        ],
    )
    # A new, explicitly unmeasurable step cannot be reconstructed from the ledger either.
    await chat("fast/m", first_token_ms=900, duration_ms=950, basis="effective", ledger_ms=1500)
    await chat("fast/m", first_token_ms=500, tokens=5, window_ms=0)
    await chat("fast/m", first_token_ms=2500, tokens=50, window_ms=1000, basis="answer")
    await chat("fast/m", first_token_ms=10_000, tokens=70, window_ms=1000, basis="provider")
    await chat("slow/m", first_token_ms=1000, tokens=50, window_ms=1000, basis="provider")
    await _call(ledger, {"input_tokens": 4}, kind="text_embedding", model="embed/m", at=BASE)
    service = statistics(usage_recorder=ledger, clock=_clock)
    usage = _usage(service)

    def speed(row: Report) -> tuple[Any, ...]:
        return (
            row["output_tokens_per_second"],
            row["speed_calls"],
            row["estimated_speed_calls"],
            row["speed_tokens"],
            row["speed_window_ms"],
            row["avg_first_token_ms"],
            row["first_token_calls"],
        )

    models = _rows(usage, "model")
    assert speed(models["fast/m"]) == (40, 2, 2, 40, 1000, 2129, 7)
    assert speed(models["slow/m"]) == (None, 0, 0, 0, 0, 1000, 1)
    assert speed(models["embed/m"]) == (None, 0, 0, 0, 0, None, 0)
    assert speed(usage["totals"]) == (40, 2, 2, 40, 1000, 1988, 8)
    assert speed(_rows(usage, "provider")["fast"]) == speed(models["fast/m"])
    assert models["fast/m"]["speed_by_basis"] == [
        {
            "basis": basis,
            "calls": calls,
            "estimated_calls": estimated,
            "tokens": tokens,
            "window_ms": window,
            "output_tokens_per_second": rate,
        }
        for basis, calls, estimated, tokens, window, rate in (
            ("streaming", 2, 2, 40, 1000, 40),
            ("effective", 3, 1, 900, 6500, 138.5),
            ("provider", 2, 0, 170, 1500, 113.3),
        )
    ]
    for missing in (
        "embed/m",
        "orphan/m",
        "repaired/m",
        "interrupted/m",
        "partial/m",
        "imported-partial/m",
        "restored/m",
    ):
        assert models[missing]["speed_by_basis"] == []
    assert (models["fast/m"]["first_token_p50_ms"], models["fast/m"]["first_token_p95_ms"]) == (
        500,
        10_000,
    )
    assert (usage["totals"]["first_token_p50_ms"], usage["totals"]["first_token_p95_ms"]) == (
        500,
        10_000,
    )
    for dimension, rows in usage["breakdowns"].items():
        assert all("first_token_p50_ms" in row and "first_token_p95_ms" in row for row in rows), (
            dimension
        )
    assert models["embed/m"]["first_token_p50_ms"] is None
    assert models["embed/m"]["first_token_p95_ms"] is None
    await _call(
        ledger,
        {"speed": {"first_token_ms": 99_999, "tokens": 20, "window_ms": 500, "basis": "output"}},
        model="fast/m",
        at=BASE + timedelta(hours=2),
    )
    bounded = _usage(service, since=BASE, until=BASE + timedelta(hours=1))
    assert bounded["totals"] == usage["totals"]
    assert bounded["breakdowns"] == usage["breakdowns"]
    empty = _usage(service, since=BASE - timedelta(hours=1), until=BASE)["totals"]
    assert empty["first_token_p50_ms"] is None
    assert empty["first_token_p95_ms"] is None
    assert empty["speed_by_basis"] == []


# -- Cache figures ------------------------------------------------------------


def test_cache_totals_split_per_provider_model_and_day(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    _write_session(
        manager,
        "main",
        [
            _assistant(
                model=CLAUDE,
                at=BASE,
                usage={
                    "input_tokens": 1000,
                    "output_tokens": 20,
                    "cache_read_tokens": 700,
                    "cache_write_tokens": 100,
                },
            ),
            _assistant(
                model=CLAUDE,
                at=BASE + timedelta(seconds=10),
                usage={
                    "input_tokens": 2000,
                    "output_tokens": 30,
                    "cache_read_tokens": 1800,
                    "cache_write_tokens": 50,
                },
            ),
            # Turns without cache fields count with zero cache reads, estimated
            # turns included.
            _assistant(
                model="ollama/llama3",
                at=BASE + timedelta(seconds=20),
                usage={"input_tokens": 500, "output_tokens": 10},
            ),
            _assistant(
                model=CLAUDE,
                at=BASE + timedelta(seconds=30),
                usage={
                    "input_tokens": 9,
                    "output_tokens": 1,
                    "input_tokens_estimated": True,
                    "output_tokens_estimated": True,
                    "estimated": True,
                },
            ),
        ],
    )

    usage = _usage(statistics(usage_recorder=ledger, clock=_clock))

    def cache(row: Report) -> tuple[int, int, int]:
        return (row["input_tokens"], row["cache_read_tokens"], row["cache_write_tokens"])

    assert cache(usage["totals"]) == (3509, 2500, 150)
    assert cache(_rows(usage, "provider")["anthropic"]) == (3009, 2500, 150)
    assert cache(_rows(usage, "provider")["ollama"]) == (500, 0, 0)
    assert cache(_rows(usage, "model")[CLAUDE]) == (3009, 2500, 150)
    assert usage["series"][0]["cache_read_tokens"] == 2500


def test_session_cache_records_sorted_worst_hit_rate_first(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    def cached_session(*cache_reads: int) -> str:
        return _write_session(
            manager,
            "main",
            [
                _assistant(
                    model=CLAUDE,
                    at=BASE + timedelta(seconds=5 * index),
                    usage={"input_tokens": 1000, "output_tokens": 10, "cache_read_tokens": read},
                )
                for index, read in enumerate(cache_reads)
            ],
        )

    good_session = cached_session(900, 900)
    bad_session = cached_session(100, 100)
    # A single turn is not enough for a meaningful hit rate.
    cached_session(0)

    report = statistics(clock=_clock).report(sections=["diagnostics"])
    records = report["diagnostics"]["cache"]["lowest_hit_rate_sessions"]

    assert [record["session_id"] for record in records] == [bad_session, good_session]
    assert records[0]["hit_rate"] == pytest.approx(0.1)
    assert (records[0]["turns"], records[0]["input_tokens"]) == (2, 2000)
    assert records[0]["cache_read_tokens"] == 200
    assert records[1]["hit_rate"] == pytest.approx(0.9)
    assert records[0]["last_activity"] is not None


def test_suspected_cache_breaks_flag_prefix_collapse_and_skip_explained_misses(
    manager: ChatSessionManager, statistics: StatisticsFactory
) -> None:
    def cached_turn(
        at: datetime,
        *,
        model: str = CLAUDE,
        cache_read: int | None = None,
        cache_write: int | None = None,
        input_tokens: int = 10000,
    ) -> ChatMessage:
        usage = {"input_tokens": input_tokens, "output_tokens": 10}
        if cache_read is not None:
            usage["cache_read_tokens"] = cache_read
        if cache_write is not None:
            usage["cache_write_tokens"] = cache_write
        return _assistant(model=model, at=at, usage=usage)

    later = BASE + timedelta(seconds=10)
    # Only the final physical requests are comparable after transparent retries.
    collapsed = _write_session(
        manager,
        "main",
        [
            _assistant(
                model=CLAUDE,
                at=BASE,
                usage={
                    "input_tokens": 65000,
                    "cache_read_tokens": 17000,
                    "cache_write_tokens": 5500,
                    "last_request_usage": {
                        "input_tokens": 30000,
                        "cache_read_tokens": 5000,
                        "cache_write_tokens": 3000,
                    },
                },
            ),
            _assistant(
                model=CLAUDE,
                at=later,
                usage={
                    "input_tokens": 60000,
                    "cache_read_tokens": 12000,
                    "last_request_usage": {"input_tokens": 30000, "cache_read_tokens": 3000},
                },
            ),
        ],
    )
    # Missing reads do not establish a drop. Missing previous cache counters do not
    # supply a baseline, even when the input (estimated or measured) was large.
    _write_session(
        manager,
        "main",
        [
            cached_turn(BASE, cache_read=9000),
            _assistant(
                model=CLAUDE,
                at=later,
                usage={
                    "input_tokens": 10000,
                    "output_tokens": 10,
                    "input_tokens_estimated": True,
                    "output_tokens_estimated": True,
                    "estimated": True,
                },
            ),
            cached_turn(later, cache_read=9000),
            cached_turn(later),
            cached_turn(later, cache_read=9000),
            _assistant(
                model=CLAUDE,
                at=later,
                usage={"input_tokens": 10000, "cache_read_tokens": 0, "last_request_usage": {}},
            ),
        ],
    )
    # A measured write survives a missing read and an independently estimated
    # input. A subsequent measured zero is evidence of a drop.
    write_only = _write_session(
        manager,
        "main",
        [
            _assistant(
                model=CLAUDE,
                at=BASE,
                usage={
                    "input_tokens": 1000,
                    "input_tokens_estimated": True,
                    "estimated": True,
                    "cache_write_tokens": 7000,
                },
            ),
            cached_turn(later, cache_read=0),
        ],
    )
    # A healthy continuation is evaluated, not suspected.
    _write_session(
        manager,
        "main",
        [
            cached_turn(BASE, cache_read=7000, cache_write=4000),
            cached_turn(later, cache_read=5000),
        ],
    )
    # A cold start and a small initial read precede a healthy, partly cached continuation.
    _write_session(
        manager,
        "main",
        [
            cached_turn(BASE, input_tokens=18000, cache_read=0, cache_write=0),
            cached_turn(later, input_tokens=21600, cache_read=1792, cache_write=0),
            cached_turn(later, input_tokens=22500, cache_read=5376),
            cached_turn(later, input_tokens=37700, cache_read=6144),
        ],
    )
    explained_misses = [
        # Imported history can lack Model identity on both turns.
        [
            replace(turn, model=None, external_history={"source": "codex"})
            for turn in (cached_turn(BASE, cache_read=9000), cached_turn(later, cache_read=0))
        ],
        # A Model switch between turns.
        [
            cached_turn(BASE, cache_read=9000),
            cached_turn(later, cache_read=0, model="anthropic/claude-haiku-4"),
        ],
        # An idle gap beyond the Provider cache TTL.
        [
            cached_turn(BASE, cache_read=9000),
            cached_turn(BASE + timedelta(seconds=301), cache_read=0),
        ],
        # A Compaction checkpoint rebuilds the prefix.
        [
            cached_turn(BASE, cache_read=9000),
            ChatMessage.compaction_checkpoint(
                summary="compacted",
                projection=[ChatMessage.user("tail")],
                compacted_token_count=100,
                timestamp=BASE + timedelta(seconds=5),
            ),
            cached_turn(later, cache_read=0),
        ],
        # A previous prompt below the minimum cacheable size.
        [
            _assistant(
                model=CLAUDE,
                at=BASE,
                usage={"input_tokens": 500, "output_tokens": 5, "cache_read_tokens": 500},
            ),
            cached_turn(later, cache_read=0),
        ],
    ]
    for messages in explained_misses:
        _write_session(manager, "main", messages)

    report = statistics(clock=_clock).report(sections=["diagnostics"])
    breaks = report["diagnostics"]["cache"]["suspected_breaks"]

    assert (breaks["evaluated_turns"], breaks["suspected_turns"]) == (4, 2)
    # Ranking uses measured shortfall; a previous input can remain unknown.
    assert [
        (
            incident["session_id"],
            incident["model"],
            incident["previous_input_tokens"],
            incident["cache_baseline_tokens"],
            incident["cache_read_tokens"],
        )
        for incident in breaks["incidents"]
    ] == [(write_only, CLAUDE, None, 7000, 0), (collapsed, CLAUDE, 30000, 8000, 3000)]
    assert breaks["incidents"][0]["agent_id"] == "main"
    # Overall hit rates still include Usage across all attempts.
    sessions = report["diagnostics"]["cache"]["lowest_hit_rate_sessions"]
    summed = next(row for row in sessions if row["session_id"] == collapsed)
    assert (summed["input_tokens"], summed["cache_read_tokens"]) == (125000, 29000)


# -- Costs --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_billing_preserves_provider_estimates_list_prices_and_allowance(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    session = manager.create("main")
    _admit(manager, session.address, "run")
    go = {
        "amount_usd": 0,
        "source": "provider",
        "billing_source": "go",
        "list_cost_usd": 0.4,
        "allowance_usd": 0.3,
    }
    byok = {
        "amount_usd": 0.025,
        "source": "provider",
        "billing_source": "byok",
        "estimated": True,
        "list_cost_usd": 0.5,
    }
    for model, cost in (("go/m", go), ("byok/m", byok)):
        await _call(
            ledger,
            {"input_tokens": 10, "output_tokens": 2, "cost": cost},
            model=model,
            address=session.address,
            run_id="run",
        )
    await _call(ledger, {"cost": {"source": "unknown", "list_cost_usd": 0}}, model="partial/m")
    service = statistics(usage_recorder=ledger, clock=_clock)

    usage = _usage(service)
    session_usage = await service.session_tree_usage_async(session.address, [])
    for row in (
        usage["totals"],
        usage["top_sessions"][0],
        usage["top_runs"][0],
        session_usage["session"],
    ):
        assert row["cost_usd"] == 0.025
        assert row["reported_cost_usd"] == 0
        assert row["estimated_cost_usd"] == 0.025
        assert row["list_cost_usd"] == 0.9
        assert row["allowance_usd"] == 0.3
    models = _rows(usage, "model")
    assert (models["byok/m"]["reported_calls"], models["byok/m"]["estimated_calls"]) == (0, 1)
    assert models["byok/m"]["uncached_cost_usd"] == 0
    assert models["byok/m"]["allowance_usd"] is None
    partial = models["partial/m"]
    assert partial["cost_usd"] is None and partial["list_cost_usd"] == 0
    assert partial["allowance_usd"] is None
    costs = {row["model"]: row["cost"] for row in usage["recent_calls"]}
    assert costs["go/m"] == go
    assert costs["byok/m"] == byok


@pytest.mark.asyncio
async def test_claude_billing_evidence_survives_the_ledger_and_statistics(
    statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    included = {"source": "provider", "amount_usd": 0.0, "billing_source": "subscription"}
    extra = {
        "source": "unknown",
        "amount_usd": None,
        "reason": "missing_billing",
        "billing_source": "extra_usage",
    }
    estimate = {
        "source": "provider",
        "amount_usd": 0.15,
        "estimated": True,
        "billing_source": "extra_usage",
    }
    api = {**extra, "billing_source": "api"}
    for model, evidence in (
        ("included", {"cost": included}),
        ("extra", {"cost": extra}),
        ("api", {"cost": api}),
        ("estimated", {"cost": estimate}),
        ("legacy", {"reported_cost_usd": 0.0}),
        ("unknown", {}),
    ):
        await _call(
            ledger,
            {"input_tokens": 10, "output_tokens": 2, **evidence},
            model=f"claude-agent/{model}",
        )
    await _call(ledger, {"reported_cost_usd": 0.0}, model="other/model")
    usage = _usage(statistics(usage_recorder=ledger, clock=_clock))
    totals = usage["totals"]
    assert totals["cost_usd"] == totals["estimated_cost_usd"] == 0.15
    assert totals["reported_calls"] == totals["included_calls"] == totals["estimated_calls"] == 1
    assert totals["unpriced_calls"] == 4
    costs = {row["model"]: row["cost"] for row in usage["recent_calls"]}
    assert costs["claude-agent/included"] == included
    assert costs["claude-agent/extra"] == extra
    assert costs["claude-agent/api"] == api
    assert costs["claude-agent/estimated"] == estimate
    assert (
        costs["claude-agent/legacy"]
        == costs["claude-agent/unknown"]
        == {
            "source": "unknown",
            "amount_usd": None,
            "reason": "missing_billing",
            "billing_source": "subscription_unknown",
        }
    )
    assert costs["other/model"] == {"source": "provider", "amount_usd": 0.0}


def test_costs_preserve_saved_prices_and_reprice_retrospective_calls(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    saved = TokenPricing.from_cost({"input": 1, "output": 2}, source="models.dev:test/m")
    usage = {"input_tokens": 1000, "output_tokens": 100}
    _write_session(
        manager,
        "main",
        [
            _assistant(
                model="test/m::connection/account",
                at=BASE,
                usage={**usage, "cost": price_usage(usage, saved)},
            ),
            _assistant(model="test/m", at=BASE + timedelta(hours=1), usage=usage),
            _assistant(
                model="test/m", at=BASE + timedelta(hours=2), usage={"reported_cost_usd": 0}
            ),
            _assistant(model="test/missing", at=BASE + timedelta(hours=3), usage=usage),
        ],
    )
    source = "models.dev:test/m"
    prices = {"test/m": TokenPricing.from_cost({"input": 10, "output": 20}, source=source)}
    service = statistics(usage_recorder=ledger, pricing_lookup=prices.get, clock=_clock)

    usage_section = _usage(service)

    totals = usage_section["totals"]
    assert (
        totals["calls"],
        totals["reported_calls"],
        totals["estimated_calls"],
        totals["unpriced_calls"],
    ) == (4, 1, 2, 1)
    assert totals["reported_cost_usd"] == 0.0
    # The saved snapshot (0.0012) plus the call priced at the current rate (0.012).
    assert totals["estimated_cost_usd"] == 0.0132
    assert totals["retrospective_calls"] == 1
    recent = usage_section["recent_calls"]
    assert [row["retrospective"] for row in recent] == [False, False, True, False]
    assert recent[-1]["cost"]["pricing"]["rates"]["input"] == 1
    assert recent[-1]["model"] == "test/m"
    assert recent[1]["input_tokens"] is None
    # Reading the persisted index again must not change the calculation.
    assert _usage(service) == usage_section
    narrowed = _usage(service, since=BASE + timedelta(hours=2))["totals"]
    assert narrowed["calls"] == 2
    assert narrowed["estimated_cost_usd"] is None
    assert narrowed["unreported_calls"] == 1

    # A changed catalog price reprices only the retrospective call.
    prices["test/m"] = TokenPricing.from_cost({"input": 100, "output": 200}, source=source)
    repriced = _usage(service)["totals"]
    assert repriced["retrospective_calls"] == 1
    assert repriced["estimated_cost_usd"] == 0.1212


def test_compaction_usage_and_context_are_counted_once(
    manager: ChatSessionManager, statistics: StatisticsFactory, ledger: UsageRecorder
) -> None:
    first = _compaction(at=BASE, before=1000, after=300)
    first = replace(
        first,
        usage={
            **(first.usage or {}),
            "compaction_duration_ms": 1200,
            "model_call": {
                "model": "summary/m",
                "usage": {
                    "input_tokens": 800,
                    "output_tokens": 50,
                    "cost": {"amount_usd": 0.004, "source": "provider"},
                },
            },
        },
    )
    second = _compaction(at=BASE + timedelta(hours=2), before=400, after=400)
    second = replace(second, usage={**(second.usage or {}), "context_tokens_after": 450})
    _write_session(
        manager,
        "main",
        [
            first,
            _assistant(
                model="test/m",
                at=BASE + timedelta(hours=1),
                usage={
                    "input_tokens": 650,
                    "output_tokens": 10,
                    "last_request_usage": {"input_tokens": 330},
                },
            ),
            second,
            _assistant(
                model="test/m",
                at=BASE + timedelta(hours=3),
                usage={
                    "input_tokens": 460,
                    "output_tokens": 10,
                    "input_tokens_estimated": True,
                    "estimated": True,
                },
            ),
        ],
    )
    service = statistics(usage_recorder=ledger, clock=_clock)

    report = service.report(sections=["usage", "diagnostics"])

    totals = report["usage"]["totals"]
    assert totals["calls"] == 3
    assert (totals["input_tokens"], totals["estimated_input_tokens"]) == (1910, 460)
    kinds = _rows(report["usage"], "kind")
    assert (kinds["chat"]["calls"], kinds["compaction"]["calls"]) == (2, 1)
    assert kinds["compaction"]["reported_cost_usd"] == 0.004
    context = report["diagnostics"]["compactions"]["context"]
    assert context["average_after_tokens"] == 375
    assert context["reduction_ratio"] == pytest.approx(650 / 1400)
    assert context["non_shrinking"] == 1
    assert context["average_steps_between"] == 1
    assert context["rapid_recompactions"] == 1
    assert (context["duration_observations"], context["average_duration_ms"]) == (1, 1200)
    assert context["average_next_input_tokens"] == 330
    assert context["next_input_observations"] == 1
    # The previous checkpoint outside the range still establishes the interval.
    narrowed = service.report(since=BASE + timedelta(hours=2), sections=["usage", "diagnostics"])
    assert narrowed["diagnostics"]["compactions"]["context"]["average_steps_between"] == 1
    narrowed_kinds = _rows(narrowed["usage"], "kind")
    assert narrowed_kinds["chat"]["calls"] == 1
    # The Run started at BASE, before that window, so no kind counts it there.
    assert narrowed_kinds["chat"]["runs"] == 0
    assert "compaction" not in narrowed_kinds
    # A Run that started in the window counts under every kind it used, even
    # one without an in-window call.
    early = service.report(until=BASE + timedelta(hours=1), sections=["usage"])
    early_kinds = _rows(early["usage"], "kind")
    assert (early_kinds["compaction"]["calls"], early_kinds["compaction"]["runs"]) == (1, 1)
    assert (early_kinds["chat"]["calls"], early_kinds["chat"]["runs"]) == (0, 1)


@pytest.mark.asyncio
async def test_recent_calls_are_the_newest_fifty(
    statistics: StatisticsFactory, ledger: UsageRecorder, index: StatisticsIndex
) -> None:
    address = SessionAddress(None, "main", "busy")
    for second in range(65):
        await _call(
            ledger,
            {"reported_cost_usd": 0.001},
            address=address,
            at=BASE + timedelta(seconds=second - 15),
        )

    service = statistics(usage_recorder=ledger, clock=_clock, index=index)
    usage = _usage(service)

    assert usage["totals"]["calls"] == 65
    assert len(usage["recent_calls"]) == 50
    assert usage["recent_calls"][0]["timestamp"] == "2026-06-01T12:00:49.000000Z"
    assert usage["recent_calls"][-1]["timestamp"] == "2026-06-01T12:00:00.000000Z"
    # A Session no longer listed keeps its requests under its Agent address.
    assert (usage["recent_calls"][0]["agent_id"], usage["recent_calls"][0]["session_id"]) == (
        "main",
        "busy",
    )

    # Concurrent requests can start together and settle in reverse order.
    # Rebuilding from their latest revisions must preserve both the cutoff
    # tie and equal-cost Sessions with reused ids under different Agents.
    paid = {"reported_cost_usd": 1.0}
    pending = await ledger.start(
        model="chat/a", kind="chat", agent_id="main", session_id="archived"
    )
    await _call(ledger, paid, model="chat/b", address=SessionAddress(None, "aux", "archived"))
    _usage(service)
    await ledger.finish(pending, paid)
    tied = _usage(service)
    index.discard()
    assert _usage(service) == tied
