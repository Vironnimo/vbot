"""The update_plan Tool through production dispatch."""

import json
from typing import Any

import pytest

from core.providers.adapter import tool_result_text
from core.tools.tools import ToolRegistry
from core.tools.update_plan import PlanStep, plan_steps, register_update_plan_tool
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
        ({"plan": [{"step": "Ship", "status": "completed"}]}, "Plan updated: all 1 steps"),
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


async def test_unknown_status_is_refused_with_the_choices() -> None:
    ok, text, _ = await _call(
        {"plan": [{"step": "Read", "status": "pending"}, {"step": "Fix", "status": "blocked"}]}
    )

    assert not ok
    assert "Nothing was changed" in text
    assert "Step 2" in text and "'blocked'" in text
    assert "pending, in_progress, completed" in text
    assert plan_steps({"plan": [{"step": "Fix", "status": "blocked"}]}) is None


async def test_display_shows_each_step_with_its_status() -> None:
    arguments = {
        "plan": [
            {"step": "Read the code", "status": "completed"},
            {"step": "Fix the bug", "status": "in_progress"},
            {"step": "Run the tests", "status": "pending"},
        ]
    }
    _, _, registry = await _call(arguments)
    display = registry.get("update_plan").display
    assert display is not None

    payload = display.to_payload(arguments)

    assert payload["summary"] == "1/3 done"
    assert payload["details"][0]["text"] == (
        "[x] Read the code\n[>] Fix the bug\n[ ] Run the tests"
    )
