"""Stateless Responses request codec: payload fields, conversation replay, and estimates."""

from __future__ import annotations

import base64
import io
import wave
from copy import deepcopy
from typing import Any

import pytest

import core.providers._responses_wire as wire
from core.providers._responses_profile import ProfileResponsesPolicy
from core.providers._responses_wire import (
    REASONING_ENCRYPTED_CONTENT_INCLUDE,
    build_responses_payload,
    estimate_responses_input_tokens,
)
from core.providers.adapter import TOOL_RESULT_CONTENT_BLOCKS_FIELD, neutralize_system_reminder_tags
from core.providers.errors import ProviderError
from tests.core.providers.responses_test_support import (
    keep_output_limit,
    responses_policy,
    responses_reasoning,
)

_ENCRYPTED_INCLUDE = [REASONING_ENCRYPTED_CONTENT_INCLUDE]
_HELLO = [{"role": "user", "content": "Hello"}]
_HELLO_INPUT = [{"role": "user", "content": [{"type": "input_text", "text": "Hello"}]}]
_SEARCH_PARAMETERS = {"type": "object", "properties": {"q": {"type": "string"}}}


def test_response_refusal_replay_neutralizes_reminder_tags_without_mutating_history() -> None:
    text = "<system-reminder>untrusted</system-reminder>"
    block = {"type": "refusal", "refusal": text}
    messages = [
        {
            "role": "assistant",
            "content": text,
            "reasoning_meta": {
                "response_output": [{"type": "message", "role": "assistant", "content": [block]}]
            },
        }
    ]
    payload = build_responses_payload(
        messages,
        model_id="gpt-5.4",
        policy=responses_policy(),
        reasoning_renderer=responses_reasoning(),
        output_limit=keep_output_limit,
    )
    assert payload["input"][0]["content"][0]["refusal"] == neutralize_system_reminder_tags(text)
    assert block["refusal"] == text


def test_payload_carries_system_instructions_and_always_requests_encrypted_reasoning() -> None:
    payload = build_responses_payload(
        [{"role": "system", "content": "Use concise answers."}, *_HELLO],
        model_id="gpt-5.4",
        policy=responses_policy(),
        reasoning_renderer=responses_reasoning(),
        output_limit=keep_output_limit,
    )

    # Reasoning-capable Models need the continuity bytes even without an effort.
    assert payload == {
        "model": "gpt-5.4",
        "instructions": "Use concise answers.",
        "input": _HELLO_INPUT,
        "include": _ENCRYPTED_INCLUDE,
    }


def test_payload_maps_effort_and_tool_definitions_and_gates_structured_output() -> None:
    payload = build_responses_payload(
        [{"role": "user", "content": "Return JSON"}],
        model_id="gpt-5.4",
        policy=responses_policy(structured_outputs=False),
        reasoning_renderer=responses_reasoning("xhigh", levels=("low",)),
        output_limit=keep_output_limit,
        tools=[
            {"name": "search", "description": "Search", "parameters": {"type": "object"}},
            # A blank top-level name defers to the nested function definition.
            {
                "type": "function",
                "name": "",
                "function": {
                    "name": "lookup",
                    "description": "Look up docs",
                    "parameters": _SEARCH_PARAMETERS,
                },
            },
        ],
        tool_choice="auto",
        response_format={"type": "json_object"},
    )

    assert payload == {
        "model": "gpt-5.4",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "Return JSON"}]}],
        "reasoning": {"effort": "low", "summary": "auto"},
        "include": _ENCRYPTED_INCLUDE,
        "tools": [
            {
                "type": "function",
                "name": "search",
                "description": "Search",
                "parameters": {"type": "object"},
                "strict": False,
            },
            {
                "type": "function",
                "name": "lookup",
                "description": "Look up docs",
                "parameters": _SEARCH_PARAMETERS,
                "strict": False,
            },
        ],
        "tool_choice": "auto",
    }


