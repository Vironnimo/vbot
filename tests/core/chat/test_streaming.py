"""Stream accumulation: visible deltas, final Assistant fields, Tool Call fragments and usage."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import AsyncMock

import pytest

from core.chat import _output_speed as output_speed_module
from core.chat import streaming as streaming_module
from core.chat.streaming import (
    MAX_REASONING_ITEMS,
    StreamBrokenAfterToolCallsError,
    StreamingAccumulator,
    StreamingDeltaBatcher,
    StreamingDeltaError,
    StreamingRepetitionError,
    StreamingVisibleDelta,
)
from core.providers.adapter import ProviderAdapter
from core.providers.errors import (
    NetworkError,
    ProviderError,
    ProviderStreamingUnsupportedError,
    ProviderTimeoutError,
)
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    REASONING_DELTA_EVENT,
    TOOL_CALL_DELTA_EVENT,
)
from core.tools import model_names
from core.utils.errors import ConfigError

JsonObject = dict[str, Any]


def _tool_delta(arguments: str, *, name: str = "", **identity: Any) -> JsonObject:
    return {"type": "tool_call_delta", "name_delta": name, "arguments_delta": arguments, **identity}


def _accumulate(*deltas: JsonObject) -> StreamingAccumulator:
    accumulator = StreamingAccumulator()
    for delta in deltas:
        accumulator.add_delta(delta)
    return accumulator


def _output(text: str) -> StreamingVisibleDelta:
    return StreamingVisibleDelta(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": text})


def test_accumulates_visible_deltas_in_provider_order() -> None:
    accumulator = StreamingAccumulator()

    emitted = [
        visible
        for delta in (
            {"type": "reasoning_delta", "text": "Think"},
            {"type": "content_delta", "text": "Hello"},
            _tool_delta('{"path":"notes.md"}', name="read", id="call_abc"),
            {"type": "content_delta", "text": " world"},
        )
        for visible in accumulator.add_delta(delta)
    ]
    fields = accumulator.finalize_assistant_fields()

    order = [
        REASONING_DELTA_EVENT,
        ASSISTANT_OUTPUT_DELTA_EVENT,
        TOOL_CALL_DELTA_EVENT,
        ASSISTANT_OUTPUT_DELTA_EVENT,
    ]
    assert [delta.event_type for delta in emitted] == order
    assert (fields.content, fields.reasoning) == ("Hello world", "Think")


def test_partial_text_and_final_readable_phase_follow_each_channel() -> None:
    accumulator = StreamingAccumulator()
    assert (accumulator.partial_content, accumulator.partial_reasoning) == (None, None)

    accumulator.add_delta({"type": "reasoning_delta", "text": "Plan"})
    assert accumulator.partial_content is None
    assert accumulator.ends_with_reasoning is True

    accumulator.add_delta({"type": "content_delta", "text": "Hello"})
    accumulator.add_delta({"type": "content_delta", "text": " world"})
    assert accumulator.ends_with_reasoning is False

    accumulator.add_delta({"type": "reasoning_delta", "text": " misrouted tail"})
    assert accumulator.ends_with_reasoning is True
    assert accumulator.partial_content == "Hello world"
    assert accumulator.partial_reasoning == "Plan misrouted tail"


_REPEATED_PARAGRAPH = "\nThe same generated paragraph repeats without making progress. " * 3_000


@pytest.mark.parametrize("channel", ["content", "reasoning"])
@pytest.mark.parametrize(
    ("chunk_size", "repeated"),
    [
        (1, _REPEATED_PARAGRAPH),
        (317, _REPEATED_PARAGRAPH),
        (200_000, _REPEATED_PARAGRAPH),
        (16_384, "x" * 16_384),
        (16_384, ("ä" * 2_047 + "!") * 8),
    ],
    ids=["single-char", "fragmented", "large", "shortest-period", "longest-period"],
)
def test_stream_repetition_removes_only_the_degenerate_suffix(
    channel: str, chunk_size: int, repeated: str
) -> None:
    accumulator = StreamingAccumulator()
    prefix = "Useful findings before the damaged output. [boundary]"
    accumulator.add_delta({"type": f"{channel}_delta", "text": prefix})
    accumulator.add_delta({"type": "reasoning_meta", "reasoning_meta": {"signature": "opaque"}})

    with pytest.raises(StreamingRepetitionError) as failure:
        for offset in range(0, len(repeated), chunk_size):
            accumulator.add_delta(
                {"type": f"{channel}_delta", "text": repeated[offset : offset + chunk_size]}
            )

    assert failure.value.channel == channel
    fields = accumulator.finalize_partial_fields()
    retained = fields.content if channel == "content" else fields.reasoning
    assert retained == prefix
    assert fields.reasoning_meta is None
    assert fields.reasoning_summary is None
    assert fields.usage is not None
    assert fields.usage["output_tokens"] > 100  # Includes the removed generation.
    assert fields.usage["output_tokens_estimated"] is True


def test_endless_opaque_reasoning_items_stop_the_stream_and_are_not_replayed() -> None:
    accumulator = StreamingAccumulator()
    accumulator.add_delta({"type": "reasoning_delta", "text": "Useful plan."})

    def add_item(index: int) -> None:
        item = _reasoning_item(f"rs_{index}", encrypted_content=f"{index:04d}" + "x" * 200)
        accumulator.add_delta(
            {"type": "reasoning_meta", "reasoning_meta": {"reasoning_items": [item]}}
        )

    for index in range(MAX_REASONING_ITEMS):
        add_item(index)
    # A later snapshot of a known item is no further item.
    add_item(0)
    with pytest.raises(StreamingRepetitionError):
        add_item(MAX_REASONING_ITEMS)

    fields = accumulator.finalize_partial_fields()
    assert (fields.reasoning, fields.reasoning_meta) == ("Useful plan.", None)
    assert fields.usage is not None
    assert fields.usage["output_tokens"] > MAX_REASONING_ITEMS
    assert fields.usage["output_tokens_estimated"] is True


@pytest.mark.parametrize(
    "text",
    [
        "Requested repeated phrase. " * 150,
        "\n".join(f"| shared table prefix | row {index:04d} |" for index in range(1_600)),
        "\n".join(
            f"INSERT INTO events VALUES ({index}, 'same literal');" for index in range(1_600)
        ),
        "\n".join(f"2026-10-24 repeated log message: attempt={index}" for index in range(1_600)),
    ],
    ids=["ordinary-repeat", "table", "code", "log"],
)
def test_stream_repetition_accepts_short_repeats_and_varying_structured_output(text: str) -> None:
    accumulator = StreamingAccumulator()
    for offset in range(0, len(text), 317):
        accumulator.add_delta({"type": "content_delta", "text": text[offset : offset + 317]})
    assert accumulator.finalize_assistant_fields().content == text


def test_batches_adjacent_visible_deltas_at_bounded_cadence() -> None:
    batcher = StreamingDeltaBatcher(interval_seconds=0.04)

    first = batcher.add(_output("Hel"), now=10.0)
    second = batcher.add(_output("lo"), now=10.01)
    batcher.add(_output("!"), now=10.02)
    batcher.add(
        StreamingVisibleDelta(
            ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "An", "starts_message": True}
        ),
        now=10.03,
    )
    due = batcher.add(_output("swer"), now=10.04)

    assert [delta.payload for delta in first] == [{"content_delta": "Hel"}]
    assert second == []
    assert [delta.payload for delta in due] == [
        {"content_delta": "lo!"},
        {"content_delta": "Answer", "starts_message": True},
    ]
    assert batcher.flush() == []


def test_batcher_preserves_delta_order_and_tool_call_identity() -> None:
    batcher = StreamingDeltaBatcher(interval_seconds=1.0)
    for now, event_type, payload in (
        (1.0, REASONING_DELTA_EVENT, {"reasoning_delta": "First"}),
        (1.1, TOOL_CALL_DELTA_EVENT, {"tool_call_id": "tool_call_0", "name_delta": "re"}),
        (
            1.15,
            TOOL_CALL_DELTA_EVENT,
            {"tool_call_id": "one", "previous_tool_call_id": "tool_call_0"},
        ),
        (1.2, TOOL_CALL_DELTA_EVENT, {"tool_call_id": "one", "name_delta": "ad"}),
        (1.3, TOOL_CALL_DELTA_EVENT, {"tool_call_id": "two", "arguments_delta": "{}"}),
    ):
        batcher.add(StreamingVisibleDelta(event_type, payload), now=now)

    assert [(delta.event_type, delta.payload) for delta in batcher.flush()] == [
        (TOOL_CALL_DELTA_EVENT, {"tool_call_id": "tool_call_0", "name_delta": "re"}),
        (
            TOOL_CALL_DELTA_EVENT,
            {"tool_call_id": "one", "previous_tool_call_id": "tool_call_0", "name_delta": "ad"},
        ),
        (TOOL_CALL_DELTA_EVENT, {"tool_call_id": "two", "arguments_delta": "{}"}),
    ]


def test_tool_only_response_finalizes_without_text_and_keeps_its_finish_reason() -> None:
    accumulator = StreamingAccumulator()
    accumulator.add_delta(_tool_delta('{"city":"Berlin"}', name="get_weather", id="call_abc"))

    finish_visible = accumulator.add_delta({"type": "finish", "reason": "tool_calls"})
    fields = accumulator.finalize_assistant_fields()

    assert finish_visible == []
    assert (fields.content, fields.reasoning, fields.finish_reason) == (None, None, "tool_calls")
    assert fields.tool_calls == [
        {"id": "call_abc", "name": "get_weather", "arguments": {"city": "Berlin"}}
    ]


def test_finalized_streamed_tool_calls_keep_stable_indexes_in_arrival_order() -> None:
    fields = _accumulate(
        _tool_delta('{"path":"one.md"}', name="read", id="call_first"),
        _tool_delta('{"path":"two.md"}', name="read", id="call_second"),
        _tool_delta("", id="call_first"),
    ).finalize_assistant_fields()

    assert fields.tool_calls == [
        {"id": "call_first", "name": "read", "arguments": {"path": "one.md"}},
        {"id": "call_second", "name": "read", "arguments": {"path": "two.md"}},
    ]


def test_late_provider_id_replaces_the_synthesized_identity_of_its_stream_slot() -> None:
    accumulator = StreamingAccumulator()

    [first_visible] = accumulator.add_delta(_tool_delta('{"query":"', name="search", slot=0))
    [second_visible] = accumulator.add_delta(
        _tool_delta('Berlin"}', slot=0, id="call_provider_late")
    )

    assert first_visible.payload["tool_call_id"] == "tool_call_0"
    assert second_visible.payload["tool_call_id"] == "call_provider_late"
    assert accumulator.finalize_assistant_fields().tool_calls == [
        {"id": "call_provider_late", "name": "search", "arguments": {"query": "Berlin"}}
    ]


def test_interleaved_stream_slots_merge_independently() -> None:
    fields = _accumulate(
        _tool_delta('{"path":"', name="write", slot=0),
        _tool_delta('{"path":"README', name="read", slot=3),
        _tool_delta('notes.md"}', slot=0, id="call_write"),
        _tool_delta('.md"}', slot=3),
    ).finalize_assistant_fields()

    # A slot whose provider never supplied an id gets a stable synthesized one.
    assert fields.tool_calls == [
        {"id": "call_write", "name": "write", "arguments": {"path": "notes.md"}},
        {"id": "tool_call_3", "name": "read", "arguments": {"path": "README.md"}},
    ]


def test_tool_call_name_deltas_carry_registry_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_names, "_REGISTRY_NAMES", {"host_probe": "probe"})

    emitted = StreamingAccumulator().add_delta(_tool_delta("", name="host_probe", id="call_1"))

    assert [delta.payload["name_delta"] for delta in emitted] == ["probe"]


def _preview_fields(accumulator: StreamingAccumulator, arguments: str) -> list[JsonObject]:
    """The preview fields each delta of *arguments* carried, in order."""
    return [
        visible.payload["preview_arguments"]
        for visible in accumulator.add_delta(_tool_delta(arguments, id="call"))
        if "preview_arguments" in visible.payload
    ]


@pytest.mark.parametrize("chunk_size", [1, 7, 1000])
def test_tool_argument_preview_only_exposes_completed_top_level_strings(chunk_size: int) -> None:
    accumulator = StreamingAccumulator()
    accumulator.add_delta(_tool_delta("", name="write", id="call"))
    arguments = (
        '{"nested":{"path":"' + "skip" * 250 + '\\"hidden"},"array":["hidden"],"number":42,'
        '"path":"C:\\\\notes\\u002emd","content":"unfinished'
    )
    previews = [
        preview
        for index in range(0, len(arguments), chunk_size)
        for preview in _preview_fields(accumulator, arguments[index : index + chunk_size])
    ]
    assert previews == [{"path": "C:\\notes.md"}]
    assert accumulator.written_tool_call_name("call") == "write"
    assert _preview_fields(accumulator, ' text","escaped":"a\\"b"}') == [
        {"path": "C:\\notes.md", "content": "unfinished text", "escaped": 'a"b'}
    ]
    # Complete arguments start with their final display.
    assert accumulator.written_tool_call_name("call") is None


def test_tool_argument_preview_bounds_long_values_and_skips_invalid_tokens() -> None:
    accumulator = StreamingAccumulator()
    long_value = '{"content":"' + "x" * 399 + "\\u0061" + "tail" * 1000 + "\\"
    assert _preview_fields(accumulator, long_value) == []
    assert _preview_fields(accumulator, '"escaped","bad":"\\q","path":"good.md"}') == [
        {"content": "x" * 200 + "…", "path": "good.md"}
    ]


@pytest.mark.parametrize(
    ("fragments", "arguments"),
    [
        (['{"path":"', 'notes.md"}'], {"path": "notes.md"}),
        # Adapters reconcile wire snapshots; a delta repeating everything so far is new content.
        (['{"value":', '{"value":', "1}}"], {"value": {"value": 1}}),
        (['{"pattern":"abc","value":"', "abc", '"}'], {"pattern": "abc", "value": "abc"}),
        (['{"value":"ab', 'ab"}'], {"value": "abab"}),
        (['{"command":"echo \\"', '"}'], {"command": 'echo "'}),
        (['{"path":"C:\\', '\\Users\\\\notes.txt"}'], {"path": r"C:\Users\notes.txt"}),
    ],
    ids=["split", "prefix-repeat", "inner-repeat", "boundary-repeat", "escaped-quote", "backslash"],
)
def test_tool_argument_fragments_are_appended_verbatim_and_parsed_at_finalization(
    fragments: list[str], arguments: JsonObject
) -> None:
    accumulator = StreamingAccumulator()

    visible = [
        accumulator.add_delta(
            _tool_delta(fragment, name="write" if index == 0 else "", id="call_abc")
        )[0]
        for index, fragment in enumerate(fragments)
    ]

    assert [delta.payload["arguments_delta"] for delta in visible] == fragments
    assert all("arguments" not in delta.payload for delta in visible)
    assert accumulator.finalize_assistant_fields().tool_calls == [
        {"id": "call_abc", "name": "write", "arguments": arguments}
    ]


@pytest.mark.parametrize(
    "fragments",
    [
        ['{"command":"echo one"}', '{"command":"echo two"}'],
        ['{"command":"echo one"}{"command":"echo two"}'],
    ],
    ids=["identical-second-fragment", "one-fragment"],
)
def test_consecutive_argument_objects_become_sequential_sibling_calls(
    fragments: list[str],
) -> None:
    accumulator = StreamingAccumulator()
    for index, fragment in enumerate(fragments):
        accumulator.add_delta(
            _tool_delta(fragment, name="bash" if index == 0 else "", id="call_batch")
        )

    tool_calls = accumulator.finalize_assistant_fields().tool_calls

    assert tool_calls is not None
    assert [call["arguments"]["command"] for call in tool_calls] == ["echo one", "echo two"]
    assert [call["argument_sequence_index"] for call in tool_calls] == [0, 1]
    assert all(call["argument_sequence_length"] == 2 for call in tool_calls)
    assert tool_calls[0]["id"] == "call_batch"
    assert tool_calls[1]["id"].startswith("tool_call_recovered_")
    assert all("rejection" not in call for call in tool_calls)


def test_malformed_tool_arguments_become_a_rejected_call() -> None:
    fragment = '{"path":"todo.html","content":"' + "x" * 5000

    [tool_call] = (
        _accumulate(_tool_delta(fragment, name="write", id="call_abc"))
        .finalize_assistant_fields()
        .tool_calls
        or []
    )

    message = tool_call["rejection"]["message"]
    assert tool_call["arguments"] == {}
    assert tool_call["rejection"]["code"] == "malformed_tool_arguments"
    # The message says where the JSON breaks instead of echoing the whole text.
    assert str(len(fragment)) in message
    assert len(message) < 500


def test_partial_fields_drop_an_in_flight_tool_call_without_raising() -> None:
    fields = _accumulate(
        {"type": "reasoning_delta", "text": "Working"},
        {"type": "content_delta", "text": "Here is the"},
        _tool_delta('{"path":', name="write", id="call_abc"),
    ).finalize_partial_fields()

    assert (fields.content, fields.reasoning) == ("Here is the", "Working")
    assert (fields.tool_calls, fields.finish_reason) == (None, None)
    assert fields.reasoning_timing is not None


@pytest.mark.parametrize("explicit_done", [False, True], ids=["finish", "item-done"])
def test_tool_calls_are_taken_in_order_once_the_stream_moves_past_them(explicit_done: bool) -> None:
    rejection = {"code": "denied", "message": "Denied by the Provider.", "fingerprint": "r"}
    read = {
        "id": "tool_call_0",
        "name": "read",
        "arguments": {"path": "a.md"},
        "rejection": rejection,
    }
    write = {"id": "tool_call_1", "name": "write", "arguments": {"path": "b.md"}}
    search = {"id": "tool_call_2", "name": "search", "arguments": {"q": "x"}}
    accumulator = _accumulate(_tool_delta('{"path":"a.md"}', name="read", slot=0))
    assert (
        accumulator.add_delta({"type": "tool_call_delta", "slot": 0, "rejection": rejection}) == []
    )
    # A progress indicator cannot publish, complete or advance the last Call.
    assert accumulator.add_delta({"type": "model_progress"}) == []
    assert accumulator.take_completed_tool_calls() == []

    accumulator.add_delta(_tool_delta('{"path":', name="write", slot=1))
    assert accumulator.take_completed_tool_calls() == [read]
    # Moving on does not complete a call whose arguments are still open.
    accumulator.add_delta({"type": "tool_call_done", "slot": 1})
    accumulator.add_delta({"type": "content_delta", "text": "and"})
    assert accumulator.take_completed_tool_calls() == []
    accumulator.add_delta(_tool_delta('"b.md"}', slot=1))
    accumulator.add_delta(_tool_delta('{"q":"x"}', name="search", slot=2))
    assert accumulator.take_completed_tool_calls() == [write]
    # A taken call is final: a late fragment for it is ignored.
    accumulator.add_delta(_tool_delta('{"path":"other.md"}', slot=0))
    assert accumulator.finalize_partial_fields().tool_calls == [read, write]

    assert accumulator.take_completed_tool_calls() == []
    if explicit_done:
        accumulator.add_delta({"type": "tool_call_done", "slot": 2})
        assert accumulator.take_completed_tool_calls() == [search]
        accumulator.add_delta({"type": "tool_call_done", "slot": 2})
    accumulator.add_delta({"type": "finish", "reason": "tool_calls"})
    assert accumulator.take_completed_tool_calls() == ([] if explicit_done else [search])
    assert accumulator.take_completed_tool_calls() == []
    assert accumulator.finalize_assistant_fields().tool_calls == [read, write, search]


@pytest.mark.parametrize("late_call", [False, True], ids=["conflicting-finish", "extra-call"])
def test_a_second_finish_cannot_authorize_pending_or_late_calls(late_call: bool) -> None:
    accumulator = _accumulate(
        _tool_delta("{}", name="first", slot=0),
        _tool_delta("{}", name="second", slot=1),
    )
    [first] = accumulator.take_completed_tool_calls()
    reason = "tool_calls" if late_call else "content_filtered"
    accumulator.add_delta({"type": "finish", "reason": reason})
    if late_call:
        [second] = accumulator.take_completed_tool_calls()
        assert second["name"] == "second"
        accumulator.add_delta(_tool_delta("{}", name="late", slot=2, defer_tool_calls=True))
        assert not accumulator.take_completed_tool_calls()
    accumulator.add_delta({"type": "finish", "reason": "tool_calls"})
    assert not accumulator.take_completed_tool_calls()
    fields = accumulator.finalize_assistant_fields()
    assert fields.finish_reason == "unknown"
    assert fields.tool_calls and fields.tool_calls[0] == first
    assert [call["name"] for call in fields.tool_calls] == (
        ["first", "second", "late"] if late_call else ["first", "second"]
    )


def test_reasoning_meta_merges_without_a_public_delta() -> None:
    accumulator = StreamingAccumulator()

    visible = accumulator.add_delta(
        {"type": "reasoning_meta", "reasoning_meta": {"signature": "opaque"}}
    )
    accumulator.add_delta(
        {"type": "reasoning_meta", "reasoning_meta": {"encrypted_content": "opaque-too"}}
    )

    assert visible == []
    assert accumulator.finalize_assistant_fields().reasoning_meta == {
        "signature": "opaque",
        "encrypted_content": "opaque-too",
    }


def _reasoning_item(item_id: str, **fields: Any) -> JsonObject:
    return {"type": "reasoning", "id": item_id, **fields}


def _summary(text: str) -> list[JsonObject]:
    return [{"type": "summary_text", "text": text}]


def test_reasoning_meta_item_lists_accumulate_and_keep_encrypted_content() -> None:
    fields = _accumulate(
        {
            "type": "reasoning_meta",
            "reasoning_meta": {"reasoning_items": [_reasoning_item("rs_1", summary=_summary("1"))]},
        },
        {
            "type": "reasoning_meta",
            "reasoning_meta": {"reasoning_items": [_reasoning_item("rs_2", summary=_summary("2"))]},
        },
        {
            "type": "reasoning_meta",
            "reasoning_meta": {
                "reasoning_items": [_reasoning_item("rs_1", encrypted_content="secret-1")],
                "response_output": [
                    _reasoning_item("rs_1", encrypted_content="secret-1", summary=_summary("1")),
                    _reasoning_item("rs_2", encrypted_content="secret-2", summary=_summary("2")),
                ],
            },
        },
    ).finalize_assistant_fields()

    assert fields.reasoning_meta is not None
    assert fields.reasoning_meta["reasoning_items"] == [
        _reasoning_item("rs_1", summary=_summary("1"), encrypted_content="secret-1"),
        _reasoning_item("rs_2", summary=_summary("2")),
    ]
    output = fields.reasoning_meta["response_output"]
    assert [item["encrypted_content"] for item in output] == ["secret-1", "secret-2"]


def test_reasoning_timing_spans_first_to_last_non_empty_reasoning_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    monkeypatch.setattr(streaming_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    accumulator = StreamingAccumulator()
    accumulator.add_delta({"type": "content_delta", "text": "Answer"})
    assert accumulator.reasoning_timing is None

    batcher = StreamingDeltaBatcher(interval_seconds=1.0)
    for now, text in [(100.0, "Think"), (100.15, " a"), (100.25, " little more")]:
        clock[0] = now
        [fragment] = accumulator.add_delta({"type": "reasoning_delta", "text": text})
        batcher.add(fragment)
    clock[0] += 5
    # Empty reasoning fragments carry no text and must not move the window.
    accumulator.add_delta({"type": "reasoning_delta", "text": ""})

    timing = accumulator.reasoning_timing
    assert timing is not None
    assert set(timing) == {"started_at", "completed_at", "duration_ms"}
    assert timing["duration_ms"] == 250
    [latest] = batcher.flush()
    assert latest.payload["duration_ms"] == timing["duration_ms"]
    assert timing["started_at"] <= timing["completed_at"]
    assert accumulator.finalize_assistant_fields().reasoning_timing == timing


def test_output_timing_uses_complete_request_and_first_semantic_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    monkeypatch.setattr(output_speed_module, "time", SimpleNamespace(perf_counter=lambda: clock[0]))
    accumulator = StreamingAccumulator()
    accumulator.request_sent()
    clock[0] += 1.5
    accumulator.add_delta({"type": "usage", "input_tokens": 10})
    accumulator.add_delta({"type": "reasoning_delta", "text": ""})
    assert accumulator.output_timing is None

    accumulator.add_delta({"type": "reasoning_delta", "text": "Think"})
    clock[0] += 2
    accumulator.add_delta({"type": "content_delta", "text": "Answer"})
    clock[0] += 0.0006
    accumulator.add_delta({"type": "content_delta", "text": " more"})
    clock[0] += 0.5
    accumulator.add_delta({"type": "tool_call_delta", "id": "call_1", "name_delta": "read"})
    clock[0] += 3
    accumulator.add_delta({"type": "finish", "reason": "tool_calls"})

    assert "window_ms" not in (accumulator.output_timing or {})
    clock[0] += 1
    accumulator.add_delta({"type": "usage", "output_tokens": 128})
    accumulator.response_completed()
    assert accumulator.output_timing == {
        "first_token_ms": 1500,
        "first_answer_ms": 3500,
        "duration_ms": 4001,
        "window_ms": 8001,
    }


@pytest.mark.parametrize(
    ("fragments", "native", "tool", "answer"),
    [
        pytest.param(
            ["<thi", "nk>Plan</thi", "nk>\n  Answer", " tail "],
            None,
            False,
            (3000, 4000, 11),
            id="split-tags-and-answer-mid-delta",
        ),
        pytest.param(
            ["Plan", "</think> ", "Answer"],
            None,
            False,
            (3000, 3000, 6),
            id="template-opener",
        ),
        pytest.param(
            ["<think>Answer</think>", "\n Answer "],
            None,
            False,
            (2000, 2000, 6),
            id="answer-repeats-thought",
        ),
        pytest.param(
            ["`<think>example", "</think>`"],
            None,
            False,
            (1000, 2000, 24),
            id="literal-code-tags",
        ),
        pytest.param(
            ["<think>literal", "</think>"],
            "Native Reasoning",
            False,
            (1000, 2000, 22),
            id="native-reasoning-keeps-literal-content",
        ),
        pytest.param(
            ["<think>Plan</think>"],
            None,
            True,
            (5000, 5000, 6),
            id="tool-after-inline-reasoning",
        ),
        pytest.param(["<think>Plan</think>"], None, False, None, id="reasoning-without-answer"),
    ],
)
def test_output_timing_follows_the_finalized_answer_boundary(
    monkeypatch: pytest.MonkeyPatch,
    fragments: list[str],
    native: str | None,
    tool: bool,
    answer: tuple[int, int, int] | None,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(output_speed_module, "time", SimpleNamespace(perf_counter=lambda: clock[0]))
    accumulator = StreamingAccumulator()
    accumulator.request_sent()
    if native:
        clock[0] = 0.5
        accumulator.add_delta({"type": "reasoning_delta", "text": native})
    for second, text in enumerate(fragments, 1):
        clock[0] = float(second)
        accumulator.add_delta({"type": "content_delta", "text": text})
    if tool:
        clock[0] = 5
        accumulator.add_delta(
            {
                "type": "tool_call_delta",
                "id": "call_1",
                "name_delta": "read",
                "arguments_delta": "{}",
            }
        )
    accumulator.finalize_assistant_fields()

    timing = accumulator.output_timing
    assert timing is not None
    assert timing["first_token_ms"] == (500 if native else 1000)
    assert timing.get("first_answer_ms") == (answer[0] if answer else None)


def test_stream_usage_reconciles_partial_subsets_against_the_current_total() -> None:
    accumulator = StreamingAccumulator()
    accumulator.add_delta({"type": "usage", "output_tokens": 4})
    accumulator.add_delta({"type": "usage", "reasoning_tokens": 5})
    assert accumulator.usage == {"output_tokens": 4}
    accumulator.add_delta({"type": "usage", "output_tokens": 7})
    assert accumulator.finalize_assistant_fields().usage == {
        "output_tokens": 7,
        "reasoning_tokens": 5,
    }


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": 250, "output_tokens": 80},
        {"reported_cost_usd": 0.0},
        {"output_tokens": 2572},
        {"reasoning_tokens": 12},
        {
            "input_tokens": 250,
            "output_tokens": 80,
            "cache_read_tokens": 200,
            "cache_write_tokens": 30,
            "reasoning_tokens": 50,
        },
        {
            "output_tokens": 5,
            "reported_output_tokens_per_second": 40.0,
            "reported_output_duration_ms": 100.0,
        },
        {
            "reported_output_tokens_per_second": 40.0,
            "reported_output_duration_ms": 100.0,
        },
    ],
    ids=[
        "counts",
        "cost-only",
        "partial",
        "detail-only",
        "token-details",
        "provider-rate-and-window",
        "provider-rate-only",
    ],
)
def test_usage_delta_reaches_the_final_response_without_a_visible_delta(usage: JsonObject) -> None:
    accumulator = StreamingAccumulator()
    accumulator.add_delta({"type": "content_delta", "text": "Hello"})

    visible = accumulator.add_delta({"type": "usage", **usage})
    accumulator.add_delta({"type": "finish", "reason": "stop"})
    fields = accumulator.finalize_assistant_fields()

    assert visible == []
    assert fields.usage == usage
    response = fields.to_response_dict()
    assert response["usage"] == usage
    assert response["terminal_outcome"] == "stop"


def test_usage_keeps_the_last_physical_request_across_partial_snapshots() -> None:
    accumulator = _accumulate(
        {"type": "usage", "input_tokens": 100, "output_tokens": 3, "last_request_usage": {}},
        {"type": "usage", "input_tokens": 210, "last_request_usage": {"input_tokens": 110}},
        {"type": "usage", "output_tokens": 10, "last_request_usage": {"output_tokens": 7}},
    )
    expected = {
        "input_tokens": 210,
        "output_tokens": 10,
        "last_request_usage": {"input_tokens": 110, "output_tokens": 7},
    }
    assert accumulator.usage == expected
    assert accumulator.finalize_assistant_fields().usage == expected
    # A new failed repair starts a new physical attempt, even before it reports Usage.
    accumulator.add_delta({"type": "usage", "input_tokens": 210, "last_request_usage": {}})
    reset_usage = accumulator.usage
    assert reset_usage is not None and reset_usage["last_request_usage"] == {}
    accumulator.add_delta(
        {"type": "usage", "output_tokens": 11, "last_request_usage": {"output_tokens": 1}}
    )
    final_usage = accumulator.finalize_assistant_fields().usage
    assert final_usage is not None and final_usage["last_request_usage"] == {"output_tokens": 1}

    total = 1_000_000_001
    accumulator.add_delta(
        {
            "type": "usage",
            "input_tokens": total,
            "request_token_parts": {"input_tokens": [1_000_000_000, 1]},
            "output_tokens": 2**80,
            "last_request_usage": {"input_tokens": 1, "output_tokens": 2**80},
            "reported_cost_usd": 0.25,
        }
    )
    measured = accumulator.usage
    assert measured is not None and measured["input_tokens"] == total
    assert measured["request_token_parts"] == {"input_tokens": [1_000_000_000, 1]}
    assert measured["output_tokens"] == 11 and measured["reported_cost_usd"] == 0.25
    assert measured["last_request_usage"] == {"input_tokens": 1, "output_tokens": 1}
    accumulator.add_delta({"type": "usage", "last_request_usage": {"output_tokens": 2**80}})
    accumulator.add_delta({"type": "usage", "input_tokens": 2**80})
    assert accumulator.usage == measured


@pytest.mark.parametrize("invalid", [None, [], {"input_tokens": -1}, {"output_tokens": True}])
def test_usage_rejects_invalid_last_request_snapshots(invalid: Any) -> None:
    with pytest.raises(StreamingDeltaError):
        StreamingAccumulator().add_delta(
            {"type": "usage", "input_tokens": 10, "last_request_usage": invalid}
        )


def test_usage_drops_invalid_optional_token_details() -> None:
    fields = _accumulate(
        {
            "type": "usage",
            "input_tokens": 250,
            "output_tokens": 80,
            "cache_read_tokens": None,
            "cache_write_tokens": "bad",
            "reasoning_tokens": -1,
            "reported_output_tokens_per_second": float("inf"),
            "reported_output_duration_ms": True,
        }
    ).finalize_assistant_fields()

    assert fields.usage == {"input_tokens": 250, "output_tokens": 80}


@pytest.mark.parametrize(
    "usage",
    [{"input_tokens": "bad", "output_tokens": 10}, {"input_tokens": 10, "output_tokens": "bad"}],
    ids=["input", "output"],
)
def test_usage_delta_rejects_non_integer_token_counts(usage: JsonObject) -> None:
    with pytest.raises(StreamingDeltaError):
        StreamingAccumulator().add_delta({"type": "usage", **usage})


def test_response_without_usage_delta_carries_no_usage() -> None:
    fields = _accumulate(
        {"type": "content_delta", "text": "Hi"}, {"type": "finish", "reason": "stop"}
    ).finalize_assistant_fields()

    assert fields.usage is None
    assert "usage" not in fields.to_response_dict()


_REPO_ROOT = Path(__file__).resolve().parents[3]
# A completed (non-streaming) Model response is the emergency path: no live
# output, no early Tool Calls, no stall detection. Each use names why it is
# unavoidable; Provider Adapters implement ``send`` and are not callers.
_COMPLETED_RESPONSE_REQUESTS = {
    "core/chat/streaming.py": "stream_model_response: the Provider refused to stream",
    "core/chat/request_runner.py": "Chat fallback: the Provider refused to stream",
    "core/compaction/_model_request.py": "Compaction fallback: the Provider refused to stream",
}


def _passes_model_request(call: ast.Call) -> bool:
    keywords = {keyword.arg for keyword in call.keywords}
    if "model_id" in keywords:
        return True
    # Compaction forwards model_id in **options. Channel and transport
    # sends can unpack options too, so also require the messages argument.
    return None in keywords and (
        "messages" in keywords
        or (
            len(call.args) == 1
            and isinstance(call.args[0], ast.Name)
            and call.args[0].id.endswith("messages")
        )
    )


def test_model_requests_stream_outside_the_documented_fallbacks() -> None:
    callers: list[str] = []
    for package in ("core", "server", "cli"):
        for source_path in (_REPO_ROOT / package).rglob("*.py"):
            relative = source_path.relative_to(_REPO_ROOT).as_posix()
            if relative.startswith("core/providers/"):
                continue
            source = source_path.read_text(encoding="utf-8")
            if ".send(" not in source:
                continue
            for node in ast.walk(ast.parse(source, filename=str(source_path))):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "send"
                    and _passes_model_request(node)
                ):
                    callers.append(relative)

    assert sorted(callers) == sorted(_COMPLETED_RESPONSE_REQUESTS)


class _BreakingStreamAdapter:
    """Streams the given deltas, then raises; ``send`` answers with one text."""

    def __init__(
        self,
        deltas: list[JsonObject],
        error: Exception,
        *,
        close_error: BaseException | None = None,
    ) -> None:
        self.deltas = deltas
        self.error = error
        self.sent = 0
        self.closed = False
        self.yielded = 0
        self.close_error = close_error

    async def stream(self, messages: list[JsonObject], *, model_id: str, **_: Any) -> Any:
        try:
            for delta in self.deltas:
                self.yielded += 1
                yield delta
            raise self.error
        finally:
            self.closed = True
            if self.close_error is not None:
                raise self.close_error

    async def send(self, messages: list[JsonObject], *, model_id: str, **_: Any) -> JsonObject:
        self.sent += 1
        return {"content": "completed"}

    def normalize_response(self, response: JsonObject, *, model_id: str) -> JsonObject:
        return {**response, "tool_calls": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_retired_provider_finishes_only_its_admitted_request(fallback: bool) -> None:
    active = True
    calls = 0

    def check() -> None:
        if not active:
            raise ConfigError("Provider retired")

    class RetiringAdapter(ProviderAdapter):
        @override
        async def aclose(self) -> None:
            pass

        @override
        async def send(
            self, messages: list[JsonObject], *, model_id: str, **kwargs: Any
        ) -> JsonObject:
            raise AssertionError("A retired Provider cannot start fallback")

        @override
        async def stream(self, messages: list[JsonObject], *, model_id: str, **kwargs: Any) -> Any:
            nonlocal active, calls
            calls += 1
            active = False
            if fallback:
                raise ProviderStreamingUnsupportedError("no stream")
            yield {"type": "content_delta", "text": "complete"}
            yield {"type": "finish", "reason": "stop"}

    adapter = RetiringAdapter()
    adapter.bind_availability(check)
    if fallback:
        with pytest.raises(ConfigError, match="retired"):
            await streaming_module.stream_model_response(adapter, [], model_id="m")
    else:
        result = await streaming_module.stream_model_response(adapter, [], model_id="m")
        assert result["content"] == "complete"
    with pytest.raises(ConfigError, match="retired"):
        await streaming_module.stream_model_response(adapter, [], model_id="m")
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [NetworkError("connection reset"), ProviderStreamingUnsupportedError("no stream")],
)
async def test_stream_model_response_falls_back_only_before_any_output(error: Exception) -> None:
    refused = _BreakingStreamAdapter([], ProviderStreamingUnsupportedError("no stream"))
    response = await streaming_module.stream_model_response(refused, [], model_id="m")
    assert (response["content"], refused.sent) == ("completed", 1)

    # Once a Tool Call was handed out, a break never replays or falls back:
    # the caller gets the output so far with exactly the handed-out call.
    handed_out: list[str] = []
    started = _BreakingStreamAdapter(
        [
            _tool_delta('{"a":1}', name="first", id="call_1"),
            _tool_delta("{", name="second", id="call_2"),
        ],
        error,
    )
    with pytest.raises(StreamBrokenAfterToolCallsError) as broken:
        await streaming_module.stream_model_response(
            started,
            [],
            model_id="m",
            on_tool_calls=lambda calls: handed_out.extend(call["id"] for call in calls),
        )
    assert handed_out == ["call_1"]
    assert [call["id"] for call in broken.value.response["tool_calls"]] == ["call_1"]
    assert (broken.value.cause, started.sent) == (error, 0)


@pytest.mark.asyncio
async def test_stream_model_response_reports_usage_before_a_break() -> None:
    reported: list[JsonObject] = []

    def observe(usage: JsonObject) -> None:
        reported.append(usage)
        raise RuntimeError("observer broke")  # Never ends the stream.

    broken = _BreakingStreamAdapter(
        [
            {"type": "usage", "input_tokens": 9},
            {"type": "usage", "input_tokens": 9, "output_tokens": 2},
        ],
        NetworkError("connection reset"),
    )
    with pytest.raises(NetworkError):
        await streaming_module.stream_model_response(broken, [], model_id="m", on_usage=observe)
    assert reported == [{"input_tokens": 9}, {"input_tokens": 9, "output_tokens": 2}]

    failed = ProviderError("Failed after accepting the request")
    failed.failure_usage = {"input_tokens": 18, "reported_cost_usd": 0.02}
    refused = _BreakingStreamAdapter([], ProviderStreamingUnsupportedError("no stream"))
    fallback = SimpleNamespace(stream=refused.stream, send=AsyncMock(side_effect=failed))
    reported.clear()
    with pytest.raises(ProviderError) as caught:
        await streaming_module.stream_model_response(fallback, [], model_id="m", on_usage=observe)
    assert caught.value is failed
    assert reported == [failed.failure_usage]


@pytest.mark.asyncio
async def test_local_buffered_stream_remains_cancellable_between_deltas() -> None:
    buffered_deltas = 0
    closed = False

    async def stream(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal buffered_deltas, closed
        try:
            yield {"type": "usage", "input_tokens": 1}
            for index in range(100):
                buffered_deltas += 1
                yield {"type": "content_delta", "text": f"item {index}; "}
            yield {"type": "finish", "reason": "stop"}
        finally:
            closed = True

    def stop_after_usage(_usage: JsonObject) -> None:
        asyncio.get_running_loop().call_soon(request.cancel)

    request = asyncio.create_task(
        streaming_module.stream_model_response(
            SimpleNamespace(stream=stream, local_endpoint=True),
            [],
            model_id="local",
            on_usage=stop_after_usage,
        )
    )
    with pytest.raises(asyncio.CancelledError):
        await request
    assert buffered_deltas == 0
    assert closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        NetworkError("connection reset"),
        ProviderTimeoutError("request timed out"),
        streaming_module.StreamingChunkTimeoutError("stream stalled"),
        streaming_module.StreamingProgressTimeoutError("progress stalled"),
        ProviderError("request refused", retryable=False),
    ],
)
async def test_stream_model_response_keeps_completed_output_after_transport_failure(
    error: Exception,
) -> None:
    handed_out: list[str] = []
    adapter = _BreakingStreamAdapter(
        [
            {"type": "content_delta", "text": "Completed answer"},
            _tool_delta('{"a":1}', name="first", id="call_1"),
            {"type": "usage", "input_tokens": 9, "output_tokens": 2},
            {"type": "finish", "reason": "tool_calls"},
        ],
        error,
    )
    request = streaming_module.stream_model_response(
        adapter,
        [],
        model_id="m",
        on_tool_calls=lambda calls: handed_out.extend(call["id"] for call in calls),
    )
    if isinstance(error, ProviderError) and not isinstance(error, ProviderTimeoutError):
        with pytest.raises(StreamBrokenAfterToolCallsError) as broken:
            await request
        assert broken.value.cause is error
    else:
        response = await request
        assert response["content"] == "Completed answer"
        assert response["terminal_outcome"] == "tool_calls"
        assert response["usage"] == {"input_tokens": 9, "output_tokens": 2}
        assert [call["id"] for call in response["tool_calls"]] == ["call_1"]
    assert handed_out == ["call_1"]
    assert adapter.closed
    assert adapter.sent == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "close_error", [None, NetworkError("transport cleanup failed"), asyncio.CancelledError()]
)
async def test_stream_model_response_preserves_tool_callback_failure_after_finish(
    close_error: BaseException | None,
) -> None:
    error = NetworkError("tool delivery failed")
    adapter = _BreakingStreamAdapter(
        [
            _tool_delta('{"a":1}', name="first", id="call_1"),
            {"type": "finish", "reason": "tool_calls"},
        ],
        AssertionError("continued after a failed callback"),
        close_error=close_error,
    )
    source = adapter.stream([], model_id="m")

    def reject_calls(calls: list[JsonObject]) -> None:
        assert [call["id"] for call in calls] == ["call_1"]
        raise error

    try:
        with pytest.raises(StreamBrokenAfterToolCallsError) as broken:
            await streaming_module.stream_model_response(
                SimpleNamespace(stream=lambda *_args, **_kwargs: source),
                [],
                model_id="m",
                on_tool_calls=reject_calls,
            )
        assert broken.value.cause is error
        assert [call["id"] for call in broken.value.response["tool_calls"]] == ["call_1"]
        assert adapter.closed
    finally:
        await source.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_cancelled", [False, True])
@pytest.mark.parametrize("failed", [False, True])
async def test_stream_cleanup_distinguishes_caller_cancellation(
    caller_cancelled: bool,
    failed: bool,
) -> None:
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = False

    class ClosingSource:
        def __init__(self) -> None:
            self.deltas = iter(
                [
                    {"type": "content_delta", "text": "Complete answer"},
                    {"type": "finish", "reason": "stop"},
                ]
            )

        def __aiter__(self) -> ClosingSource:
            return self

        async def __anext__(self) -> JsonObject:
            if failed:
                raise NetworkError("connection reset")
            if (delta := next(self.deltas, None)) is None:
                raise StopAsyncIteration
            return delta

        async def aclose(self) -> None:
            nonlocal closed
            closing.set()
            try:
                await release.wait()
            finally:
                closed = True
            if not caller_cancelled:
                raise asyncio.CancelledError

    source = ClosingSource()
    request = asyncio.create_task(
        streaming_module.stream_model_response(
            SimpleNamespace(stream=lambda *_args, **_kwargs: source), [], model_id="m"
        )
    )
    await closing.wait()
    if caller_cancelled:
        request.cancel()
    release.set()
    if caller_cancelled:
        with pytest.raises(asyncio.CancelledError):
            await request
    elif failed:
        with pytest.raises(NetworkError):
            await request
    else:
        response = await request
        assert response["content"] == "Complete answer"
        assert response["terminal_outcome"] == "stop"
    assert closed


@pytest.mark.asyncio
@pytest.mark.parametrize("started_tool", [False, True])
@pytest.mark.parametrize(
    "close_error", [None, NetworkError("transport cleanup failed"), asyncio.CancelledError()]
)
@pytest.mark.parametrize(
    ("reported_output", "observer_failure"), [(4_000, False), (None, False), (None, True)]
)
async def test_stream_model_response_stops_repetition_and_closes_the_transport(
    started_tool: bool,
    close_error: BaseException | None,
    reported_output: int | None,
    observer_failure: bool,
) -> None:
    handed_out: list[str] = []
    reported: list[JsonObject] = []

    def observe(usage: JsonObject) -> None:
        reported.append(usage)
        if observer_failure:
            raise RuntimeError("usage observer failed")

    prefix = "Useful findings before the damaged output. [boundary]"
    deltas = [_tool_delta('{"a":1}', name="first", id="call_1")] if started_tool else []
    usage_delta: JsonObject = {"type": "usage", "input_tokens": 9}
    if reported_output is not None:
        usage_delta["output_tokens"] = reported_output
    deltas.extend(
        [
            {"type": "content_delta", "text": prefix},
            usage_delta,
            *[
                {"type": "content_delta", "text": "Repeated paragraph without progress. " * 100}
                for _ in range(20)
            ],
        ]
    )
    adapter = _BreakingStreamAdapter(
        deltas,
        AssertionError("read past the repetition guard"),
        close_error=close_error,
    )

    with pytest.raises(
        StreamBrokenAfterToolCallsError
        if started_tool
        else asyncio.CancelledError
        if isinstance(close_error, asyncio.CancelledError)
        else StreamingRepetitionError
    ) as failure:
        await streaming_module.stream_model_response(
            adapter,
            [],
            model_id="m",
            on_tool_calls=lambda calls: handed_out.extend(call["id"] for call in calls),
            on_usage=observe,
        )

    assert adapter.closed
    assert adapter.yielded < len(deltas)
    assert adapter.sent == 0
    assert handed_out == (["call_1"] if started_tool else [])
    assert reported[-1]["input_tokens"] == 9
    if reported_output is not None:
        assert all(
            usage == {"input_tokens": 9, "output_tokens": reported_output} for usage in reported
        )
    else:
        assert reported[0] == {"input_tokens": 9}
        assert reported[-1]["output_tokens"] > 100  # Includes the removed generation.
        assert reported[-1]["output_tokens_estimated"] is True
        assert reported[-1]["estimated"] is True
    if started_tool:
        assert isinstance(failure.value, StreamBrokenAfterToolCallsError)
        assert isinstance(failure.value.cause, StreamingRepetitionError)
        assert failure.value.response["content"] == prefix
        assert failure.value.response["usage"] == reported[-1]
        assert [call["id"] for call in failure.value.response["tool_calls"]] == ["call_1"]
