"""Session search: ranking, scope, limits and periods."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.chat import ChatMessage
from core.permissions import PermissionBoundary
from core.providers._tool_result_text import render_tool_result_envelope
from core.recall import (
    CanonicalSessionRecallBackend,
    RecallBackendContext,
    RecallSearchCapabilities,
    RecallSearchHit,
    RecallSearchPage,
    RecallSearchRequest,
    SqliteFtsRecallBackend,
)
from core.runs import RunKind
from core.sessions import ChatSessionManager, SessionAddress
from core.tools.session_search import (
    SESSION_SEARCH_RESULT_MAX_BYTES,
    SESSION_SEARCH_TOOL_NAME,
    register_session_search_tool,
    session_search_handler,
)
from core.tools.tools import ToolRegistry
from tests.core.recall.recall_test_support import catch_up_keyword_index
from tests.core.sessions.history_fixtures import admit_run, append_tool_fixture
from tests.core.tools.session_search_test_support import _context, search, success, timestamp
from tests.core.tools.tools_test_support import dispatch_as_executor

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("current_format_data_directory")]


async def test_search_applies_period_and_backend_default_ranking(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("coder", session_id="dated")
    outside = ChatMessage.user("needle old", timestamp=timestamp(1))
    first = ChatMessage.user(
        "We will not implement Telegram in this Session.",
        timestamp=timestamp(2),
    )
    second = ChatMessage.user(
        "Actually, implement Telegram completely from start to finish.",
        timestamp=timestamp(3),
    )
    for message in (outside, first, second):
        session.append(message)

    data = success(
        await search(
            tmp_path,
            {
                "query": "Telegram",
                "period": "2026-05-02/2026-05-03",
            },
            CanonicalSessionRecallBackend(sessions),
        )
    )

    assert [item["message_id"] for item in data["items"]] == [second.id, first.id]
    assert "ranking" not in data


@pytest.mark.parametrize(
    ("zone", "day", "times", "earlier", "later"),
    [
        (
            "Antarctica/Casey",
            "2010-03-04",
            ("12:30", "13:00", "15:00", "16:00"),
            "2010-03-04",
            "2010-03-05",
        ),
        (
            "America/St_Johns",
            "2009-11-01",
            ("02:29", "02:30", "02:31", "03:30"),
            "2009-10",
            "2009-11",
        ),
    ],
)
async def test_local_period_filters_interleaved_dates_before_the_hit_limit(
    tmp_path: Path, zone: str, day: str, times: tuple[str, ...], earlier: str, later: str
) -> None:
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("coder", session_id="rollback")
    messages = [
        ChatMessage.user("needle", timestamp=datetime.fromisoformat(f"{day}T{time}Z"))
        for time in times
    ]
    for message in messages:
        session.append(message)
    await catch_up_keyword_index(sessions)
    for backend in (
        CanonicalSessionRecallBackend(sessions),
        SqliteFtsRecallBackend(RecallBackendContext(tmp_path, sessions)),
    ):
        whole = success(
            await search(
                tmp_path,
                {"query": "needle", "period": f"{later}/{earlier}"},
                backend,
                timezone=zone,
            )
        )
        assert len(whole["items"]) == 4
        for period, indexes in (
            (earlier, (2, 0)),
            (later, (3, 1)),
            (f"{day}T{times[1]}Z/{day}T{times[2]}Z", (2, 1)),
        ):
            data = success(
                await search(
                    tmp_path,
                    {"query": "needle", "period": period, "limit": 2},
                    backend,
                    timezone=zone,
                )
            )
            assert {item["message_id"] for item in data["items"]} == {
                messages[i].id for i in indexes
            }
            assert not data["has_more"]


async def test_a_month_includes_its_last_real_day_even_if_the_final_date_was_skipped(
    tmp_path: Path,
) -> None:
    for period in ("1994-12", "1994-11/1994-12"):
        _, request = await _search_recorded(
            tmp_path, {"query": "needle", "period": period}, timezone="Pacific/Kiritimati"
        )
        assert request.until == datetime(1994, 12, 31, 9, 59, 59, 999999, tzinfo=UTC)


async def test_unscoped_search_keeps_repeated_hits_and_one_session_descriptor(
    tmp_path: Path,
) -> None:
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("coder", session_id="repeated-context")
    first = ChatMessage.user("needle opening context", timestamp=timestamp(1))
    second = ChatMessage.assistant(model="test", content="needle answer", timestamp=timestamp(2))
    session.append(first)
    session.append(second)
    address = SessionAddress(project_id=None, agent_id="coder", session_id="repeated-context")
    sessions.set_title(address, "Repeated context")
    await admit_run(sessions, address, RunKind.USER)

    backend = CanonicalSessionRecallBackend(sessions)
    result = await search(tmp_path, {"query": "needle"}, backend)
    data = success(result)
    registry = ToolRegistry()
    register_session_search_tool(registry, backend, sessions)
    context = _context(tmp_path, project_id=None, permissions=PermissionBoundary.UNRESTRICTED)
    arguments = {"query": "needle"}
    model_result = await dispatch_as_executor(registry, context, arguments)
    text = render_tool_result_envelope(model_result)
    assert text.count("needle opening context") == text.count("needle answer") == 1
    assert text.index("needle answer") < text.index("needle opening context")
    assert "context [0]" in text and "context [1]" in text
    payload = registry.display_for_call(
        SESSION_SEARCH_TOOL_NAME, arguments, context=context, result=model_result
    )
    details = payload["details"]
    empty = await search(tmp_path, {"query": "absent"}, backend)

    assert [item["message_id"] for item in data["items"]] == [second.id, first.id]
    # The row shows the query itself, not the name of the argument carrying it.
    assert payload["summary"] == "needle"
    assert [part["value"] for part in payload["primary"]] == ["needle"]
    assert payload["facts"] == [{"kind": "count", "value": 2, "unit": "results", "at_least": False}]
    # The user sees the query and each match with its conversation, speaker and time.
    assert details == [
        {"type": "text", "label": "query", "source": {"from": "arguments", "path": ["query"]}},
        {
            "type": "results",
            "items": [
                {
                    "title": "Repeated context",
                    "meta": "Assistant",
                    "time": data["items"][0]["timestamp"],
                    "text": "needle answer",
                },
                {
                    "title": "Repeated context",
                    "meta": "User",
                    "time": data["items"][1]["timestamp"],
                    "text": "needle opening context",
                },
            ],
        },
    ]
    assert registry.display_for_call(SESSION_SEARCH_TOOL_NAME, {}, result=empty)["details"][1:] == [
        {"type": "notice", "level": "info", "text": "No saved conversation matched the search."}
    ]
    assert len(data["sessions"]) == 1
    assert data["sessions"][0] == {
        "agent_id": "coder",
        "session_id": "repeated-context",
        "title": "Repeated context",
    }
    assert all("title" not in item and "run_kinds" not in item for item in data["items"])


async def test_search_returns_at_most_ten_results_without_pagination(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    messages = []
    for index in range(12):
        session = sessions.create("coder", session_id=f"hit-{index}")
        message = ChatMessage.user(f"needle {index}", timestamp=timestamp(index + 1))
        session.append(message)
        messages.append(message)
    backend = CanonicalSessionRecallBackend(sessions)

    data = success(await search(tmp_path, {"query": "needle"}, backend))

    assert len(data["items"]) == 10
    assert data["items"][0]["message_id"] == messages[-1].id
    assert data["has_more"] is True
    assert "next_cursor" not in data


async def test_unscoped_search_rechecks_hit_sessions_before_result_shaping(
    tmp_path: Path,
) -> None:
    """Visibility travels in the request; hits a backend still returns are rechecked."""
    sessions = ChatSessionManager(tmp_path)
    root = sessions.create("coder", session_id="root")
    duplicate = ChatMessage.user("needle duplicated", timestamp=timestamp(1))
    root.append(duplicate)
    # Reflection forks inherit the root's entry without copying it.
    reflection_ids = [
        (await sessions.fork(root.address, run_kind=RunKind.SKILL_REFLECTION)).id for _ in range(2)
    ]
    other_messages = []
    for index in range(2):
        session = sessions.create("coder", session_id=f"other-{index}")
        message = ChatMessage.user(f"needle distinct {index}", timestamp=timestamp(index + 2))
        session.append(message)
        other_messages.append(message)

    seen_requests: list[RecallSearchRequest] = []

    class _RankedBackend:
        def search_capabilities(self) -> RecallSearchCapabilities:
            return RecallSearchCapabilities(result_type="message", guidance="Test search.")

        async def search_page(self, request: RecallSearchRequest) -> RecallSearchPage:
            seen_requests.append(request)

            def hit(session_id: str, message: ChatMessage, score: float) -> RecallSearchHit:
                return RecallSearchHit(
                    result_type="message",
                    session_id=session_id,
                    message_id=message.id,
                    role=str(message.role),
                    timestamp=str(message.timestamp),
                    text=str(message.content),
                    score=score,
                )

            return RecallSearchPage(
                hits=(
                    hit(reflection_ids[0], duplicate, 1.0),
                    hit(reflection_ids[1], duplicate, 0.9),
                    hit("root", duplicate, 0.8),
                    hit("other-0", other_messages[0], 0.7),
                    hit("other-1", other_messages[1], 0.6),
                ),
                result_type="message",
                ranking="test",
                snapshot_id="snapshot",
                has_more=False,
                total_candidate_sessions=5,
            )

    data = success(await search(tmp_path, {"query": "needle"}, _RankedBackend(), sessions=sessions))

    assert [request.limit for request in seen_requests] == [10]
    assert seen_requests[0].excluded_session_ids == ("current-session",)
    assert seen_requests[0].include_subagents is False
    assert [item["session_id"] for item in data["items"]] == [
        "root",
        "other-0",
        "other-1",
    ]
    assert data["has_more"] is False


async def test_session_scoped_search_keeps_multiple_hits_and_does_not_overfetch(
    tmp_path: Path,
) -> None:
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("coder", session_id="target")
    messages = [
        ChatMessage.user(f"needle {index}", timestamp=timestamp(index + 1)) for index in range(2)
    ]
    for message in messages:
        session.append(message)

    data = success(
        await search(
            tmp_path,
            {"query": "needle", "session_id": "target"},
            CanonicalSessionRecallBackend(sessions),
        )
    )

    assert [item["message_id"] for item in data["items"]] == list(
        reversed([message.id for message in messages])
    )


async def test_fts_search_keeps_backend_relevance(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    sparse = sessions.create("coder", session_id="sparse")
    dense = sessions.create("coder", session_id="dense")
    sparse.append(ChatMessage.user("telegram once " + ("filler " * 500), timestamp=timestamp(3)))
    dense.append(
        ChatMessage.user(
            "telegraminstallation telegram twice",
            timestamp=timestamp(1),
        )
    )
    backend = SqliteFtsRecallBackend(RecallBackendContext(data_dir=tmp_path, sessions=sessions))
    await catch_up_keyword_index(sessions)

    data = success(await search(tmp_path, {"query": "telegram"}, backend))

    assert "degraded" not in data
    assert "backend" not in data
    assert "ranking" not in data
    assert [item["session_id"] for item in data["items"]] == ["dense", "sparse"]


async def test_search_understands_unambiguous_keyword_syntax(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    target = sessions.create("coder", session_id="target")
    messages = [
        ChatMessage.user("webhook delivery"),
        ChatMessage.user("webhook retries before delivery"),
        ChatMessage.user("polling and code a*b"),
    ]
    target.append_many(messages)
    backend = SqliteFtsRecallBackend(RecallBackendContext(tmp_path, sessions))
    cases = {
        '"webhook"': (0, 1),
        '"webhook delivery"': (0,),
        "webhook*": (0, 1),
        "delivery OR polling": (0, 1, 2),
        "delivery OR poll*": (0, 1, 2),
        "a*b": (2,),
    }
    for query, matches in cases.items():
        data = success(await search(tmp_path, {"query": query}, backend))
        assert {hit["message_id"] for hit in data["items"]} == {messages[i].id for i in matches}
    # A backend that only takes a topic description keeps its own query syntax.
    _, request = await _search_recorded(tmp_path, {"query": '"webhook delivery"'})
    assert request.query == '"webhook delivery"'


@pytest.mark.parametrize("tool_name", ["session_search", "session_read"])
async def test_search_excludes_its_own_persisted_results(
    tmp_path: Path,
    tool_name: str,
) -> None:
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("coder", session_id="artifact-loop")
    append_tool_fixture(
        session,
        ChatMessage.tool(
            tool_call_id="call-1",
            name=tool_name,
            content="needle artifact",
            timestamp=timestamp(2),
        ),
    )
    real = ChatMessage.user("needle real", timestamp=timestamp(1))
    session.append(real)

    data = success(
        await search(tmp_path, {"query": "needle"}, CanonicalSessionRecallBackend(sessions))
    )

    assert [item["message_id"] for item in data["items"]] == [real.id]


async def test_sync_extension_search_runs_outside_event_loop(tmp_path: Path) -> None:
    caller_thread = threading.get_ident()

    class _SyncBackend:
        sessions = ChatSessionManager(tmp_path)
        search_thread: int | None = None

        def search_capabilities(self) -> RecallSearchCapabilities:
            return RecallSearchCapabilities(result_type="message", guidance="Search messages.")

        def search_page(self, request: Any) -> RecallSearchPage:
            assert request.query == "extension"
            self.search_thread = threading.get_ident()
            return RecallSearchPage((), "message", "extension", "snapshot", False, 0)

    backend = _SyncBackend()
    data = success(await search(tmp_path, {"query": "extension"}, backend))

    assert data["items"] == []
    assert backend.search_thread is not None
    assert backend.search_thread != caller_thread


@pytest.mark.parametrize("programmatic", [True, False])
async def test_only_the_model_view_fits_excerpts_to_the_context_budget(
    tmp_path: Path, programmatic: bool
) -> None:
    sessions = ChatSessionManager(tmp_path)
    texts = [f"needle-{index} " + ("🌲" * (2100 if index == 9 else 1600)) for index in range(10)]
    for index, text in enumerate(texts):
        session = sessions.create("coder", session_id=f"large-excerpt-{index}")
        session.append(ChatMessage.user(text, timestamp=timestamp(index + 1)))

    lookup = AsyncMock(return_value=True)
    registry = ToolRegistry()
    register_session_search_tool(
        registry, CanonicalSessionRecallBackend(sessions), sessions, skill_check=lookup
    )
    context = _context(
        tmp_path,
        project_id=None,
        permissions=PermissionBoundary.UNRESTRICTED,
        programmatic=programmatic,
    )
    allowed = ["session_search", "skill", "bash"]
    # This first Message fits in either projection.
    success(
        await dispatch_as_executor(
            registry, context, {"query": "needle", "session_id": "large-excerpt-0"}, allowed
        )
    )
    lookup.assert_not_awaited()
    arguments = {"query": "needle", "tag": "x"}
    result = await dispatch_as_executor(registry, context, arguments, allowed)
    data = success(result)
    if programmatic:
        lookup.assert_not_awaited()
        assert sorted(item["excerpt"]["text"] for item in data["items"]) == texts
    else:
        lookup.assert_awaited_once()
        assert "references/session-search.md" in data["guidance"]
        assert all(f"needle-{index} " in data["content"] for index in range(10))
    direct = await session_search_handler(
        context, arguments, CanonicalSessionRecallBackend(sessions)
    )
    for envelope in (result, direct):
        assert success(envelope)["note"].count('"tag"') == 1
        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
        assert (len(encoded) > SESSION_SEARCH_RESULT_MAX_BYTES) is programmatic


async def test_page_can_fit_wider_excerpts_that_cover_each_others_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("coder", session_id="overlap")
    question = "needle ".ljust(800, "q")
    answer = "needle ".ljust(800, "a") + " more" + "a" * 995
    session.append_many(
        [ChatMessage.user(question), ChatMessage.assistant(model="test", content=answer)]
    )
    backend = CanonicalSessionRecallBackend(sessions)
    arguments = {"query": "needle"}
    # 800 characters cover the two neighboring prefixes. Shorter excerpts
    # must repeat both context blocks, and the full answer exceeds this budget.
    with monkeypatch.context() as sizing:
        sizing.setattr("core.tools._session_recall_results.SESSION_SEARCH_EXCERPT_MAX_CHARS", 800)
        covered = await search(tmp_path, arguments, backend, programmatic=False)
    budget = len(json.dumps(covered, ensure_ascii=False, separators=(",", ":")).encode()) + 10
    monkeypatch.setattr(
        "core.tools._session_recall_results.SESSION_SEARCH_RESULT_MAX_BYTES", budget
    )
    result = await search(tmp_path, arguments, backend, programmatic=False)
    content = success(result)["content"]
    assert question in content and answer[:805] in content
    assert "Context in Session" not in content
    assert len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) <= budget


class _RecordingBackend:
    """Returns no hits and records each request."""

    def __init__(self, *, has_more: bool = False) -> None:
        self.requests: list[RecallSearchRequest] = []
        self.has_more = has_more

    def search_capabilities(self) -> RecallSearchCapabilities:
        return RecallSearchCapabilities(result_type="message", guidance="Test search.")

    async def search_page(self, request: RecallSearchRequest) -> RecallSearchPage:
        self.requests.append(request)
        return RecallSearchPage((), "message", "test", "snapshot", self.has_more, 0)


async def _search_recorded(
    tmp_path: Path,
    arguments: dict[str, Any],
    *,
    timezone: str | None = None,
    has_more: bool = False,
) -> tuple[dict[str, Any], RecallSearchRequest]:
    backend = _RecordingBackend(has_more=has_more)
    data = success(
        await search(
            tmp_path, arguments, backend, sessions=ChatSessionManager(tmp_path), timezone=timezone
        )
    )
    assert len(backend.requests) == 1
    return data, backend.requests[0]


@pytest.mark.parametrize(
    ("limit", "expected"), [(3, 3), ("5", 5), (5.0, 5), (10, 10), (None, 10)], ids=str
)
async def test_limit_up_to_ten_sets_the_hit_count(
    tmp_path: Path, limit: object, expected: int
) -> None:
    data, request = await _search_recorded(tmp_path, {"query": "needle", "limit": limit})

    assert request.limit == expected
    assert "limit is at most" not in data["guidance"]


async def test_limit_above_ten_is_capped_with_a_note(tmp_path: Path) -> None:
    data, request = await _search_recorded(tmp_path, {"query": "needle", "max_results": 50})

    assert request.limit == 10
    assert data["guidance"].startswith(
        "limit is at most 10; this search returned up to 10 matches."
    )


@pytest.mark.parametrize(
    ("period", "since", "until", "stated"),
    [
        (
            "2026-07-01T09:00/2026-07-02",
            datetime(2026, 7, 1, 7, 0, tzinfo=UTC),
            datetime(2026, 7, 2, 21, 59, 59, 999999, tzinfo=UTC),
            "2026-07-01T09:00:00+02:00/2026-07-02T23:59:59.999999+02:00 (Europe/Berlin)",
        ),
        (
            "2026-01-15",
            datetime(2026, 1, 14, 23, 0, tzinfo=UTC),
            datetime(2026, 1, 15, 22, 59, 59, 999999, tzinfo=UTC),
            "2026-01-15T00:00:00+01:00/2026-01-15T23:59:59.999999+01:00 (Europe/Berlin)",
        ),
        (
            "2026-02",
            datetime(2026, 1, 31, 23, 0, tzinfo=UTC),
            datetime(2026, 2, 28, 22, 59, 59, 999999, tzinfo=UTC),
            "2026-02-01T00:00:00+01:00/2026-02-28T23:59:59.999999+01:00 (Europe/Berlin)",
        ),
        (
            "20260329",
            datetime(2026, 3, 28, 23, 0, tzinfo=UTC),
            datetime(2026, 3, 29, 21, 59, 59, 999999, tzinfo=UTC),
            "2026-03-29T00:00:00+01:00/2026-03-29T23:59:59.999999+02:00 (Europe/Berlin)",
        ),
        (
            "2026-10-25T02:25:00.001+02:00/2026-10-25T02:25+01:00",
            datetime(2026, 10, 25, 0, 25, 0, 1000, tzinfo=UTC),
            datetime(2026, 10, 25, 1, 25, tzinfo=UTC),
            "2026-10-25T02:25:00.001000+02:00/2026-10-25T02:25:00+01:00",
        ),
        (
            "2026-07-05/",
            datetime(2026, 7, 4, 22, 0, tzinfo=UTC),
            None,
            "2026-07-05T00:00:00+02:00/ (Europe/Berlin)",
        ),
        (
            "2026-07-01T09:00Z/2026-07-01T10:00+05:00",
            datetime(2026, 7, 1, 5, 0, tzinfo=UTC),
            datetime(2026, 7, 1, 9, 0, tzinfo=UTC),
            "2026-07-01T10:00:00+05:00/2026-07-01T09:00:00+00:00",
        ),
    ],
)
async def test_period_without_offset_reads_the_settings_timezone_and_is_stated(
    tmp_path: Path, period: str, since: datetime, until: datetime | None, stated: str
) -> None:
    data, request = await _search_recorded(
        tmp_path, {"query": "needle", "period": period}, timezone="Europe/Berlin"
    )

    assert (request.since, request.until) == (since, until)
    assert data["period"] == stated


async def test_period_without_a_timezone_setting_reads_utc(tmp_path: Path) -> None:
    data, request = await _search_recorded(tmp_path, {"query": "needle", "period": "2026-07-01"})

    assert request.since == datetime(2026, 7, 1, tzinfo=UTC)
    assert data["period"] == "2026-07-01T00:00:00+00:00/2026-07-01T23:59:59.999999+00:00 (UTC)"

    # A start expressed both in UTC and in local time is one range.
    _, local = await _search_recorded(
        tmp_path,
        {"query": "needle", "period": "2026-07-01T02:00/", "since": "2026-07-01T00:00Z"},
        timezone="Europe/Berlin",
    )
    assert local.since == request.since


@pytest.mark.parametrize(
    ("endpoint", "zone"),
    [
        ("2026-03-29T02:25", "Europe/Berlin"),
        ("2026-10-25T02:25", "Europe/Berlin"),
        ("2011-12-30", "Pacific/Apia"),
        ("1994-12-31", "Pacific/Kiritimati"),
        ("2026-07-01T10:00+05:30:60", "UTC"),
    ],
)
async def test_period_refuses_invalid_or_ambiguous_endpoints_before_search(
    tmp_path: Path, endpoint: str, zone: str
) -> None:
    backend = _RecordingBackend()
    result = await search(
        tmp_path,
        {"query": "needle", "period": f"{endpoint}/"},
        backend,
        sessions=ChatSessionManager(tmp_path),
        timezone=zone,
    )
    assert result["error"]["code"] == "invalid_arguments"
    assert endpoint in result["error"]["message"]
    assert not backend.requests


async def test_search_without_period_states_none(tmp_path: Path) -> None:
    data, request = await _search_recorded(tmp_path, {"query": "needle"}, timezone="Europe/Berlin")

    assert (request.since, request.until) == (None, None)
    assert "period" not in data


@pytest.mark.parametrize(
    "value,valid_timestamp",
    [
        ("2026-07-01T09:00", True),
        ("letzte Woche", False),
        ("2026", False),
        ("2026-07-01..2026-07-31", False),
    ],
)
async def test_single_timestamp_period_names_the_open_range_call(
    tmp_path: Path, value: str, valid_timestamp: bool
) -> None:
    result = await search(
        tmp_path,
        {"query": "needle", "period": value},
        _RecordingBackend(),
        sessions=ChatSessionManager(tmp_path),
    )

    assert result["ok"] is False
    message = result["error"]["message"]
    assert value in message
    assert (f'"{value}/"' in message) is valid_timestamp
