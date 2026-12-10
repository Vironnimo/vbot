"""The soft compaction image rule keeps the user's images and the last Run's newest ones."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from core.chat import ChatMessage
from core.chat._request_images import RequestImageBudget
from core.chat._soft_compaction import cache_state, plan_edits
from core.providers._tool_calls import TOOL_RESULT_CONTENT_BLOCKS_FIELD


def _image(name: str) -> dict[str, Any]:
    return {"type": "media", "media_type": "image/png", "base64": "AAAA" + name}


def _run(
    run_id: str, user_images: int, tool_images: int, *, ended: datetime
) -> tuple[list[ChatMessage], list[dict[str, Any]]]:
    """One finished Run: its stored messages and their request form."""
    user = ChatMessage.user(f"Look at {run_id}.")
    stored: list[ChatMessage] = [user]
    request: list[dict[str, Any]] = [
        {
            "role": "user",
            "id": user.id,
            "content": [_image(f"{run_id}-u{index}") for index in range(user_images)],
        }
    ]
    for index in range(tool_images):
        result = ChatMessage.tool(tool_call_id=f"{run_id}-call{index}", name="read", content="")
        stored.append(result)
        request.append(
            {
                "role": "tool",
                "tool_call_id": result.tool_call_id,
                TOOL_RESULT_CONTENT_BLOCKS_FIELD: [_image(f"{run_id}-t{index}")],
            }
        )
    stored.append(
        ChatMessage.assistant(
            model="p/m", content="Seen.", usage={"input_tokens": 9_000}, timestamp=ended
        )
    )
    stored.append(
        ChatMessage.run_summary(run_id=run_id, status="completed", timing={}, iteration_count=1)
    )
    return stored, request


def _kept(request: list[dict[str, Any]], budget: RequestImageBudget) -> list[str]:
    return [
        block["base64"][4:]
        for message in budget.project(request)
        for block in message.get("content") or message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD) or []
        if isinstance(block, dict) and block.get("type") == "media"
    ]


@pytest.mark.parametrize(
    ("last_run_tool_images", "kept_tool_images"),
    [(3, ["last-t0", "last-t1", "last-t2"]), (12, [f"last-t{index}" for index in range(2, 12)])],
    ids=["under-the-limit", "over-the-limit"],
)
def test_last_run_images_rule_keeps_user_images_and_the_last_runs_newest(
    last_run_tool_images: int, kept_tool_images: list[str]
) -> None:
    ended = datetime.now(UTC) - timedelta(days=2)
    older, older_request = _run("older", 1, 2, ended=ended - timedelta(hours=1))
    last, last_request = _run("last", 1, last_run_tool_images, ended=ended)
    request = [*older_request, *last_request]
    budget = RequestImageBudget()
    budget.record_delivered(request)
    state = cache_state(
        [*older, *last, ChatMessage.user("Go on.")],
        provider_id="p",
        public_model="p/m",
        retention_seconds=lambda: 3_600,
    )
    assert state.facts is not None and state.facts.reason == "cache_cold"

    for edit in plan_edits(request, budget, state.facts):
        budget.retire(list(edit.keys))

    # The user's images stay wherever they are; older Tool images go.
    assert _kept(request, budget) == ["older-u0", "last-u0", *kept_tool_images]
