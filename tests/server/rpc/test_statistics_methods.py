"""Tests for the ``statistics.*`` RPC handlers.

The report computations are owned by ``core.statistics``; these tests cover the
RPC edge: parameter validation, the payload form, the default timezone, and the
runtime wiring of the service (Sessions, Agents, Projects, the Skill inventory
and the index).
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.chat.messages import ChatMessage
from core.projects import ProjectStore
from core.sessions import ChatSession, ChatSessionManager
from core.statistics import REPORT_SECTIONS, StatisticsIndex
from core.subagents.links import link_session
from core.usage import UsageRecorder
from core.utils.timestamps import format_canonical_timestamp
from server.events import ServerEventBus
from server.rpc.methods import dispatch_rpc
from server.rpc.statistics_methods import _RuntimeSkillInventory
from tests.core.sessions.history_fixtures import complete_run, settle_run
from tests.session_store_support import prepare_session_store

BASE = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
JsonObject = dict[str, Any]


@dataclass(frozen=True)
class _FakeAgent:
    id: str


class _FakeAgents:
    def __init__(self, agent_ids: list[str]) -> None:
        self._agents = [_FakeAgent(agent_id) for agent_id in agent_ids]

    def list_with_builtins(self) -> list[_FakeAgent]:
        return list(self._agents)


class _FakeSkillRegistry:
    """Stand-in for the runtime's global skill registry (``skills_for`` result)."""

    def __init__(self, skills: list[Any]) -> None:
        self._skills = skills

    def list_all(self) -> list[Any]:
        return list(self._skills)


class _RuntimeStub:
    """A runtime with the surface the statistics service wiring reads."""

    def __init__(self, data_dir: Path, manager: ChatSessionManager, agent_ids: list[str]) -> None:
        self._data_dir = data_dir
        self.chat_sessions = manager
        self.statistics_index = StatisticsIndex(data_dir)
        self.usage_recorder = None
        self.agents = _FakeAgents(agent_ids)
        self.projects = ProjectStore(data_dir, sessions=manager)
        self.global_skills: list[Any] = []
        self.models = SimpleNamespace(pricing_for=lambda _: None)

    def skills_for(self, project_id: str | None, agent_id: str | None = None) -> Any:
        return _FakeSkillRegistry(self.global_skills)

    def timezone_name(self) -> str:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return "Europe/Berlin"

    def agent_skills_dir(self, agent_id: str) -> Path:
        return self._data_dir / "agents" / agent_id / "skills"

    def project_own_skills(self, project_id: str) -> list[Any]:
        return []


def _timing(start: datetime, duration_ms: int) -> dict[str, Any]:
    return {
        "started_at": start.isoformat(),
        "completed_at": (start + timedelta(milliseconds=duration_ms)).isoformat(),
        "duration_ms": duration_ms,
    }


def _state(tmp_path: Path, agent_ids: list[str]) -> tuple[SimpleNamespace, ChatSessionManager]:
    prepare_session_store(tmp_path)
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    runtime = _RuntimeStub(tmp_path, manager, agent_ids)
    return SimpleNamespace(runtime=runtime), manager


def _complete(session: ChatSession, run_id: str, assistant: ChatMessage, duration_ms: int) -> None:
    session = session.start_run(run_id)
    session.append(assistant)
    complete_run(
        session,
        ChatMessage.run_summary(
            run_id=run_id,
            status="completed",
            iteration_count=1,
            timing=_timing(BASE + timedelta(seconds=1), duration_ms),
            timestamp=BASE + timedelta(seconds=2),
        ),
    )


def _seed_session(manager: ChatSessionManager, agent_id: str) -> None:
    _complete(
        manager.create(agent_id),
        "r1",
        ChatMessage.assistant(
            model="openrouter/anthropic/claude-sonnet-4",
            content="hi",
            usage={
                "input_tokens": 30,
                "output_tokens": 5,
                "cache_write_tokens": 4,
                "reasoning_tokens": 3,
            },
            timestamp=BASE,
        ),
        1200,
    )