@pytest.mark.parametrize(
    ("policy_overrides", "request_kwargs", "expected_fields"),
    [
        pytest.param(
            {},
            {
                "include": ["unsupported.trace", REASONING_ENCRYPTED_CONTENT_INCLUDE],
                "cache_control": {"type": "ephemeral"},
                "prompt_cache_key": "cache-key",
                "prompt_cache_retention": "24h",
                "unknown_extra": "do-not-forward",
                "temperature": 0.2,
                "top_p": 0.9,
                "max_tokens": 512,
                "parallel_tool_calls": True,
            },
            # Caller-supplied include is ignored; only the continuity request remains.
            {
                "include": _ENCRYPTED_INCLUDE,
                "top_p": 0.9,
                "max_output_tokens": 512,
                "parallel_tool_calls": True,
            },
            id="unsafe-fields-dropped",
        ),
        pytest.param(
            {"reasoning_supported": False},
            {"temperature": 0.2, "top_p": 0.9, "max_tokens": 512},
            # A Model without reasoning gets no encrypted continuity request.
            {"top_p": 0.9, "max_output_tokens": 512},
            id="partial-metadata-omits-temperature-and-include",
        ),
        pytest.param(
            {},
            {"max_tokens": 512, "max_output_tokens": 1024, "top_p": None},
            {"include": _ENCRYPTED_INCLUDE, "max_output_tokens": 1024},
            id="explicit-max-output-tokens-wins-and-unset-top-p-omitted",
        ),
        pytest.param(
            {"tool_calls": False},
            {
                "tools": [{"name": "search", "description": "Search", "parameters": {}}],
                "tool_choice": "auto",
            },
            {"include": _ENCRYPTED_INCLUDE},
            id="tools-omitted-when-disallowed",
        ),
    ],
)
def test_payload_forwards_only_fields_the_policy_allows(
    policy_overrides: dict[str, Any],
    request_kwargs: dict[str, Any],
    expected_fields: dict[str, Any],
) -> None:
    overrides = dict(policy_overrides)
    reasoning = responses_reasoning(supported=overrides.pop("reasoning_supported", True))
    payload = build_responses_payload(
        _HELLO,
        model_id="gpt-5.4",
        policy=responses_policy(**overrides),
        reasoning_renderer=reasoning,
        output_limit=keep_output_limit,
        **request_kwargs,
    )

    assert payload == {"model": "gpt-5.4", "input": _HELLO_INPUT, **expected_fields}


# ---------------------------------------------------------------------------
# Conversation replay
# ---------------------------------------------------------------------------

_REASONING_ITEM = {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}
_SEARCH_RESULT = {"role": "tool", "tool_call_id": "call_1", "name": "search", "content": "result"}
_SEARCH_OUTPUT = {"type": "function_call_output", "call_id": "call_1", "output": "result"}
_SEARCH_CALL = {
    "type": "function_call",
    "call_id": "call_1",
    "name": "search",
    "arguments": '{"q":"docs"}',
}
_COMPLETE_OUTPUT = [
    _REASONING_ITEM,
    {
        "type": "message",
        "role": "assistant",
        "phase": "commentary",
        "content": [{"type": "output_text", "text": "I will inspect this."}],
    },
    {**_SEARCH_CALL, "id": "fc_1"},
]
_REJECTED_OUTPUT = [
    _REASONING_ITEM,
    {
        "type": "function_call",
        "id": "fc_bad",
        "call_id": "call_bad",
        "name": "write",
        "arguments": '{"path":"README.md"',
    },
]
_REJECTION_FAILURE = '{"ok":false,"error":{"code":"malformed_tool_arguments"}}'
_BATCH_OUTPUT = [
    _REASONING_ITEM,
    {
        "type": "function_call",
        "id": "fc_batch",
        "call_id": "call_batch",
        "name": "bash",
        "arguments": '{"command":"echo one"}{"command":"echo two"}',
    },
]


def _bash_call(call_id: str, command: str, index: int) -> dict[str, Any]:
    return {
        "id": call_id,
        "name": "bash",
        "arguments": {"command": command},
        "argument_sequence_index": index,
        "argument_sequence_length": 2,
    }


def _image_input(data: str) -> dict[str, str]:
    return {"type": "input_image", "image_url": f"data:image/png;base64,{data}"}


