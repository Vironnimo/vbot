"""Android Tools at the boundary between Agent calls and native Computer operations."""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import pytest

from core.computers import ComputerError, ComputerRegistry
from core.tools.phone import register_phone_tools
from core.tools.tools import JsonObject, ToolDefinitionProfileContext, ToolRegistry
from tests.core.tools.scheduling_tool_support import clock_at
from tests.core.tools.tools_test_support import dispatch_as_executor, make_context

pytestmark = pytest.mark.asyncio


@pytest.fixture
def computers() -> Mock:
    registry = Mock(spec=ComputerRegistry)
    registry.phone_ready.return_value = True
    registry.has_phone_grant.return_value = True
    registry.call_phone = AsyncMock()
    return registry


@pytest.fixture
def tools(computers: Mock) -> ToolRegistry:
    registry = ToolRegistry()
    register_phone_tools(registry, computers, lambda: "Europe/Berlin")
    return registry


async def test_phone_offer_is_scoped_to_agent_project_and_live_capability(
    tools: ToolRegistry, computers: Mock
) -> None:
    computers.has_phone_grant.side_effect = lambda agent, project, capability: (
        agent == "agent-1" and project is None and capability != "extension:android:contacts"
    )
    computers.phone_ready.side_effect = lambda cap: cap != "extension:android:calendar"

    async def offered(agent_id: str, project: str | None = None) -> list[str]:
        entries = await tools.provider_definitions_async(
            profile_context=ToolDefinitionProfileContext(agent_id, project)
        )
        return [entry["name"] for entry in entries]

    assert await offered("agent-1") == ["phone_files"]
    assert await offered("agent-2") == []
    assert await offered("agent-1", "project") == []
    # A previous offer is no authority to make a later call.
    computers.call_phone.side_effect = ComputerError("phone_not_allowed", "revoked")
    context = make_context("phone_files")
    denied = await dispatch_as_executor(tools, context, {"action": "list"})
    assert denied["error"]["code"] == "phone_not_allowed"
    computers.call_phone.assert_awaited_once_with(
        context, None, "extension:android:files", "list", {"path": "", "offset": 0}
    )


async def test_files_round_trip_relative_names_and_exact_text(
    tools: ToolRegistry, computers: Mock
) -> None:
    path = "Notes/a.txt"
    original = " a  \r\n"
    computers.call_phone.side_effect = [
        {"files": [{"name": "a.txt", "directory": False}], "next_offset": 50},
        {"content": original},
        {"created": True},
        {"edited": True},
    ]
    ctx = make_context("phone_files")
    page = await dispatch_as_executor(tools, ctx, {"action": "list", "path": "Notes"})
    assert "a.txt" in page["data"]["content"] and "50" in page["data"]["content"]
    read = await dispatch_as_executor(tools, ctx, {"action": "read", "path": path})
    assert read["data"]["content"].endswith(original)
    create = await dispatch_as_executor(
        tools, ctx, {"action": "create", "phone": "Pixel", "filePath": path, "text": original}
    )
    assert create["ok"]
    computers.call_phone.assert_awaited_with(
        ctx, "Pixel", "extension:android:files", "create", {"path": path, "content": original}
    )
    edit = await dispatch_as_executor(
        tools, ctx, {"action": "edit", "path": path, "old_text": original, "new_string": ""}
    )
    assert edit["ok"]
    computers.call_phone.assert_awaited_with(
        ctx,
        None,
        "extension:android:files",
        "edit",
        {"path": path, "old_string": original, "new_string": ""},
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "delete", "path": "x"},
        {"action": "create", "path": "../x", "content": "text"},
        {"action": "create", "path": "x", "file_path": "y", "content": "text"},
        {"action": "create", "path": "x", "content": "text", "dryRun": True},
        {"action": "edit", "path": "x", "old_string": "old"},
    ],
)
async def test_files_refuse_unsafe_effects_before_network(
    tools: ToolRegistry, computers: Mock, arguments: JsonObject
) -> None:
    result = await dispatch_as_executor(tools, make_context("phone_files"), arguments)
    assert result["error"]["code"] == "invalid_arguments"
    computers.call_phone.assert_not_awaited()