def _skill(name: str, origin: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(name=name, origin=origin)


async def _result(state: Any, method: str, params: JsonObject) -> JsonObject:
    response = await dispatch_rpc(state, {"method": method, "params": params})
    assert response["ok"] is True, response
    result: JsonObject = response["result"]
    return result


@pytest.mark.asyncio
async def test_report_returns_the_requested_sections_for_the_window_and_timezone(
    tmp_path: Path,
) -> None:
    state, manager = _state(tmp_path, ["main"])
    state.runtime.global_skills = [_skill("deploy", "bundled")]
    _seed_session(manager, "main")
    repo = tmp_path / "repo"
    repo.mkdir()
    state.runtime.projects.create("vbot", "vBot", repo)
    _complete(
        manager.create("builder", project_id="vbot"),
        "p1",
        ChatMessage.assistant(model="openai/gpt-5", content="hi", timestamp=BASE),
        1200,
    )

    result = await _result(state, "statistics.report", {})
    service = state.statistics_service
    windowed = await _result(
        state,
        "statistics.report",
        {
            "since": "2026-07-01T00:30:00+02:00",
            "until": "2026-07-31T00:00:00Z",
            "timezone": "UTC",
            "sections": ["runs", "overview", "runs"],
        },
    )

    assert set(result) == {"generated_at", "window", *REPORT_SECTIONS}
    # Without a timezone the Settings timezone applies.
    assert result["window"] == {
        "since": None,
        "until": None,
        "timezone": "Europe/Berlin",
        "bucket": "day",
    }
    assert result["extensions"] == {"extensions": []}
    # Project Sessions count under their ``agent@project`` address.
    assert result["overview"]["active_agents"] == 2
    assert {row["agent_id"] for row in result["runs"]["agents"]} == {"main", "builder@vbot"}
    assert result["runs"]["totals"]["completed"] == 2
    # The runtime Skill inventory is joined into the skills section.
    assert [row["name"] for row in result["skills"]["skills"]] == ["deploy"]
    # The window is normalized to whole UTC hours and applied; only the
    # requested sections are built; the service is built once.
    assert set(windowed) == {"generated_at", "window", "overview", "runs"}
    assert windowed["window"] == {
        "since": "2026-06-30T22:00:00.000000Z",
        "until": "2026-07-31T00:00:00.000000Z",
        "timezone": "UTC",
        "bucket": "day",
    }
    assert windowed["runs"]["totals"]["total"] == 0
    assert state.statistics_service is service
    assert service._index is state.runtime.statistics_index


@pytest.mark.asyncio
async def test_usage_summary_and_calls_are_independent_projections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, manager = _state(tmp_path, ["main"])
    _seed_session(manager, "main")
    monkeypatch.setattr(
        "core.usage.usage.utc_now_timestamp", lambda: format_canonical_timestamp(BASE)
    )
    request = {
        "sections": ["usage"],
        "since": "2026-06-01T12:00:00Z",
        "until": "2026-06-01T13:00:00Z",
    }
    with closing(UsageRecorder(tmp_path / "model-usage.db")) as usage:
        state.runtime.usage_recorder = usage
        call = await usage.start(model="tasks/model", kind="text_embedding")
        await usage.finish(call, {"input_tokens": 10})
        full = await _result(state, "statistics.report", request)
        summary = await _result(
            state,
            "statistics.report",
            {**request, "usage_detail": "summary", "sparse_usage_series": True},
        )
        calls = await _result(
            state,
            "statistics.report",
            {**request, "usage_detail": "calls", "sparse_usage_series": True},
        )

    assert summary["window"] == calls["window"] == full["window"]
    expected = dict(full["usage"])
    recent_calls = expected.pop("recent_calls")
    assert recent_calls
    assert summary["usage"] == expected
    assert calls["usage"] == {"recent_calls": recent_calls}


def _assert_same_usage_series(sparse: JsonObject, dense: JsonObject, field: str) -> None:
    usage = dict(sparse["usage"])
    series = usage["series"]
    extent = usage.pop("series_range")
    dense_rows = dense["usage"]["series"]
    assert extent["first"] == dense_rows[0][field]
    assert extent["count"] == len(dense_rows)
    assert len(series) < len(dense_rows)
    assert all(point["calls"] > 0 or point["runs"] > 0 for point in series)
    by_key = {point[field]: point for point in series}
    usage["series"] = [
        by_key.get(row[field], {field: row[field], **extent["empty"]}) for row in dense_rows
    ]
    assert usage == dense["usage"]
    assert sparse["window"] == dense["window"]
    assert sparse.get("overview") == dense.get("overview")


@pytest.mark.asyncio
async def test_sparse_usage_series_keeps_cost_and_runs_across_time_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, manager = _state(tmp_path, ["main"])
    midnight = datetime(2026, 10, 25, tzinfo=UTC)
    start = midnight + timedelta(minutes=37, microseconds=123456)
    now = start
    state.event_bus = ServerEventBus()

    with closing(UsageRecorder(tmp_path / "model-usage.db")) as usage:
        state.runtime.usage_recorder = usage
        await _result(state, "statistics.period", {})
        monkeypatch.setattr(state.statistics_service, "_clock", lambda: now)
        period = await _result(state, "statistics.period.start", {})
        assert period["started_at"] == format_canonical_timestamp(start)
        for at, model, consumption in (
            (start - timedelta(microseconds=1), "tasks/earlier", {"reported_cost_usd": 1}),
            (start, "tasks/free", {"input_tokens": 0, "reported_cost_usd": 0}),
            (midnight + timedelta(hours=1, minutes=15), "tasks/unknown", {"input_tokens": 3}),
        ):
            timestamp = format_canonical_timestamp(at)
            monkeypatch.setattr(
                "core.usage.usage.utc_now_timestamp",
                lambda stamp=timestamp: stamp,
            )
            call = await usage.start(model=model, kind="text_embedding")
            await usage.finish(call, consumption)
        repo = tmp_path / "repo"
        repo.mkdir()
        state.runtime.projects.create("vbot", "vBot", repo)
        address = manager.create("builder", project_id="vbot").address
        settle_run(
            manager,
            address,
            "run-only",
            completed_at=format_canonical_timestamp(midnight + timedelta(hours=2, minutes=10)),
        )
        now = midnight + timedelta(hours=6, minutes=37)

        async def report(window: JsonObject, *, sparse: bool = False) -> JsonObject:
            return await _result(
                state,
                "statistics.report",
                {
                    "sections": ["usage", "overview"],
                    "usage_detail": "summary",
                    **window,
                    **({"sparse_usage_series": True} if sparse else {}),
                },
            )

        hour_window = {
            "since": "2026-10-24T23:10:00Z",
            "until": "2026-10-25T04:10:00Z",
            "timezone": "Europe/Berlin",
        }
        hourly = await report(hour_window, sparse=True)
        _assert_same_usage_series(hourly, await report(hour_window), "hour_start")
        # The two local 02:00 hours remain distinct and the Run-only hour stays present.
        assert [
            (row["hour_start"], row["calls"], row["runs"]) for row in hourly["usage"]["series"]
        ] == [
            ("2026-10-25T00:00:00.000000Z", 2, 0),
            ("2026-10-25T01:00:00.000000Z", 1, 0),
            ("2026-10-25T02:00:00.000000Z", 0, 1),
        ]
        assert hourly["usage"]["series"][1]["cost_usd"] is None

        current = await report({"period": True}, sparse=True)
        _assert_same_usage_series(current, await report({"period": True}), "hour_start")
        assert current["window"]["since"] == period["started_at"]
        assert current["usage"]["series_range"]["count"] == 7
        free = current["usage"]["series"][0]
        assert (free["calls"], free["reported_calls"], free["cost_usd"]) == (1, 1, 0)

        dates = {
            "since": "2026-10-23T18:35:00Z",
            "until": "2026-10-27T18:01:00Z",
            "timezone": "Asia/Kolkata",
        }
        daily = await report(dates, sparse=True)
        dense = await report(dates)
        _assert_same_usage_series(daily, dense, "date")
        # The rounded upper bound is 19:00 UTC, already 00:30 on the 28th in Kolkata.
        assert dense["usage"]["series"][-1]["date"] == "2026-10-28"
        assert daily["usage"]["series_range"]["first"] == "2026-10-23"
        assert daily["usage"]["series_range"]["count"] == 6
        assert [row["date"] for row in daily["usage"]["series"]] == ["2026-10-25"]

        now += timedelta(days=7)
        all_time = await report({}, sparse=True)
        _assert_same_usage_series(all_time, await report({}), "date")
        assert all_time["usage"]["series_range"]["first"] == "2026-10-25"
        assert all_time["usage"]["series_range"]["count"] == 8


@pytest.mark.asyncio
async def test_usage_series_includes_activity_on_a_repeated_local_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _manager = _state(tmp_path, [])
    # 02:00 UTC maps to Oct 30 midnight, then the offset moves back by two
    # hours, so a call after the lower bound belongs to Oct 29.
    monkeypatch.setattr("core.usage.usage.utc_now_timestamp", lambda: "1988-10-30T03:30:00.000000Z")
    with closing(UsageRecorder(tmp_path / "model-usage.db")) as usage:
        state.runtime.usage_recorder = usage
        call = await usage.start(model="tasks/model", kind="text_embedding")
        await usage.finish(call, {"input_tokens": 1})
        params = {
            "sections": ["usage"],
            "timezone": "America/Goose_Bay",
            "since": "1988-10-30T02:00:00Z",
            "until": "1988-11-04T00:00:00Z",
        }
        dense = await _result(state, "statistics.report", params)
        sparse = await _result(state, "statistics.report", {**params, "sparse_usage_series": True})

    _assert_same_usage_series(sparse, dense, "date")
    assert sparse["usage"]["series"][0]["date"] == "1988-10-29"
    assert sparse["usage"]["series_range"]["first"] == "1988-10-29"


@pytest.mark.asyncio
async def test_sparse_usage_series_distinguishes_empty_series_from_a_window_without_activity(
    tmp_path: Path,
) -> None:
    state, _manager = _state(tmp_path, [])
    request = {"sections": ["usage"], "sparse_usage_series": True}
    at = "2026-06-01T12:00:00Z"
    for window in ({}, {"since": at, "until": at}):
        empty = await _result(state, "statistics.report", {**request, **window})
        assert empty["usage"]["series"] == []
        assert "series_range" not in empty["usage"]

    window = {"since": at, "until": "2026-06-01T16:00:00Z"}
    bounded = await _result(state, "statistics.report", {**request, **window})
    assert bounded["usage"]["series"] == []
    assert bounded["usage"]["series_range"]["count"] == 4
    dense = await _result(state, "statistics.report", {"sections": ["usage"], **window})
    _assert_same_usage_series(bounded, dense, "hour_start")


@pytest.mark.asyncio
async def test_run_activity_returns_correlated_run_details(tmp_path: Path) -> None:
    state, manager = _state(tmp_path, ["main"])
    _seed_session(manager, "main")

    result = await _result(
        state,
        "statistics.run_activity",
        {"since": "2026-06-01T12:00:00Z", "until": "2026-06-01T12:01:00Z"},
    )

    assert result["total_runs"] == 1
    assert result["truncated"] is False
    assert result["runs"][0]["run_id"] == "r1"
    assert result["runs"][0]["measured_input_tokens"] == 30
    tail = await _result(
        state,
        "statistics.run_activity",
        {"since": "2026-06-01T12:00:00Z", "until": "2026-06-01T12:01:00Z", "limit": 1, "offset": 1},
    )
    assert tail["total_runs"] == 1 and tail["runs"] == [] and not tail["truncated"]
    assert "revision" not in result

    other = manager.create("main")
    _complete(other, "other", ChatMessage.assistant(model="m", content="", timestamp=BASE), 10)
    params = {
        "since": "2026-06-01T12:00:00Z",
        "until": "2026-06-01T12:01:00Z",
        "limit": 1,
        "include_revision": True,
    }
    first = await _result(state, "statistics.run_activity", params)
    params["offset"] = 1
    second = await _result(state, "statistics.run_activity", params)
    assert first["revision"] == second["revision"] and first["runs"] != second["runs"]
    # Same address, same Run data, different generation. Counts cannot detect the replacement.
    manager.delete(other.address)
    replacement = manager.create("main", session_id=other.id)
    _complete(
        replacement, "other", ChatMessage.assistant(model="m", content="", timestamp=BASE), 10
    )
    changed = await _result(state, "statistics.run_activity", params)
    assert first["total_runs"] == changed["total_runs"] == 2
    assert first["revision"] != changed["revision"]


@pytest.mark.asyncio
async def test_session_usage_sums_the_session_and_its_subagents(tmp_path: Path) -> None:
    state, manager = _state(tmp_path, ["main"])
    root = manager.create("main")
    child = manager.create("helper")
    link_session(
        manager,
        child.address,
        subagent_id="sub-child",
        parent=root.address,
        run_id="r1",
        tool_call_id=None,
        tool_call_index=None,
    )
    for session, tokens in ((root, 30), (child, 12)):
        _complete(
            session,
            f"r-{tokens}",
            ChatMessage.assistant(
                model="m", content="hi", usage={"input_tokens": tokens}, timestamp=BASE
            ),
            1,
        )

    result = await _result(
        state, "statistics.session_usage", {"agent_id": "main", "session_id": root.id}
    )
    missing = await dispatch_rpc(
        state,
        {"method": "statistics.session_usage", "params": {"agent_id": "main", "session_id": "x"}},
    )

    assert result["subagent_count"] == 1
    assert result["session"]["input_tokens"] == 30
    assert result["subagents"]["input_tokens"] == 12
    assert result["total"]["input_tokens"] == 42
    batch = await _result(
        state, "statistics.session_usage", {"session_ids": [root.id, child.id, root.id]}
    )
    assert len(batch["sessions"]) == 2
    assert batch["total"]["input_tokens"] == 42
    assert batch["session_count"] == 2
    assert batch["sessions"][1]["session"]["input_tokens"] == 12

    assert missing["ok"] is False


_INVERTED = {"since": "2026-06-10T00:00:00Z", "until": "2026-06-01T00:00:00Z"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "fragment"),
    [
        pytest.param("statistics.report", {"bogus": 1}, "bogus", id="unknown-field"),
        pytest.param("statistics.report", {"period": "true"}, "period", id="period-type"),
        pytest.param(
            "statistics.report",
            {"sparse_usage_series": "true"},
            "sparse_usage_series",
            id="sparse-series-type",
        ),
        pytest.param(
            "statistics.report",
            {"period": True, "since": "2026-06-01T12:00:00Z"},
            "period",
            id="period-and-bounds",
        ),
        pytest.param(
            "statistics.period.start",
            {"since": "2026-06-01T12:00:00Z"},
            "since",
            id="server-start-only",
        ),
        pytest.param("statistics.report", {"since": "not-a-date"}, "since", id="malformed"),
        pytest.param(
            "statistics.report",
            {"since": "2026-06-01T12:00:00", "timezone": "Europe/Berlin"},
            "explicit offset",
            id="report-offset-required",
        ),
        pytest.param("statistics.report", _INVERTED, "since", id="inverted"),
        pytest.param("statistics.report", {"timezone": "Mars/Olympus"}, "timezone", id="zone"),
        pytest.param("statistics.report", {"sections": ["bogus"]}, "bogus", id="section"),
        pytest.param("statistics.report", {"sections": []}, "sections", id="no-sections"),
        pytest.param("statistics.report", {"sections": "runs"}, "sections", id="section-text"),
        # Run activity is bounded: both ends of the window are required.
        pytest.param(
            "statistics.run_activity",
            {"since": "2026-06-01T12:00:00Z"},
            "until",
            id="activity-open-window",
        ),
        pytest.param("statistics.run_activity", _INVERTED, "since", id="activity-inverted"),
        pytest.param(
            "statistics.run_activity",
            {"since": "2026-06-01T12:00:00Z", "until": "2026-06-01T14:00:00"},
            "explicit offset",
            id="activity-offset-required",
        ),
    ],
)
async def test_invalid_statistics_requests_are_rejected(
    method: str, params: JsonObject, fragment: str
) -> None:
    # Request validation may read the timezone but must not reach the index.
    state = SimpleNamespace(runtime=SimpleNamespace(timezone_name=lambda: "Europe/Berlin"))

    response = await dispatch_rpc(state, {"method": method, "params": params})

    assert response["ok"] is False
    assert response["error"]["code"] == "invalid_request"
    assert fragment in response["error"]["message"]