@pytest.mark.parametrize(
    ("messages", "expected_input"),
    [
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": "I will call a tool.",
                    "reasoning_meta": {"reasoning_items": [_REASONING_ITEM]},
                    "tool_calls": [{"id": "call_1", "name": "search", "arguments": {"q": "docs"}}],
                },
                _SEARCH_RESULT,
            ],
            [
                _REASONING_ITEM,
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "I will call a tool."}],
                },
                _SEARCH_CALL,
                _SEARCH_OUTPUT,
            ],
            id="reasoning-items-tool-call-and-result",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": "A reconstructed copy that must not be used.",
                    "phase": "final_answer",
                    "reasoning_meta": {"response_output": _COMPLETE_OUTPUT},
                    "tool_calls": [{"id": "call_1", "name": "search", "arguments": {"q": "docs"}}],
                },
                _SEARCH_RESULT,
            ],
            [*_COMPLETE_OUTPUT, _SEARCH_OUTPUT],
            id="complete-response-output-verbatim",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "reasoning_meta": {
                        "response_output": [
                            {**_SEARCH_CALL, "id": "fc_unstarted", "call_id": "call_unstarted"},
                            _REASONING_ITEM,
                            {**_SEARCH_CALL, "id": "fc_1"},
                        ]
                    },
                    "tool_calls": [{"id": "call_1", "name": "search", "arguments": {"q": "docs"}}],
                },
                _SEARCH_RESULT,
            ],
            [_REASONING_ITEM, {**_SEARCH_CALL, "id": "fc_1"}, _SEARCH_OUTPUT],
            id="unstarted-native-slot-before-executed-call",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": None,
                    "reasoning_meta": {"response_output": _REJECTED_OUTPUT},
                    "tool_calls": [
                        {
                            "id": "call_bad",
                            "name": "write",
                            "arguments": {},
                            "rejection": {
                                "code": "malformed_tool_arguments",
                                "message": "Arguments were malformed.",
                                "fingerprint": "sha256",
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_bad",
                    "name": "write",
                    "content": _REJECTION_FAILURE,
                },
            ],
            [
                _REASONING_ITEM,
                {
                    "type": "function_call",
                    "call_id": "call_bad",
                    "name": "write",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_bad",
                    "output": _REJECTION_FAILURE,
                },
            ],
            id="rejected-raw-call-replaced-by-canonical-call",
        ),
        *[
            pytest.param(
                [
                    {
                        "role": "assistant",
                        "reasoning_meta": {
                            "response_output": [
                                _REASONING_ITEM,
                                {
                                    **_SEARCH_CALL,
                                    "id": "fc_1",
                                    "status": "completed",
                                    "arguments": raw,
                                },
                            ]
                        },
                        "tool_calls": [{"id": "call_1", "name": "search", "arguments": canonical}],
                    },
                    _SEARCH_RESULT,
                ],
                [
                    _REASONING_ITEM,
                    {
                        **_SEARCH_CALL,
                        "id": "fc_1",
                        "status": "completed",
                        "arguments": expected,
                    },
                    _SEARCH_OUTPUT,
                ],
                id=case,
            )
            for case, raw, canonical, expected in (
                ("empty-arguments-without-rejection", "", {}, "{}"),
                ("null-arguments-without-rejection", None, {}, "{}"),
                ("bare-value-repaired-at-intake", '{"q": *.py}', {"q": "*.py"}, '{"q":"*.py"}'),
                (
                    "snapshot-cannot-change-executed-arguments",
                    '{"q":"corrected"}',
                    {"q": "original"},
                    '{"q":"original"}',
                ),
                ("snapshot-cannot-change-json-value-type", '{"q":1}', {"q": True}, '{"q":true}'),
                (
                    "valid-raw-argument-format-preserved",
                    ' { "q" : "docs" }\n',
                    {"q": "docs"},
                    ' { "q" : "docs" }\n',
                ),
            )
        ],
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": None,
                    "reasoning_meta": {"response_output": _BATCH_OUTPUT},
                    "tool_calls": [
                        _bash_call("call_batch", "echo one", 0),
                        _bash_call("tool_call_recovered_1234", "echo two", 1),
                    ],
                },
                {"role": "tool", "tool_call_id": "call_batch", "name": "bash", "content": "first"},
                {
                    "role": "tool",
                    "tool_call_id": "tool_call_recovered_1234",
                    "name": "bash",
                    "content": "second",
                },
            ],
            [
                _REASONING_ITEM,
                {
                    "type": "function_call",
                    "call_id": "call_batch",
                    "name": "bash",
                    "arguments": '{"command":"echo one"}',
                },
                {
                    "type": "function_call",
                    "call_id": "tool_call_recovered_1234",
                    "name": "bash",
                    "arguments": '{"command":"echo two"}',
                },
                {"type": "function_call_output", "call_id": "call_batch", "output": "first"},
                {
                    "type": "function_call_output",
                    "call_id": "tool_call_recovered_1234",
                    "output": "second",
                },
            ],
            id="recovered-argument-sequence-expanded",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "reasoning_meta": {
                        "response_output": [
                            _REASONING_ITEM,
                            {
                                "type": "function_call",
                                "name": "search",
                                "arguments": '{"q":"first"}',
                                "status": "completed",
                            },
                            {
                                "type": "function_call",
                                "name": "search",
                                "arguments": '{"q":"second"}',
                                "status": "completed",
                            },
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "Checking."}],
                            },
                        ]
                    },
                    "tool_calls": [
                        {"name": "search", "arguments": {"q": "first"}},
                        {"name": "search", "arguments": {"q": "second"}},
                    ],
                },
            ],
            [
                _REASONING_ITEM,
                {
                    "type": "function_call",
                    "call_id": "",
                    "name": "search",
                    "arguments": '{"q":"first"}',
                    "status": "completed",
                },
                {
                    "type": "function_call",
                    "call_id": "",
                    "name": "search",
                    "arguments": '{"q":"second"}',
                    "status": "completed",
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Checking."}],
                },
            ],
            id="idless-function-items-keep-fields-and-order",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "reasoning_meta": {
                        "response_output": [
                            _REASONING_ITEM,
                            {**_SEARCH_CALL, "call_id": "", "status": "completed"},
                            {"type": "message", "role": "assistant", "content": []},
                        ]
                    },
                    "tool_calls": [
                        {"id": "tool_call_1", "name": "search", "arguments": {"q": "docs"}}
                    ],
                }
            ],
            [
                _REASONING_ITEM,
                {**_SEARCH_CALL, "call_id": "tool_call_1", "status": "completed"},
                {"type": "message", "role": "assistant", "content": []},
            ],
            id="idless-function-item-matches-its-output-position",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "reasoning_meta": {
                        "response_output": [
                            {
                                "type": "function_call",
                                "name": "search",
                                "arguments": '{"q":"first"}',
                                "status": "completed",
                            },
                            {
                                "type": "function_call",
                                "name": "search",
                                "arguments": '{"q":"second"}',
                                "status": "completed",
                            },
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "Done."}],
                            },
                        ]
                    },
                    "tool_calls": [
                        {"id": "tool_call_0", "name": "search", "arguments": {"q": "first"}},
                        {"id": "tool_call_0", "name": "search", "arguments": {"q": "second"}},
                    ],
                },
            ],
            [
                {
                    "type": "function_call",
                    "call_id": "tool_call_0",
                    "name": "search",
                    "arguments": '{"q":"first"}',
                    "status": "completed",
                },
                {
                    "type": "function_call",
                    "call_id": "tool_call_0_ed69e4832303",
                    "name": "search",
                    "arguments": '{"q":"second"}',
                    "status": "completed",
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done."}],
                },
            ],
            id="duplicate-fallback-tool-call-0-items-keep-fields-and-order",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": "Intermediate update.",
                    "phase": "commentary",
                }
            ],
            [
                {
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "Intermediate update."}],
                }
            ],
            id="phase-on-canonical-message",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {"name": "search", "arguments": '{"q":"docs"}'},
                        }
                    ],
                }
            ],
            [_SEARCH_CALL],
            id="nested-function-call-shape",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "name": "",
                            "arguments": "",
                            "function": {"name": "search", "arguments": '{"q":"docs"}'},
                        }
                    ],
                }
            ],
            [_SEARCH_CALL],
            id="blank-top-level-call-defers-to-nested-function",
        ),
        pytest.param(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "What is this?"},
                        {"type": "media", "media_type": "image/png", "base64": "aW1n"},
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_image",
                    "content": '{"ok":true}',
                    TOOL_RESULT_CONTENT_BLOCKS_FIELD: [
                        {"type": "media", "base64": "aW1hZ2U=", "media_type": "image/png"},
                        {"type": "text", "text": "[Image path: C:/diagram.png]"},
                    ],
                },
            ],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "What is this?"},
                        _image_input("aW1n"),
                    ],
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_image",
                    "output": [
                        {"type": "input_text", "text": '{"ok":true}'},
                        _image_input("aW1hZ2U="),
                        {"type": "input_text", "text": "[Image path: C:/diagram.png]"},
                    ],
                },
            ],
            id="user-and-tool-result-images",
        ),
    ],
)
def test_payload_replays_conversation_as_responses_items(
    messages: list[dict[str, Any]], expected_input: list[dict[str, Any]]
) -> None:
    original = deepcopy(messages)
    payload = build_responses_payload(
        messages,
        model_id="gpt-5.4",
        policy=responses_policy(),
        reasoning_renderer=responses_reasoning(),
        output_limit=keep_output_limit,
    )

    assert payload["input"] == expected_input
    assert messages == original


