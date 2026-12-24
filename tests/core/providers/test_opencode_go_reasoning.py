"""OpenCode Go Adapter: per-Model Reasoning controls and Reasoning replay on each wire."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx

from core.models.models import ReasoningCapabilities
from core.providers.reasoning import (
    REASONING_REPLAY_FIDELITY_META_ONLY,
    REASONING_REPLAY_FIDELITY_META_PREFERRED,
    REASONING_REPLAY_FIDELITY_READABLE_ONLY,
    REASONING_REPLAY_FULL_HISTORY,
)

from .opencode_go_test_support import (
    CHAT_MODEL,
    CHAT_URL,
    GEMINI_MODEL,
    MESSAGES_MODEL,
    MESSAGES_URL,
    RESPONSES_MODEL,
    RESPONSES_URL,
    bundled_go,
    go_adapter,
    go_model,
    go_request,
    success_response,
)


def _sent_payload(route: respx.Route) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(route.calls.last.request.content)
    return payload


# ---------------------------------------------------------------------------
# Reasoning controls
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model_id", "effort", "thinking", "wire_effort", "intent"),
    [
        # The older DeepSeek alias retains its Chat Completions toggle.
        ("deepseek-flash", "high", {"type": "enabled"}, "high", ("effort", "high")),
        ("deepseek-flash", "none", {"type": "disabled"}, None, ("off", None)),
        # Future versions inherit the current family behavior without catalog facts.
        ("deepseek-v99-flash-free", None, {"type": "enabled"}, None, ("on", None)),
        ("deepseek-v99-flash-free", "none", {"type": "disabled"}, None, ("off", None)),
        ("deepseek-v99-flash-free", "medium", {"type": "enabled"}, "low", ("effort", "low")),
        # Existing older V4 Models keep their established effort-only controls.
        ("deepseek-v4-flash", None, None, None, ("default", None)),
        ("deepseek-v4-flash", "high", None, "high", ("effort", "high")),
        ("deepseek-v4-pro", "none", None, "none", ("off", "none")),
        ("hy4-flash", None, None, None, ("default", None)),
        ("hy4-flash", "none", None, "none", ("off", "none")),
        ("hy4-flash", "low", None, "high", ("effort", "high")),
        ("kimi-k99", "none", None, "none", ("off", "none")),
        ("kimi-k99", "max", None, "max", ("effort", "max")),
        ("kimi-k3", "none", None, "max", ("effort", "max")),
        ("kimi-k3.1-pro", "none", None, "none", ("off", "none")),
        ("kimi-k3.1-pro", "max", None, "max", ("effort", "max")),
        ("kimi-k3.2-flash", "none", None, "none", ("off", "none")),
        ("kimi-k3.2-flash", "medium", None, "low", ("effort", "low")),
        ("glm-99", "medium", None, "low", ("effort", "low")),
        ("glm-99", "max", None, "max", ("effort", "max")),
        ("glm-5.3", "none", None, "low", ("effort", "low")),
        ("glm-5.3-flash", "none", None, "low", ("effort", "low")),
        ("glm-5.4", "none", None, "low", ("effort", "low")),
        ("mimo-v99", "none", {"type": "disabled"}, None, ("off", None)),
        ("mimo-v99", "high", {"type": "enabled"}, None, ("on", None)),
        ("longcat-99", None, {"type": "enabled"}, None, ("on", None)),
        # MiMo V2.6: a binary toggle without an effort ladder.
        ("mimo-v2.6-flash", None, {"type": "enabled"}, None, ("on", None)),
        ("mimo-v2.6-flash", "none", {"type": "disabled"}, None, ("off", None)),
        ("mimo-v2.6-pro", "high", {"type": "enabled"}, None, ("on", None)),
        # LongCat 2.5 uses the same binary control and readable history carrier.
        ("longcat-2.5-preview-free", None, {"type": "enabled"}, None, ("on", None)),
        ("longcat-2.5-preview-free", "none", {"type": "disabled"}, None, ("off", None)),
        ("longcat-2.5-preview-free", "high", {"type": "enabled"}, None, ("on", None)),
        # Space Bunny and Step 5: mandatory Reasoning maps an off request to its cheapest rung.
        ("space-bunny", None, None, None, ("default", None)),
        ("space-bunny", "none", None, "low", ("effort", "low")),
        ("space-bunny", "high", None, "high", ("effort", "high")),
        ("minimax-m3.1-flash", None, None, None, ("default", None)),
        ("minimax-m3.1-flash", "none", None, "low", ("effort", "low")),
        ("minimax-m3.1-flash", "max", None, "max", ("effort", "max")),
        ("minimax-m4", "none", None, "low", ("effort", "low")),
        ("minimax-m4", None, None, None, ("default", None)),
        ("step-5-preview-free", "none", None, "low", ("effort", "low")),
        ("step-5-preview", "none", None, "low", ("effort", "low")),
        ("step-5", "none", None, "none", ("off", "none")),
        ("step-5", "max", None, "max", ("effort", "max")),
        ("beam-contributor", "none", None, "low", ("effort", "low")),
        ("beam-free", "none", None, "low", ("effort", "low")),
        ("iceman-contributor-free", "none", None, "low", ("effort", "low")),
        ("iceman-contributor-free", "xhigh", None, "xhigh", ("effort", "xhigh")),
    ],
)
@pytest.mark.asyncio
async def test_bundled_chat_models_render_their_reasoning_controls(
    model_id: str,
    effort: str | None,
    thinking: dict[str, str] | None,
    wire_effort: str | None,
    intent: tuple[str, str | None],
) -> None:
    adapter, _, _ = bundled_go()

    with respx.mock:
        route = respx.post("https://opencode.ai/inference/go/openai/v1/chat/completions").mock(
            return_value=success_response("chat", streaming=False)
        )
        await adapter.send(
            [{"role": "user", "content": "test"}], model_id=model_id, thinking_effort=effort
        )
    await adapter.aclose()

    payload = _sent_payload(route)
    assert payload["model"] == model_id
    assert payload.get("thinking") == thinking
    assert payload.get("reasoning_effort") == wire_effort
    description = adapter.describe_reasoning_render(model_id, effort)
    assert (description.kind, description.effort_level) == intent
    assert adapter.reasoning_replay_policy(model_id) == REASONING_REPLAY_FULL_HISTORY


@pytest.mark.parametrize(
    ("model_id", "effort", "thinking", "intent_kind"),
    [
        pytest.param(
            "kimi-k2.6", None, {"type": "enabled", "keep": "all"}, "on", id="toggle-keeps-history"
        ),
        pytest.param("kimi-k2.6", "none", {"type": "disabled"}, "off", id="toggle-off"),
        pytest.param(
            "kimi-k2.7-code", "none", {"type": "enabled"}, "on", id="always-enabled-ignores-off"
        ),
        # No control and no off rung: nothing reaches the wire.
        pytest.param(CHAT_MODEL, "none", None, "default", id="no-control-profile"),
    ],
)
@pytest.mark.asyncio
async def test_profile_thinking_controls_replace_the_effort_ladder(
    model_id: str, effort: str | None, thinking: dict[str, str] | None, intent_kind: str
) -> None:
    adapter = go_adapter()

    with respx.mock:
        route = respx.post(CHAT_URL).mock(return_value=success_response("chat", streaming=False))
        await adapter.send(
            [{"role": "user", "content": "Continue"}], model_id=model_id, thinking_effort=effort
        )

    payload = _sent_payload(route)
    assert payload.get("thinking") == thinking
    assert "reasoning_effort" not in payload
    description = adapter.describe_reasoning_render(model_id, effort)
    assert description.kind == intent_kind


@pytest.mark.parametrize(
    ("model_id", "effort", "reasoning"),
    [
        pytest.param(RESPONSES_MODEL, "none", {"effort": "none", "summary": "auto"}, id="off-rung"),
        ("deepseek-v4.1-flash", None, None),
        ("deepseek-v4.1-flash", "none", {"effort": "none", "summary": "auto"}),
        ("deepseek-v4.1-flash", "medium", {"effort": "low", "summary": "auto"}),
        ("deepseek-v4.1-flash", "max", {"effort": "max", "summary": "auto"}),
        pytest.param(
            "gpt-future", "none", {"effort": "none", "summary": "auto"}, id="future-gpt-off-rung"
        ),
        pytest.param(
            "gpt-future", "max", {"effort": "max", "summary": "auto"}, id="future-gpt-latest-ladder"
        ),
        pytest.param("muse-future", "none", None, id="no-off-rung-omits"),
        ("muse-spark-1.2-contributor", "none", {"effort": "minimal", "summary": "auto"}),
        ("muse-spark-1.3-contributor", "none", {"effort": "minimal", "summary": "auto"}),
        ("muse-ember-1.1-free", "none", {"effort": "minimal", "summary": "auto"}),
        pytest.param("grok-4.6", "none", {"effort": "low", "summary": "auto"}, id="minimum-rung"),
        pytest.param(
            "grok-future", "none", {"effort": "low", "summary": "auto"}, id="future-minimum-rung"
        ),
        pytest.param(
            "grok-future",
            "xhigh",
            {"effort": "xhigh", "summary": "auto"},
            id="future-latest-ladder",
        ),
    ],
)
@pytest.mark.asyncio
async def test_responses_wire_renders_the_selected_effort(
    model_id: str, effort: str | None, reasoning: dict[str, str] | None
) -> None:
    with respx.mock:
        route = respx.post(RESPONSES_URL).mock(
            return_value=success_response("responses", streaming=False)
        )
        await go_adapter().send(
            [{"role": "user", "content": "hello"}], model_id=model_id, thinking_effort=effort
        )

    assert _sent_payload(route).get("reasoning") == reasoning


@pytest.mark.parametrize("model_id", ["grok-future"])
@pytest.mark.asyncio
async def test_inferred_minimum_effort_follows_the_new_models_reported_ladder(
    model_id: str,
) -> None:
    model = go_model(model_id)
    model = replace(
        model,
        capabilities=replace(
            model.capabilities,
            reasoning=ReasoningCapabilities(
                supported=True, control="levels", levels=("medium", "high")
            ),
        ),
    )
    adapter = go_adapter(model_lookup=lambda _: model)
    wire = "responses" if model_id.startswith("grok-") else "chat"
    url = RESPONSES_URL if wire == "responses" else CHAT_URL

    with respx.mock:
        route = respx.post(url).mock(return_value=success_response(wire, streaming=False))
        await adapter.send(
            [{"role": "user", "content": "hello"}], model_id=model_id, thinking_effort="none"
        )
    await adapter.aclose()

    payload = _sent_payload(route)
    effort = payload["reasoning"]["effort"] if wire == "responses" else payload["reasoning_effort"]
    assert effort == "medium"


# ---------------------------------------------------------------------------
# Reasoning replay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model_id", "fidelity"),
    [
        pytest.param("kimi-k3", REASONING_REPLAY_FIDELITY_READABLE_ONLY, id="chat"),
        pytest.param("unprofiled-model", REASONING_REPLAY_FIDELITY_READABLE_ONLY, id="unknown"),
        pytest.param("iceman-contributor-free", REASONING_REPLAY_FIDELITY_META_ONLY, id="iceman"),
        pytest.param(MESSAGES_MODEL, REASONING_REPLAY_FIDELITY_META_ONLY, id="messages"),
        pytest.param(RESPONSES_MODEL, REASONING_REPLAY_FIDELITY_META_ONLY, id="responses"),
        ("deepseek-v4.1-flash", REASONING_REPLAY_FIDELITY_META_PREFERRED),
        pytest.param(GEMINI_MODEL, REASONING_REPLAY_FIDELITY_META_ONLY, id="gemini"),
    ],
)
def test_every_wire_replays_full_history_with_its_own_fidelity(
    model_id: str, fidelity: str
) -> None:
    adapter = go_adapter()

    assert adapter.reasoning_replay_policy(model_id) == REASONING_REPLAY_FULL_HISTORY
    assert adapter.reasoning_replay_fidelity(model_id) == fidelity
    assert adapter.supports_readable_reasoning_replay(model_id) is (
        fidelity != REASONING_REPLAY_FIDELITY_META_ONLY
    )


@pytest.mark.parametrize("model_id", ["deepseek-flash", "iceman-contributor-free"])
@pytest.mark.asyncio
async def test_chat_wire_replays_one_reasoning_class_for_every_assistant(model_id: str) -> None:
    reasoning = "EXACT old Reasoning: äöü\nline two\n"
    history: list[dict[str, Any]] = [{"role": "user", "content": "First"}]
    # A Tool Call without Reasoning still carries an empty reasoning_content:
    # DeepSeek's thinking mode rejects the request otherwise (Sessions, 2026-09).
    for text, calls in (
        (reasoning, False),
        ("second reasoning", False),
        (None, False),
        ("", False),
        ("tool reasoning", True),
        (None, True),
        ("", True),
    ):
        call = {"id": f"call_{len(history)}", "name": "read", "arguments": {"path": "a.txt"}}
        history += [
            {
                "role": "assistant",
                "content": None if calls else "Answer",
                "reasoning": text,
                "reasoning_meta": (
                    {"reasoning_details": [{"type": "reasoning.encrypted", "data": "opaque"}]}
                    if text and text != "second reasoning"
                    else None
                ),
                "tool_calls": [call] if calls else None,
            },
            {"role": "tool", "tool_call_id": call["id"], "content": "text"}
            if calls
            else {"role": "user", "content": "Next"},
        ]

    with respx.mock:
        route = respx.post(CHAT_URL).mock(return_value=success_response("chat", streaming=False))
        await go_adapter().send(history, model_id=model_id)

    assistants = [m for m in _sent_payload(route)["messages"] if m["role"] == "assistant"]
    if model_id == "iceman-contributor-free":
        assert all("reasoning_content" not in m for m in assistants)
        assert [m.get("reasoning_details") for m in assistants] == [
            [{"type": "reasoning.encrypted", "data": "opaque"}],
            None,
            None,
            None,
            [{"type": "reasoning.encrypted", "data": "opaque"}],
            None,
            None,
        ]
    else:
        assert [m.get("reasoning_content") for m in assistants] == [
            reasoning,
            "second reasoning",
            None,
            None,
            "tool reasoning",
            "",
            "",
        ]
        assert all("reasoning_details" not in m for m in assistants)
    assert all("reasoning" not in m for m in assistants)
    assert all("<reasoning_history>" not in (m.get("content") or "") for m in assistants)


@pytest.mark.parametrize(
    ("model_id", "reply_message", "reasoning_meta"),
    [
        pytest.param(
            "kimi-k3",
            {
                "role": "assistant",
                "content": "Answer",
                "reasoning": "Readable trace",
                "reasoning_details": [{"type": "reasoning.text", "text": "meta"}],
            },
            {"reasoning_details": [{"type": "reasoning.text", "text": "meta"}]},
            id="profiled-reasoning-carrier",
        ),
        pytest.param(
            "deepseek/deepseek-v4-flash",
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "Readable trace",
                "tool_calls": [
                    {
                        "id": "call_weather",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city":"Berlin"}'},
                    }
                ],
            },
            None,
            id="default-carrier-with-tool-call",
        ),
    ],
)
@pytest.mark.asyncio
async def test_chat_reasoning_round_trips_from_its_response_carrier_to_reasoning_content(
    model_id: str, reply_message: dict[str, Any], reasoning_meta: dict[str, Any] | None
) -> None:
    """Kimi K3 answers with ``reasoning``; every Chat Model replays ``reasoning_content``."""
    adapter = go_adapter()
    question = {"role": "user", "content": "Weather in Berlin?"}

    with respx.mock:
        route = respx.post(CHAT_URL).mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": reply_message, "finish_reason": "stop"}]}
            )
        )
        raw = await adapter.send([question], model_id=model_id)
        normalized = adapter.normalize_response(raw, model_id=model_id)
        follow_up: list[dict[str, Any]] = [question, normalized]
        if normalized.get("tool_calls"):
            follow_up.append(
                {"role": "tool", "tool_call_id": "call_weather", "content": '{"temp": 22}'}
            )
        await adapter.send(follow_up, model_id=model_id)

    assert normalized["reasoning"] == "Readable trace"
    assert normalized.get("reasoning_meta") == reasoning_meta
    assistant = next(m for m in _sent_payload(route)["messages"] if m["role"] == "assistant")
    assert assistant["reasoning_content"] == "Readable trace"
    assert "reasoning" not in assistant
    assert "reasoning_details" not in assistant


@pytest.mark.parametrize("streaming", [False, True], ids=["send", "stream"])
@pytest.mark.asyncio
async def test_messages_wire_replays_signed_thinking_for_every_assistant(streaming: bool) -> None:
    """Every earlier Assistant keeps its own signed block; none is synthesized for the others."""

    def assistant(call_id: str, signature: str | None) -> list[dict[str, Any]]:
        message: dict[str, Any] = {
            "role": "assistant",
            "content": f"Assistant {call_id}",
            "tool_calls": [{"id": call_id, "name": "probe", "arguments": {}}],
        }
        if signature is not None:
            block = {"type": "thinking", "thinking": f"{call_id} thinking", "signature": signature}
            message.update(reasoning=block["thinking"], reasoning_meta={"content_blocks": [block]})
        result = {
            "role": "tool",
            "tool_call_id": call_id,
            "name": "probe",
            "content": '{"ok":true}',
        }
        return [message, result]

    history = [
        {"role": "user", "content": "First"},
        *assistant("call_old", "sig-old"),
        *assistant("call_mid", "sig-mid"),
        *assistant("call_latest", None),
    ]

    with respx.mock:
        route = respx.post(MESSAGES_URL).mock(
            return_value=success_response("messages", streaming=streaming)
        )
        await go_request(go_adapter(), "minimax-m2.7", streaming=streaming, messages=history)

    assistants = [m for m in _sent_payload(route)["messages"] if m["role"] == "assistant"]
    thinking = [[b for b in m["content"] if b.get("type") == "thinking"] for m in assistants]
    assert thinking == [
        [{"type": "thinking", "thinking": "call_old thinking", "signature": "sig-old"}],
        [{"type": "thinking", "thinking": "call_mid thinking", "signature": "sig-mid"}],
        [],
    ]
    assert any(block.get("type") == "tool_use" for block in assistants[-1]["content"])