@pytest.mark.parametrize("programmatic", [False, True])
@pytest.mark.parametrize(
    ("name", "arguments", "reply"),
    [
        ("phone_contacts", {"query": "Eva"}, {"contacts": {}}),
        (
            "phone_contacts",
            {"query": "Eva"},
            {"contacts": [{"name": "Eva", "phones": "123", "emails": []}]},
        ),
        ("phone_files", {"action": "list"}, {"files": [{"name": "a", "directory": "false"}]}),
        (
            "phone_calendar",
            {"when": "2026-03-29"},
            {"events": [{"start": 0, "end": 1, "all_day": "false", "title": ""}]},
        ),
    ],
)
async def test_malformed_pages_are_not_data_or_empty_matches(
    tools: ToolRegistry,
    computers: Mock,
    programmatic: bool,
    name: str,
    arguments: JsonObject,
    reply: JsonObject,
) -> None:
    computers.call_phone.return_value = reply
    result = await dispatch_as_executor(
        tools, make_context(name, programmatic=programmatic), arguments
    )
    assert result["error"]["code"] == "phone_invalid_result"
    assert result["data"] is None


async def test_unconfirmed_write_never_claims_success_or_replays(
    tools: ToolRegistry, computers: Mock
) -> None:
    computers.call_phone.return_value = {"created": False}
    result = await dispatch_as_executor(
        tools, make_context("phone_files"), {"action": "create", "path": "x", "content": ""}
    )
    assert result["error"]["code"] == "phone_invalid_result"
    computers.call_phone.assert_awaited_once()


async def test_calendar_uses_the_local_day_but_preserves_android_all_day_dates(
    tools: ToolRegistry, computers: Mock
) -> None:
    # March 29, 2026 in Berlin is 23 hours long.
    ctx = make_context("phone_calendar")
    computers.call_phone.return_value = {
        "events": [
            {"title": "All day", "start": 1774742400000, "end": 1774828800000, "all_day": True},
            {"title": "Timed", "start": 1774746000000, "end": 1774749600000, "all_day": False},
        ]
    }
    page = await dispatch_as_executor(tools, ctx, {"when": "2026-03-29"})
    computers.call_phone.assert_awaited_once_with(
        ctx,
        None,
        "extension:android:calendar",
        "list",
        {"start": 1774738800000, "end": 1774821600000, "zone": "Europe/Berlin", "offset": 0},
    )
    text = page["data"]["content"]
    assert "2026-03-30" not in text and "2026-03-29T03:00:00+02:00" in text


@pytest.mark.parametrize(
    "arguments",
    [
        {"when": "2026-03-01..2026-04-01"},
        {"when": "2026-03-01T12:00..2026-04-01T12:00"},  # 32 local dates in 743 hours
        {"when": "2026-03-01T12:00..2026-03-01T12:00:00.0001"},
        {"when": "2026-01-01T00:00Z..2026-01-02T00:00Z[Unknown/Zone]", "offset": 50},
    ],
)
async def test_calendar_refuses_invalid_native_windows(
    tools: ToolRegistry, computers: Mock, arguments: JsonObject
) -> None:
    rejected = await dispatch_as_executor(tools, make_context("phone_calendar"), arguments)
    assert rejected["error"]["code"] == "invalid_arguments"
    computers.call_phone.assert_not_awaited()


@pytest.mark.parametrize(
    ("zone", "month", "start", "end"),
    [
        ("Antarctica/Troll", "2026-10", 1790805600000, 1793491200000),
        ("America/St_Johns", "1988-10", 591672600000, 594358200000),
    ],
)
async def test_calendar_counts_local_dates_across_a_two_hour_fall_back(
    computers: Mock, zone: str, month: str, start: int, end: int
) -> None:
    tools = ToolRegistry()
    register_phone_tools(tools, computers, lambda: zone)
    computers.call_phone.return_value = {"events": []}
    ctx = make_context("phone_calendar")
    page = await dispatch_as_executor(tools, ctx, {"when": month})
    assert page["ok"]
    computers.call_phone.assert_awaited_once_with(
        ctx,
        None,
        "extension:android:calendar",
        "list",
        {"start": start, "end": end, "zone": zone, "offset": 0},
    )