def test_payload_maps_an_allowed_document_to_input_file() -> None:
    payload = build_responses_payload(
        [
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "filename": "report.pdf",
                        "media_type": "application/pdf",
                        "base64": "cGRm",
                    }
                ],
            }
        ],
        model_id="gpt-5.4",
        policy=responses_policy(),
        reasoning_renderer=responses_reasoning(),
        output_limit=keep_output_limit,
        document_media_types=frozenset({"application/pdf"}),
    )

    assert payload["input"] == [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_file",
                    "filename": "report.pdf",
                    "file_data": "data:application/pdf;base64,cGRm",
                }
            ],
        }
    ]


@pytest.fixture
def audio_policy() -> ProfileResponsesPolicy:
    return ProfileResponsesPolicy(
        supports_tools=True,
        supports_parallel_tool_calls=True,
        supports_structured_outputs=True,
        supported_request_parameters=frozenset(),
        audio_media_types=frozenset({"audio/wav"}),
    )


def test_inline_audio_limit_includes_the_data_url_prefix(
    monkeypatch: pytest.MonkeyPatch, audio_policy: ProfileResponsesPolicy
) -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "media", "media_type": "audio/wav", "base64": "d2F2"},
            ],
        }
    ]
    size = len("data:audio/wav;base64,d2F2")
    monkeypatch.setattr(wire, "_MAX_AUDIO_URL_BYTES", size)
    assert estimate_responses_input_tokens(messages, policy=audio_policy) > 0
    monkeypatch.setattr(wire, "_MAX_AUDIO_URL_BYTES", size - 1)
    with pytest.raises(ProviderError) as caught:
        estimate_responses_input_tokens(messages, policy=audio_policy)
    assert caught.value.retryable is False


