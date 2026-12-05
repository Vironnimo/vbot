"""The update_plan Tool through production dispatch."""

import json
from typing import Any

import pytest

from core.providers.adapter import tool_result_text
from core.sessions import SessionAddress
from core.tools.tools import ToolRegistry
from core.tools.update_plan import (
    PLAN_META_KEY,
    PlanStep,
    SessionPlans,
    plan_steps,
    register_update_plan_tool,
)
from tests.core.tools.tools_test_support import dispatch_as_executor, make_context

pytestmark = pytest.mark.asyncio


async def _call(arguments: Any) -> tuple[bool, str, ToolRegistry]:
    registry = ToolRegistry()
    register_update_plan_tool(registry)
    result = await dispatch_as_executor(registry, make_context("update_plan"), arguments)
    return bool(result["ok"]), str(tool_result_text(json.dumps(result))), registry


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {
                "plan": [
                    {"step": "Read the code", "status": "completed"},
                    {"step": "Fix the bug", "status": "in_progress"},
                    {"step": "Run the tests", "status": "pending"},
                ]
            },
            "Plan updated: 1 of 3 steps completed.",
        ),
        # The Claude Code TodoWrite dialect.
        (
            {
                "todos": [
                    {"content": "Read the code", "status": "done", "activeForm": "Reading"},
                    {"content": "Fix the bug", "status": "in-progress"},
                    "Run the tests",
                ]
            },
            "Plan updated: 1 of 3 steps completed.",
        ),
        ({"plan": [{"step": "Ship", "status": "completed"}]}, "Plan updated: all steps completed."),
        # Gemini CLI's cancelled status leaves the step out instead of keeping it open.
        (
            {
                "plan": [
                    {"step": "Ship", "status": "pending"},
                    {"step": "Demo", "status": "cancelled"},
                ]
            },
            'Plan updated: 0 of 1 steps completed. Left out as cancelled: "Demo".',
        ),
        # A merge that changes nothing about replacing the plan is accepted.
        ({"plan": [{"step": "Ship", "status": "pending"}], "merge": False}, "0 of 1 steps"),
        ({"plan": []}, "Plan cleared."),
        (
            {"plan": [{"step": "Ship", "status": "pending"}], "explanation": "Starting"},
            "explanation has no effect",
        ),
    ],
)
async def test_update_plan_reports_progress(arguments: Any, expected: str) -> None:
    ok, text, _ = await _call(arguments)

    assert ok and expected in text


class _Sessions:
    """The metadata part of ``ChatSessionManager`` for one Session."""

    def __init__(self) -> None:
        self.metadata: dict[str, Any] = {}

    async def run_async(self, function: Any, *args: Any) -> Any:
        return function(*args)

    def mutate_metadata(self, _address: SessionAddress, mutation: Any) -> dict[str, Any]:
        mutation(self.metadata)
        return self.metadata

    async def metadata_value_async(self, _address: SessionAddress, key: str) -> Any:
        return self.metadata.get(key)


async def test_each_call_stores_the_plan_until_it_is_cleared_or_closed() -> None:
    sessions = _Sessions()
    plans = SessionPlans(sessions)  # type: ignore[arg-type]
    changed: list[SessionAddress] = []
    plans.add_changed_callback(changed.append)
    registry = ToolRegistry()
    register_update_plan_tool(registry, plans=plans)
    address = SessionAddress(None, "agent-1", "session-1")

    async def call(call_id: str, plan: list[Any]) -> None:
        context = make_context("update_plan", tool_call_id=call_id)
        await dispatch_as_executor(registry, context, {"plan": plan})

    await call("call_1", [{"step": "Fix the bug", "status": "in_progress"}])
    first = await plans.get(address)
    assert sessions.metadata[PLAN_META_KEY] == {
        "run_id": "run-1",
        "tool_call_id": "call_1",
        "steps": [{"step": "Fix the bug", "status": "in_progress"}],
    }
    await call("call_2", [{"step": "Fix the bug", "status": "completed"}])
    assert first is not None
    # Closing a plan a later call replaced keeps the later one.
    await plans.close(address, first)
    second = await plans.get(address)
    assert second is not None and second.tool_call_id == "call_2"
    await plans.close(address, second)
    assert await plans.get(address) is None
    await call("call_3", [{"step": "Ship", "status": "pending"}])
    await call("call_4", [])
    assert PLAN_META_KEY not in sessions.metadata
    assert changed == [address] * 5