@pytest.mark.asyncio
async def test_report_maps_the_services_unroundable_end_time_to_invalid_request(
    tmp_path: Path,
) -> None:
    state, _manager = _state(tmp_path, ["main"])
    response = await dispatch_rpc(
        state, {"method": "statistics.report", "params": {"until": "9999-12-31T23:59:00Z"}}
    )
    assert response["ok"] is False
    assert response["error"]["code"] == "invalid_request"
    assert "until" in response["error"]["message"]


@pytest.mark.asyncio
async def test_period_changes_publish_shared_state_and_keep_all_time_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, manager = _state(tmp_path, ["main"])
    state.event_bus = ServerEventBus()
    _seed_session(manager, "main")
    assert await _result(state, "statistics.period", {}) == {"started_at": None}
    monkeypatch.setattr(state.statistics_service, "_clock", lambda: BASE + timedelta(minutes=37))
    before = await _result(state, "statistics.report", {"sections": ["usage"]})
    started = await _result(state, "statistics.period.start", {})
    assert started["started_at"] is not None
    assert await _result(state, "statistics.period", {}) == started
    current = await _result(state, "statistics.report", {"period": True, "sections": ["usage"]})
    assert current["window"]["since"] == started["started_at"]
    assert current["usage"]["totals"]["calls"] == 0
    assert await _result(state, "statistics.period.clear", {}) == {"started_at": None}
    after = await _result(state, "statistics.report", {"sections": ["usage"]})
    assert after["usage"] == before["usage"]
    assert [event["payload"] for event in state.event_bus.events] == [
        {"kind": "statistics"},
        {"kind": "statistics"},
    ]