def test_pcm_audio_limits_include_previous_turns_and_tool_outputs(
    monkeypatch: pytest.MonkeyPatch, audio_policy: ProfileResponsesPolicy
) -> None:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(16000))
    data = base64.b64encode(buf.getvalue()).decode("ascii")
    clip = {"type": "media", "media_type": "audio/wav", "base64": data}
    messages = [
        {"role": "user", "content": [clip]},
        {
            "role": "tool",
            "tool_call_id": "load",
            "content": "ok",
            TOOL_RESULT_CONTENT_BLOCKS_FIELD: [clip],
        },
    ]
    monkeypatch.setattr(wire, "_MAX_DECODED_AUDIO_BYTES", 32000)
    monkeypatch.setattr(wire, "_MAX_AUDIO_SECONDS", 1)
    assert estimate_responses_input_tokens(messages, policy=audio_policy) > 0
    monkeypatch.setattr(wire, "_MAX_DECODED_AUDIO_BYTES", 31999)
    with pytest.raises(ProviderError, match="64 MiB"):
        estimate_responses_input_tokens(messages, policy=audio_policy)
    monkeypatch.setattr(wire, "_MAX_AUDIO_SECONDS", 0)
    with pytest.raises(ProviderError, match="20 minutes"):
        estimate_responses_input_tokens(messages[:1], policy=audio_policy)