async def test_dialects_set_the_same_plan() -> None:
    expected = [
        PlanStep("Read the code", "completed"),
        PlanStep("Fix the bug", "in_progress"),
        PlanStep("Run the tests", "pending"),
    ]
    todo_write = {
        "todos": [
            {"content": "Read the code", "status": "done"},
            {"content": "Fix the bug", "status": "In Progress"},
            {"content": "Run the tests", "status": "todo"},
        ]
    }
    as_text = json.dumps(
        {"plan": json.dumps([{"step": s.step, "status": s.status} for s in expected])}
    )

    assert plan_steps(todo_write) == expected
    assert plan_steps(as_text) == expected


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {"plan": [{"step": "Read", "status": "pending"}, {"step": "Fix", "status": "blocked"}]},
            ["Step 2", "'blocked'", "pending, in_progress, completed"],
        ),
        ({"plan": [{"step": "Read", "status": "pending"}, {"status": "pending"}]}, ["Step 2"]),
        # Cursor's merge would replace the plan with a partial list.
        ({"todos": [{"content": "Fix", "status": "completed"}], "merge": True}, ["merge"]),
        ({"plan": '  [{"step":"Read"}, {"step":"Fix"'}, ["plan", "list of objects"]),
        ({"steps": '{"step":'}, ["plan", "list of objects"]),
        ({"plan": " \r\n "}, ["[]"]),
    ],
    ids=[
        "unknown-status",
        "step-without-text",
        "merge",
        "cut-off-array",
        "cut-off-object",
        "blank",
    ],
)
async def test_unclear_plans_are_refused_before_any_change(
    arguments: Any, expected: list[str]
) -> None:
    ok, text, _ = await _call(arguments)

    assert not ok
    assert text.count("Nothing was changed") == 1
    assert all(part in text for part in expected)
    assert plan_steps(arguments) is None


@pytest.mark.parametrize(
    ("arguments", "steps", "read_as_lines"),
    [
        (
            {"plan": '[{"step":"Read",status":"completed"},{"step":"Fix","status":"in_progress"}]'},
            [PlanStep("Read", "completed"), PlanStep("Fix", "in_progress")],
            False,
        ),
        ({"plan": '{"content":"Ship","status":null}'}, [PlanStep("Ship", "pending")], False),
        (
            {"name": "plan", "value": '  Read \r\n\n {"step":"Ship","status":"completed"} '},
            [
                PlanStep("Read", "pending"),
                PlanStep('{"step":"Ship","status":"completed"}', "pending"),
            ],
            True,
        ),
        (
            {"plan": ["[QA] Read\nthen review"]},
            [PlanStep("[QA] Read\nthen review", "pending")],
            False,
        ),
    ],
    ids=["repaired-json-list", "json-step", "plain-lines", "explicit-list-item"],
)
async def test_display_shows_each_step_with_its_status(
    arguments: Any, steps: list[PlanStep], read_as_lines: bool
) -> None:
    ok, text, registry = await _call(arguments)
    assert ok
    assert ("one per line" in text) == read_as_lines
    assert plan_steps(arguments) == steps
    display = registry.get("update_plan").display
    assert display is not None

    payload = display.to_payload(arguments)

    assert payload["summary"] == f"{sum(s.status == 'completed' for s in steps)}/{len(steps)} done"
    assert payload["details"] == [
        {"type": "plan", "steps": [{"step": s.step, "status": s.status} for s in steps]}
    ]