@pytest.mark.parametrize(
    ("when", "later_zone"),
    [("today", "Europe/Berlin"), ("this week", "UTC"), ("this month", "America/New_York")],
)
async def test_calendar_continuation_keeps_interval_zone_and_phone_across_midnight(
    computers: Mock, monkeypatch: pytest.MonkeyPatch, when: str, later_zone: str
) -> None:
    zone = "Europe/Berlin"
    tools = ToolRegistry()
    register_phone_tools(tools, computers, lambda: zone)
    # Sunday, end of month and a DST transition in Berlin.
    before = datetime.fromisoformat("2030-03-31T23:59:58+02:00")
    after = datetime.fromisoformat("2030-04-01T00:00:01+02:00")
    monkeypatch.setattr("core.tools.phone.datetime", clock_at(before))
    computers.call_phone.return_value = {"events": [], "next_offset": 50}
    ctx = make_context("phone_calendar")
    arguments = {"when": when, "phone": "Pixel"}
    page = await dispatch_as_executor(tools, ctx, arguments)
    original = computers.call_phone.await_args.args[-1]
    text = page["data"]["content"]
    follow, _ = json.JSONDecoder().raw_decode(text, text.index("{"))
    python = await dispatch_as_executor(
        tools, make_context("phone_calendar", programmatic=True), arguments
    )
    assert python["data"]["next_call"] == follow
    monkeypatch.setattr("core.tools.phone.datetime", clock_at(after))
    zone = later_zone
    computers.call_phone.return_value = {"events": [], "next_offset": 100}
    second = await dispatch_as_executor(tools, ctx, follow)
    computers.call_phone.assert_awaited_with(
        ctx, "Pixel", "extension:android:calendar", "list", {**original, "offset": 50}
    )
    text = second["data"]["content"]
    follow, _ = json.JSONDecoder().raw_decode(text, text.index("{"))
    computers.call_phone.return_value = {"events": [], "next_call": {"phone": "Other"}}
    ctx = make_context("phone_calendar", programmatic=True)
    final = await dispatch_as_executor(tools, ctx, follow)
    assert final["data"] == {"events": []}
    computers.call_phone.assert_awaited_with(
        ctx, "Pixel", "extension:android:calendar", "list", {**original, "offset": 100}
    )
    await dispatch_as_executor(tools, ctx, arguments)
    assert computers.call_phone.await_args.args[-1]["start"] != original["start"]
    assert computers.call_phone.await_args.args[-1]["zone"] == later_zone


async def test_contact_search_by_name_returns_numbers_and_emails(
    tools: ToolRegistry, computers: Mock
) -> None:
    ctx = make_context("phone_contacts")
    contact = {"name": "Eva", "phones": ["+49555"], "emails": ["eva@example.test"]}
    computers.call_phone.return_value = {"contacts": [contact]}
    page = await dispatch_as_executor(tools, ctx, {"name": "Eva", "offset": "50"})
    computers.call_phone.assert_awaited_once_with(
        ctx, None, "extension:android:contacts", "search", {"query": "Eva", "offset": 50}
    )
    text = page["data"]["content"]
    assert all(value in text for value in ("Eva", "+49555", "eva@example.test"))
    result = await dispatch_as_executor(
        tools, make_context("phone_contacts", programmatic=True), {"query": "Eva"}
    )
    assert result["data"] == {"contacts": [contact]}
    computers.call_phone.return_value = {"contacts": []}
    empty = await dispatch_as_executor(tools, ctx, {"query": "No match"})
    assert empty["ok"]
    refused = await dispatch_as_executor(tools, ctx, {"query": "  "})
    assert refused["error"]["code"] == "invalid_arguments"
    assert computers.call_phone.await_count == 3