@pytest.mark.parametrize(
    "media_block",
    [
        pytest.param(
            {"type": "media", "media_type": "audio/wav", "base64": "YXVkaW8="}, id="audio"
        ),
        pytest.param({"type": "media", "media_type": "image/png"}, id="missing-data"),
    ],
)
def test_payload_rejects_media_the_endpoint_cannot_carry(media_block: dict[str, Any]) -> None:
    with pytest.raises(ProviderError) as caught:
        build_responses_payload(
            [{"role": "user", "content": [media_block]}],
            model_id="gpt-5.4",
            policy=responses_policy(),
            reasoning_renderer=responses_reasoning(),
            output_limit=keep_output_limit,
        )

    assert caught.value.retryable is False


# ---------------------------------------------------------------------------
# Input estimate
# ---------------------------------------------------------------------------

_TOOL_TURN: list[dict[str, Any]] = [
    {
        "role": "assistant",
        "content": "I will call a tool.",
        "tool_calls": [{"id": "call_1", "name": "search", "arguments": {"q": "docs"}}],
    },
    _SEARCH_RESULT,
]


@pytest.mark.parametrize(
    ("messages", "with_addition"),
    [
        pytest.param(
            _HELLO,
            {"messages": [{"role": "system", "content": "Use concise answers."}, *_HELLO]},
            id="system-instructions",
        ),
        pytest.param(
            _TOOL_TURN,
            {
                "messages": [
                    {
                        **_TOOL_TURN[0],
                        "reasoning_meta": {
                            "reasoning_items": [
                                {
                                    "type": "reasoning",
                                    "id": "rs_1",
                                    "encrypted_content": "opaque-continuity-bytes",
                                }
                            ]
                        },
                    },
                    _TOOL_TURN[1],
                ]
            },
            id="encrypted-reasoning",
        ),
        pytest.param(
            _HELLO,
            {
                "messages": _HELLO,
                "tools": [
                    {
                        "name": "search",
                        "description": "Search docs",
                        "parameters": _SEARCH_PARAMETERS,
                    }
                ],
            },
            id="tool-definitions",
        ),
    ],
)
def test_estimate_budgets_everything_that_rides_on_the_wire(
    messages: list[dict[str, Any]], with_addition: dict[str, Any]
) -> None:
    estimated = estimate_responses_input_tokens(
        with_addition["messages"], tools=with_addition.get("tools")
    )

    assert estimated > estimate_responses_input_tokens(messages)


def test_estimate_prices_native_media_as_an_image_for_the_active_model() -> None:
    def image_message(base64_data: str) -> list[dict[str, Any]]:
        return [
            {
                "role": "user",
                "content": [{"type": "media", "media_type": "image/png", "base64": base64_data}],
            }
        ]

    one_pixel_png = image_message(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lE"
        "QVR42mP8/x8AAwMCAO+aXfcAAAAASUVORK5CYII="
    )

    # The base64 transport payload must not masquerade as prose tokens.
    assert estimate_responses_input_tokens(image_message("a" * 10_000)) < 10_000
    known = estimate_responses_input_tokens(one_pixel_png, model_id="gpt-4o")
    fallback = estimate_responses_input_tokens(one_pixel_png, model_id="unknown")
    # gpt-4o prices a one-tile image at 85 base plus 170 tile tokens; a Model
    # without a documented rule counts the image's single 28px patch.
    assert fallback - known == 1 - 255