@pytest.mark.asyncio
async def test_an_unreadable_period_is_a_domain_error_that_keeps_the_document(
    tmp_path: Path,
) -> None:
    state, manager = _state(tmp_path, ["main"])
    state.event_bus = ServerEventBus()
    path = Path(manager.data_dir) / "statistics" / "period.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    invalid = '{"format_version": 1, "started_at": "2026-06-01T12:00:00"}'
    path.write_text(invalid)
    for method, params in (
        ("statistics.period", {}),
        ("statistics.period.start", {}),
        ("statistics.period.clear", {}),
        ("statistics.report", {"period": True, "sections": ["usage"]}),
    ):
        response = await dispatch_rpc(state, {"method": method, "params": params})
        assert response["error"]["code"] == "domain_error", method
        assert "$.started_at" in response["error"]["message"], method
    assert path.read_text() == invalid
    assert await _result(state, "statistics.report", {"sections": ["usage"]})
    assert state.event_bus.events == []


def test_runtime_skill_inventory_reads_global_agent_and_project_scopes(tmp_path: Path) -> None:
    state, _manager = _state(tmp_path, ["assistant"])
    runtime = state.runtime
    runtime.global_skills = [_skill("deploy", "bundled"), _skill("teach", "global")]
    # An agent private skills home on disk.
    agent_home = runtime.agent_skills_dir("assistant")
    (agent_home / "private").mkdir(parents=True)
    (agent_home / "private" / "SKILL.md").write_text(
        "---\nname: private\ndescription: A private skill.\n---\nBody.\n",
        encoding="utf-8",
    )
    # A registered project with its own skills.
    repo = tmp_path / "repo"
    repo.mkdir()
    runtime.projects.create("vbot", "vBot", repo)
    runtime.project_own_skills = lambda project_id: [_skill("proj")]

    inventory = _RuntimeSkillInventory(runtime)

    assert inventory.global_skills() == [("deploy", "bundled"), ("teach", "global")]
    assert inventory.agent_skill_names("assistant") == frozenset({"private"})
    # Missing agent home: an empty set, no crash.
    assert inventory.agent_skill_names("nobody") == frozenset()
    # Project skills are tagged with the project display name.
    assert inventory.project_skills("vbot") == [("proj", "project:vBot")]
