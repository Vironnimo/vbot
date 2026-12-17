"""Cold-cache cleanup respects image provenance, delivery and encoded size."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from core.attachments.images import PixelExactImageData
from core.chat import ChatMessage
from core.chat._request_images import RequestImageBudget
from core.chat._soft_compaction import (
    RecentImagesRule,
    SoftCompactionFacts,
    apply_edits,
    cache_state,
    plan_edits,
)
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


def test_small_tool_images_survive_text_only_runs_and_cache_expiry() -> None:
    ended = datetime.now(UTC) - timedelta(days=2)
    older, request = _run("older", 1, 16, ended=ended - timedelta(hours=1))
    last, text_only = _run("last", 0, 0, ended=ended)
    budget = RequestImageBudget()
    budget.record_delivered(request)
    state = cache_state(
        [*older, *last, ChatMessage.user("Go on.")],
        provider_id="p",
        public_model="p/m",
        model_reference="p/m::key",
        retention_seconds=lambda: 3_600,
    )
    assert state.facts is not None and state.facts.reason == "cache_cold"
    assert not plan_edits([*request, *text_only], budget, state.facts)


def test_soft_compaction_uses_the_resolved_route_when_known() -> None:
    ended = datetime(2026, 1, 1, tzinfo=UTC)
    previous = ChatMessage.assistant(
        model="p/m",
        content="Done.",
        reasoning="Work",
        reasoning_scope="p/m::key",
        timestamp=ended,
        usage={"input_tokens": 9_000},
    )

    def after_pause(public: str, resolved: str, *intervening: ChatMessage, pause: int = 600):
        return cache_state(
            [previous, *intervening],
            provider_id="p",
            public_model=public,
            model_reference=resolved,
            retention_seconds=lambda: 3_600,
            now=lambda: ended.timestamp() + pause,
        )

    same = after_pause("p/m::key", "p/m::key")
    assert same.facts is None and same.probe is not None
    changed = after_pause("p/m", "p/m::key:other")
    assert changed.facts is not None and changed.facts.reason == "route_changed"
    assert changed.probe is None

    # A short fallback cannot evict this route's cache or supply a probe for it.
    other = ChatMessage.assistant(
        model="p/text",
        content="Fallback.",
        timestamp=ended + timedelta(minutes=5),
        usage={"input_tokens": 2_000},
    )
    returned = after_pause("p/m", "p/m::key", other)
    assert returned.facts is None and returned.probe is None
    assert after_pause("p/m", "p/m::key", other, pause=3_601) == changed
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="Earlier work.", projection=[ChatMessage.user("Tail.")], compacted_token_count=1
    )
    fresh = after_pause("p/m", "p/m::key", checkpoint, other)
    assert fresh == changed

    # A second scheduled Run has a cold cache of its own. Its retention says
    # nothing about the primary Model, whose last request was only 16 min ago.
    def scheduled(*messages: ChatMessage):
        return cache_state(
            messages,
            provider_id="p",
            public_model="p/text",
            model_reference="p/text::key",
            retention_seconds=lambda: 600,
            temporary_route=True,
            now=lambda: ended.timestamp() + 960,
        )

    assert scheduled(previous, other).facts is None
    own = scheduled(previous, checkpoint, other)
    assert own.facts is not None and own.facts.reason == "cache_cold"


def test_cache_probe_requires_the_final_requests_measured_input() -> None:
    ended = datetime(2026, 1, 1, tzinfo=UTC)
    for estimated_field in ("input_tokens", "output_tokens"):
        previous = ChatMessage.assistant(
            model="p/m",
            content="Done.",
            timestamp=ended,
            usage={
                "input_tokens": 15_000,
                "last_request_usage": {
                    "input_tokens": 9_000,
                    "output_tokens": 2,
                    f"{estimated_field}_estimated": True,
                    "estimated": True,
                },
            },
        )
        state = cache_state(
            [previous],
            provider_id="p",
            public_model="p/m",
            model_reference="p/m::key",
            retention_seconds=lambda: 600,
            now=lambda: ended.timestamp() + 1_200,
        )
        assert state.facts is not None and state.facts.reason == "cache_cold"
        if estimated_field == "input_tokens":
            assert state.probe is None
        else:
            assert state.probe is not None and state.probe.prefix_tokens == 9_000


def test_soft_compaction_keeps_latest_distinct_screens_user_and_unseen_images() -> None:
    _, request = _run("test", 1, 9, ended=datetime.now(UTC))
    field = TOOL_RESULT_CONTENT_BLOCKS_FIELD
    for message in request[1:6]:
        message["name"] = "computer"
    # The first Computer Use result points back to an unchanged Quick Chat capture.
    request[0]["content"].append({"type": "text", "text": "shot_0"})
    request[1]["content"] = "shot_1"
    for index, parts in enumerate((request[0]["content"], request[1][field])):
        parts[0]["base64"] = PixelExactImageData(
            "AAAAtest-u0", screenshot_target="a" * 64, screenshot_id=f"shot_{index}"
        )
    request[5][field] = request[2][field]  # same pixels after a different screen
    # The next two images are a single comparison. It cannot fit beside the
    # most recent delivered image. The final image has never been delivered.
    calls = [{"id": message["tool_call_id"], "name": "read"} for message in request[6:8]]
    request.insert(6, {"role": "assistant", "tool_calls": calls})
    budget = RequestImageBudget()
    budget.record_delivered(request[:-1])
    limit = 2 * len(request[-2][field][0]["base64"])
    edits = plan_edits(
        request, budget, SoftCompactionFacts("route_changed"), [RecentImagesRule(tool_bytes=limit)]
    )
    assert apply_edits(edits, budget)
    assert _kept(request, budget) == [
        "test-u0",
        "test-t2",
        "test-t3",
        "test-t1",
        "test-t7",
        "test-t8",
    ]


def test_oversized_tool_batch_keeps_the_newest_images_that_fit() -> None:
    _, request = _run("test", 0, 1, ended=datetime.now(UTC))
    request[-1][TOOL_RESULT_CONTENT_BLOCKS_FIELD] = [_image("0000"), _image("1111"), _image("2222")]
    budget = RequestImageBudget()
    budget.record_delivered(request)
    edits = plan_edits(
        request, budget, SoftCompactionFacts("cache_cold"), [RecentImagesRule(tool_bytes=16)]
    )
    assert apply_edits(edits, budget)
    assert _kept(request, budget) == ["1111", "2222"]


def test_computer_batch_zooms_do_not_displace_or_age_like_screen_states() -> None:
    _, request = _run("test", 0, 1, ended=datetime.now(UTC))
    result = request[-1]
    result["content"] = "shot_2"
    result[TOOL_RESULT_CONTENT_BLOCKS_FIELD] = [
        _image("zoom"),
        {
            **_image("full"),
            "base64": PixelExactImageData(
                "AAAAfull", screenshot_target="a" * 64, screenshot_id="shot_2"
            ),
        },
    ]
    request.insert(
        1,
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": result["tool_call_id"],
                    "name": "computer_batch",
                    "arguments": {"actions": [{"action": "zoom"}, {"action": "left_click"}]},
                }
            ],
        },
    )
    budget = RequestImageBudget()
    budget.record_delivered(request)
    edits = plan_edits(
        request, budget, SoftCompactionFacts("cache_cold"), [RecentImagesRule(screenshots=0)]
    )
    assert apply_edits(edits, budget)
    assert (
        result[TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]
        == budget.project(request)[-1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][0]
    )
    assert budget.project(request)[-1][TOOL_RESULT_CONTENT_BLOCKS_FIELD][1]["type"] == "text"
