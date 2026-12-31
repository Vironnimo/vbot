"""Offline verification of the xAI Grok Voice wire against the verified wire facts."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from types import SimpleNamespace
from typing import Any, override

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Response

from core.model_tasks._live_wire import (
    PlaybackReceipt,
    WireAudio,
    WireCaption,
    WireClosed,
    WirePlaybackClear,
    WireProblem,
    WireSendError,
    WireStarted,
    WireToolCall,
    WireUsage,
    relay_media,
)
from core.model_tasks._live_xai import XaiLiveWire, open_xai_live_wire
from core.model_tasks._live_xai_session import XaiSession
from core.model_tasks.model_tasks import parse_task_model_target_id
from core.model_tasks.task_execution import task_usage
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
)
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.providers.token_getter import StaticTokenGetter
from tests.core.model_tasks.model_tasks_test_support import task_http_transport

TARGET = "xai/grok-voice-think-fast-2.0::subscription"
INSTRUCTIONS = "Talk with the user."


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


REQUEST_TOOL = {
    "name": "vbot_request",
    "description": "Ask vBot.",
    "parameters": _object({"request": {"type": "string"}}),
}
TOOLS = [
    {"name": "overview", "description": "What runs.", "parameters": _object({})},
    {
        "name": "open",
        "description": "Show something.",
        "parameters": _object({"target": {"type": "string"}}),
    },
]
ONE_SECOND = 48_000  # bytes of PCM16 mono 24 kHz
_SPEECH_STARTED = {"type": "input_audio_buffer.speech_started", "item_id": "u1"}


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _session(*, clock: Clock | None = None) -> XaiSession:
    session = XaiSession(
        tools=[*TOOLS, REQUEST_TOOL], clock=clock or Clock(), wall_clock=lambda: 1000.0
    )
    session.receive({"type": "session.updated", "session": {}})
    session.playback(PlaybackReceipt(0, 0, enabled=True))
    return session


def _audio(item: str, response: str, size: int, kind: str = "response.output_audio.delta") -> dict:
    delta = base64.b64encode(bytes(size)).decode("ascii")
    return {"type": kind, "item_id": item, "response_id": response, "delta": delta}


def _created(response: str) -> dict:
    return {"type": "response.created", "response": {"id": response, "status": "in_progress"}}


def _done(response: str, status: str = "completed", **extra: Any) -> dict:
    return {"type": "response.done", "response": {"id": response, "status": status, **extra}}


def _call(response: str, call_id: str, name: str = "vbot_request", arguments: Any = None) -> dict:
    return {
        "type": "response.function_call_arguments.done",
        "response_id": response,
        "item_id": f"item_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps({"request": "Open the terminals"})
        if arguments is None
        else arguments,
    }


def _types(commands: list[dict]) -> list[str]:
    return [command["type"] for command in commands]


def _creates(commands: list[dict]) -> list[dict]:
    return [command for command in commands if command["type"] == "response.create"]


def _outputs(commands: list[dict]) -> dict[str, Any]:
    """Function call outputs by call id: decoded JSON, or the plain text."""
    return {
        command["item"]["call_id"]: _decoded(command["item"]["output"])
        for command in commands
        if command["type"] == "conversation.item.create"
        and command["item"]["type"] == "function_call_output"
    }


def _decoded(output: str) -> Any:
    try:
        return json.loads(output)
    except ValueError:
        return output


# -- session setup -----------------------------------------------------------


def test_session_update_configures_voice_vad_audio_transcription_and_flat_tools():
    update = XaiSession(tools=[*TOOLS, REQUEST_TOOL]).configure(INSTRUCTIONS, "eve")

    assert update == {
        "type": "session.update",
        "session": {
            "instructions": INSTRUCTIONS,
            "voice": "eve",
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.85,
                "prefix_padding_ms": 333,
                "silence_duration_ms": 500,
            },
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "transcription": {"model": "grok-transcribe"},
                },
                "output": {"format": {"type": "audio/pcm", "rate": 24000}},
            },
            "tools": [{"type": "function", **tool} for tool in [*TOOLS, REQUEST_TOOL]],
        },
    }
    assert all("strict" not in tool for tool in update["session"]["tools"])
    assert "voice" not in XaiSession(tools=TOOLS).configure(INSTRUCTIONS, None)["session"]


def test_session_starts_on_session_updated_and_drops_audio_before():
    session = XaiSession(tools=[REQUEST_TOOL], clock=Clock(), wall_clock=lambda: 1000.0)

    assert session.audio(b"\x01\x00") == []
    step = session.receive({"type": "session.updated", "session": {}})
    again = session.receive({"type": "session.updated", "session": {}})

    assert step.events == [WireStarted(expires_at=1000.0 + 7200)]
    assert again.events == []
    assert session.audio(b"\x01\x00") == [
        {"type": "input_audio_buffer.append", "audio": base64.b64encode(b"\x01\x00").decode()}
    ]
    assert session.audio(b"") == []


# -- captions ----------------------------------------------------------------


def test_assistant_captions_stream_and_finish_once_across_duplicate_event_names():
    session = _session()
    session.receive(_created("r1"))
    events: list[Any] = []
    for event in (
        {
            "type": "response.output_audio_transcript.delta",
            "response_id": "r1",
            "item_id": "a1",
            "delta": "Opening",
        },
        {"type": "response.text.delta", "response_id": "r1", "item_id": "a1", "delta": " ignored"},
        {"type": "response.text.done", "response_id": "r1", "item_id": "a1", "text": "wrong"},
        {
            "type": "response.output_audio_transcript.delta",
            "response_id": "r1",
            "item_id": "a1",
            "delta": " now.",
        },
        {
            "type": "response.output_audio_transcript.done",
            "response_id": "r1",
            "item_id": "a1",
            "transcript": "Opening now!",
        },
        {"type": "response.text.done", "response_id": "r1", "item_id": "a1", "text": "late"},
    ):
        events.extend(session.receive(event).events)

    assert events == [
        WireCaption("assistant", "Opening", final=False),
        WireCaption("assistant", "Opening now.", final=False),
        WireCaption("assistant", "Opening now!", final=True),
    ]


def test_user_snapshots_replace_each_other_and_finish_once_on_the_completed_status():
    session = _session()
    events: list[Any] = []
    for event in (
        {
            "type": "conversation.item.input_audio_transcription.updated",
            "item_id": "u1",
            "transcript": "Please open the terminal.",
        },
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "u1",
            "transcript": "Please open the terminal.",
            "status": "in_progress",
        },
        {
            "type": "conversation.item.input_audio_transcription.updated",
            "item_id": "u1",
            "transcript": "Please open the terminals view.",
        },
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "u1",
            "transcript": "Please open the terminals view.",
            "status": "completed",
        },
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "u1",
            "transcript": "Please open the terminals view.",
            "status": "completed",
        },
    ):
        events.extend(session.receive(event).events)

    assert events == [
        WireCaption("user", "Please open the terminal.", final=False),
        WireCaption("user", "Please open the terminals view.", final=False),
        WireCaption("user", "Please open the terminals view.", final=True),
    ]


@pytest.mark.parametrize("partial", ["First", ""])
def test_open_user_turns_finish_at_a_new_user_item_the_response_end_or_the_call_end(partial):
    session = _session()
    snapshot = "conversation.item.input_audio_transcription.updated"
    session.receive({"type": snapshot, "item_id": "u1", "transcript": partial})
    added = session.receive(
        {"type": "conversation.item.added", "item": {"id": "u2", "type": "message", "role": "user"}}
    )
    session.receive({"type": snapshot, "item_id": "u2", "transcript": "Second"})
    session.receive(_created("r1"))
    done = session.receive(_done("r1"))
    session.receive({"type": snapshot, "item_id": "u3", "transcript": "Third"})

    final = {"type": "conversation.item.input_audio_transcription.completed", "status": "completed"}
    late = {**final, "item_id": "u1", "transcript": "Corrected"}
    assert session.receive(late).events == [
        WireCaption(
            "user", "Corrected", final=True, turn=1, correction=bool(partial), late=not partial
        )
    ]
    assert not session.receive(late).events
    assert not session.receive({"type": snapshot, "item_id": "u1", "transcript": "Old"}).events
    assert not session.receive({**final, "item_id": "u2", "transcript": "Second"}).events
    assert added.events == [WireCaption("user", partial, final=True, turn=1)]
    assert WireCaption("user", "Second", final=True, turn=2) in done.events
    assert session.finish() == [
        WireCaption("user", "Third", final=True, turn=3),
        WireClosed(reason=None, usage=None, confirmed=False),
    ]


def test_an_announcement_item_does_not_finish_the_open_user_turn():
    session = _session()
    session.receive(
        {
            "type": "conversation.item.input_audio_transcription.updated",
            "item_id": "u1",
            "transcript": "Open the",
        }
    )
    session.announce("vBot update: {}")

    added = session.receive(
        {
            "type": "conversation.item.added",
            "item": {
                "id": "n1",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "vBot update: {}"}],
            },
        }
    )

    assert added.events == []
    assert session.finish() == [
        WireCaption("user", "Open the", final=True, turn=1),
        WireClosed(reason=None, usage=None, confirmed=False),
    ]


# -- Tool calls -------------------------------------------------


def test_completed_calls_run_once_and_results_return_as_tool_output():
    session = _session()
    session.receive(_created("r1"))
    session.receive(_call("r1", "c1"))
    session.receive(
        {
            "type": "response.output_item.done",
            "response_id": "r1",
            "item": {
                "type": "function_call",
                "call_id": "c1",
                "name": "vbot_request",
                "arguments": json.dumps({"request": "Open the terminals"}),
            },
        }
    )
    done = session.receive(
        _done(
            "r1",
            output=[
                {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "vbot_request",
                    "arguments": json.dumps({"request": "Open the terminals"}),
                }
            ],
        )
    )

    assert done.events == [
        WireToolCall(call_id="c1", name="vbot_request", arguments={"request": "Open the terminals"})
    ]
    assert _creates(done.commands) == []
    commands = session.deliver("c1", "The terminals view is open.")
    assert _outputs(commands) == {"c1": "The terminals view is open."}
    assert _types(commands) == ["conversation.item.create", "response.create"]
    assert session.deliver("c1", "again") == []
    # A replay of an old response must not repeat an action in a long call.
    for index in range(300):
        response, call = f"later-{index}", f"call-{index}"
        session.receive(_created(response))
        session.receive(_call(response, call))
        session.receive(_done(response))
        session.deliver(call, "Done.")
    session.receive(_created("r1"))
    session.receive(_call("r1", "c1"))
    assert session.receive(_done("r1")).events == []


def test_call_snapshots_fill_gaps_but_never_choose_between_conflicting_effects():
    session = _session()
    session.receive(_created("r"))
    args = {"target": "West"}
    final = {"type": "function_call", "name": "open", "arguments": args}
    for call_id in ("item", "done", "target", "name", "missing"):
        first = _call("r", call_id, "open", json.dumps(args))
        if call_id == "item":
            del first["name"]
        if call_id in {"done", "missing"}:
            del first["arguments"]
        session.receive(first)
    session.receive(
        {
            "type": "response.output_item.done",
            "response_id": "r",
            "item": {**final, "call_id": "item"},
        }
    )
    session.receive(_call("r", "duplicate", "open", '{"target":"East","target":"West"}'))
    step = session.receive(
        _done(
            "r",
            output=[
                {"type": "function_call", "call_id": "item", "name": "", "arguments": ""},
                {**final, "call_id": "done"},
                {**final, "call_id": "target", "arguments": {"target": "East"}},
                {**final, "call_id": "name", "name": "stop"},
            ],
        )
    )
    assert step.events == [WireToolCall("item", "open", args), WireToolCall("done", "open", args)]
    assert set(_outputs(step.commands)) == {"target", "name", "missing", "duplicate"}
    assert not _creates(step.commands)
    assert not _creates(session.deliver("item", "ok"))
    assert len(_creates(session.deliver("done", "ok"))) == 1


@pytest.mark.parametrize(
    ("events", "status"),
    [
        ([_call("r1", "c1")], "cancelled"),
        # The user talked over the response; a late completion keeps it interrupted.
        ([_audio("a1", "r1", 100), _call("r1", "c1"), _SPEECH_STARTED], "completed"),
        ([_audio("a1", "r1", 100), _SPEECH_STARTED, _call("r1", "c1")], "completed"),
    ],
    ids=["cancelled", "call_before_barge_in", "call_after_barge_in"],
)
def test_calls_of_an_interrupted_response_never_run_and_get_an_output(events, status):
    session = _session()
    session.receive(_created("r1"))
    for event in events:
        session.receive(event)
    done = session.receive(_done("r1", status=status))

    assert done.events == []
    assert _outputs(done.commands)["c1"] == (
        "Error (interrupted): The call was interrupted before it started; nothing was done. "
        "Call it again if the user still wants it."
    )
    assert _creates(done.commands) == []
    assert session.deliver("c1", "late") == []


@pytest.mark.parametrize("pending", ["buffered-call", "pending-response", "speech-ended"])
def test_focus_change_interrupts_old_responses_without_losing_the_new_announcement(
    pending: str,
) -> None:
    clock = Clock()
    session = _session(clock=clock)
    if pending == "pending-response":
        assert _creates(session.announce("Old update"))
    elif pending == "speech-ended":
        session.receive(_SPEECH_STARTED)
        session.receive({"type": "input_audio_buffer.speech_stopped"})
    else:
        session.receive(_created("old"))
        session.receive(_call("old", "c1"))

    session.focus_changed()
    session.announce("New selection")
    if pending == "pending-response":
        # An acknowledgement after the timeout may still name the old response.
        clock.now += 6
        assert _creates(session.tick())
    if pending != "buffered-call":
        session.receive(_created("old"))
        session.receive(_call("old", "c1"))
    done = session.receive(_done("old"))

    assert not done.events
    assert set(_outputs(done.commands)) == {"c1"}
    assert len(_creates(done.commands)) == 1
    session.receive(_created("new"))
    session.receive(_call("new", "c2", "live_session", {"action": "status"}))
    assert session.receive(_done("new")).events == [
        WireToolCall("c2", "live_session", {"action": "status"})
    ]


def test_every_call_goes_to_the_call_as_written_and_returns_its_text():
    session = _session()
    session.receive(_created("r1"))
    session.receive(_call("r1", "c1", name="overview", arguments=json.dumps({})))
    session.receive(_call("r1", "c2", name="status", arguments="{broken"))
    session.receive(_call("r1", "c3", name="functions.vbot_request"))
    done = session.receive(_done("r1"))

    # The call prepares names and arguments; undecodable text stays as it came.
    assert [(event.call_id, event.name, event.arguments) for event in done.events] == [
        ("c1", "overview", {}),
        ("c2", "status", "{broken"),
        ("c3", "functions.vbot_request", {"request": "Open the terminals"}),
    ]
    session.deliver("c2", "Error (invalid_arguments): The arguments are not one JSON object.")
    session.deliver("c3", "Error (unknown_tool): There is no Tool called status.")
    commands = session.deliver("c1", "Agents: Main, Coder.")
    assert _outputs(commands) == {"c1": "Agents: Main, Coder."}


# -- response gate -------------------------------------------------------------


def test_results_wait_for_the_active_response_and_coalesce_into_one_create():
    session = _session()
    session.receive(_created("r1"))
    session.receive(_call("r1", "c1"))
    session.receive(_done("r1"))
    session.receive(_created("r2"))

    first = session.deliver("c1", "Done.")
    announced = session.announce('vBot update: {"run": "completed"}')
    finished = session.receive(_done("r2"))

    assert _creates(first) == [] and _creates(announced) == []
    assert announced[0]["item"] == {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": 'vBot update: {"run": "completed"}'}],
    }
    assert _creates(finished.commands) == [{"type": "response.create", "event_id": "vbot_rc_1"}]


def test_a_response_created_after_an_addition_covers_it():
    session = _session()
    session.receive({"type": "input_audio_buffer.speech_started", "item_id": "u1"})
    session.announce("vBot update: {}")
    session.receive({"type": "input_audio_buffer.speech_stopped", "item_id": "u1"})
    session.receive(_created("r1"))
    done = session.receive(_done("r1"))

    assert _creates(done.commands) == []
    assert session.tick() == []


def test_user_speech_blocks_speaking_until_it_stops():
    session = _session()
    session.receive({"type": "input_audio_buffer.speech_started", "item_id": "u1"})

    assert _creates(session.announce("vBot update: {}")) == []
    stopped = session.receive({"type": "input_audio_buffer.speech_stopped", "item_id": "u1"})
    assert _creates(stopped.commands) == [{"type": "response.create", "event_id": "vbot_rc_1"}]


def test_every_call_of_the_last_completed_response_needs_its_output_first():
    session = _session()
    session.receive(_created("r1"))
    session.receive(_call("r1", "c1"))
    session.receive(_call("r1", "c2"))
    session.receive(_done("r1"))

    assert _creates(session.deliver("c1", "one")) == []
    assert _creates(session.announce("vBot update: {}")) == []
    assert _creates(session.deliver("c2", "two")) == [
        {"type": "response.create", "event_id": "vbot_rc_1"}
    ]


def test_speaking_waits_for_reported_playback_not_elapsed_wall_time():
    clock = Clock()
    session = _session(clock=clock)
    session.receive(_created("r1"))
    session.receive(_audio("a1", "r1", ONE_SECOND))
    # Reports cannot confirm audio the Provider has not produced yet.
    session.playback(PlaybackReceipt(1, 0xFFFFFFFF, enabled=True))
    session.receive(_audio("a1", "r1", ONE_SECOND))
    session.receive(_call("r1", "c1"))
    session.receive(_done("r1"))

    assert _creates(session.deliver("c1", "Done.")) == []
    assert session.next_deadline() is None
    clock.now += 200
    assert session.tick() == []
    assert session.playback(PlaybackReceipt(1, 24_000, enabled=True)).commands == []
    assert session.playback(PlaybackReceipt(1, 48_000, enabled=True)).commands == [
        {"type": "response.create", "event_id": "vbot_rc_1"}
    ]


def test_an_unanswered_create_is_retried_once_then_dropped():
    clock = Clock()
    session = _session(clock=clock)

    assert _creates(session.announce("vBot update: {}")) != []
    assert _creates(session.announce("vBot update: {}")) == []
    clock.now += 5.0
    assert session.tick() == [{"type": "response.create", "event_id": "vbot_rc_2"}]
    clock.now += 5.0
    assert session.tick() == []
    assert session.next_deadline() is None


@pytest.mark.parametrize("late_update", [True, False])
def test_active_response_errors_wait_for_that_response_and_benign_errors_stay_silent(late_update):
    clock = Clock()
    session = _session(clock=clock)
    session.announce("vBot update: {}")

    busy = session.receive(
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "Conversation already has an active response",
            },
        }
    )
    benign = [
        session.receive(
            {
                "type": "error",
                "error": {
                    "code": "response_cancel_not_active",
                    "message": "no active response found",
                },
            }
        ),
        session.receive(
            {
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "Audio truncation failed"},
            }
        ),
    ]

    assert busy.events == [] and _creates(busy.commands) == []
    assert all(step.events == [] for step in benign)
    assert session.tick() == []
    if late_update:
        assert not _creates(session.announce("second"))
    # The unseen response cannot have spoken an update sent after the error.
    assert not _creates(session.receive(_created("resp_unseen")).commands)
    commands = session.receive(_done("resp_unseen")).commands
    if not late_update:
        assert not _creates(commands)
        commands = session.announce("second")
    assert _creates(commands) == [{"type": "response.create", "event_id": "vbot_rc_2"}]


@pytest.mark.parametrize(
    "message", ["failed", "Please truncate the request.", "Audio truncation failed"]
)
def test_a_refused_create_is_reported_and_not_repeated(message):
    clock = Clock()
    session = _session(clock=clock)
    session.announce("vBot update: {}")

    refused = session.receive(
        {
            "type": "error",
            "error": {
                "type": "internal_error",
                "code": "server_error",
                "message": message,
                "event_id": "vbot_rc_1",
            },
        }
    )

    assert refused.events == [WireProblem(code="server_error", message=message)]
    clock.now += 10
    assert session.tick() == []


@pytest.mark.parametrize("before_ack", [True, False])
def test_a_failed_response_reports_once_and_only_new_additions_trigger_a_create(before_ack):
    session = _session()
    session.announce("first")
    session.receive(_created("r"))
    failed = session.receive(_done("r", "failed"))
    assert len(failed.events) == 1 and isinstance(failed.events[0], WireProblem)
    assert not failed.commands and session.next_deadline() is None
    assert not session.receive(_done("r", "failed")).events
    assert len(_creates(session.announce("second"))) == 1
    if before_ack:
        assert not _creates(session.announce("third"))
    session.receive(_created("s"))
    if not before_ack:
        assert not _creates(session.announce("third"))
    assert len(_creates(session.receive(_done("s", "failed")).commands)) == 1
    session.receive(_created("t"))
    assert not _creates(session.receive(_done("t")).commands)
    assert session.next_deadline() is None


def test_a_stalled_response_stops_blocking_the_gate():
    clock = Clock()
    session = _session(clock=clock)
    session.receive(_created("r1"))
    session.receive(_audio("a1", "r1", 100))
    session.playback(PlaybackReceipt(1, 50, enabled=True))

    assert _creates(session.announce("vBot update: {}")) == []
    clock.now += 30.0
    assert session.tick() == [{"type": "response.create", "event_id": "vbot_rc_1"}]


# -- audio and barge-in --------------------------------------------------------


def test_audio_is_forwarded_once_per_item_across_duplicate_event_names():
    session = _session()
    session.receive(_created("r1"))

    first = session.receive(_audio("a1", "r1", 4))
    duplicate = session.receive(_audio("a1", "r1", 4, kind="response.audio.delta"))
    invalid = session.receive(
        {
            "type": "response.output_audio.delta",
            "item_id": "a1",
            "response_id": "r1",
            "delta": "***",
        }
    )

    assert first.events == [WireAudio(item_id="a1", pcm=bytes(4))]
    assert duplicate.events == [] and invalid.events == []


def test_barge_in_clears_playback_truncates_at_the_played_audio_and_fences_the_response():
    clock = Clock()
    session = _session(clock=clock)
    session.receive(_created("r1"))
    session.receive(
        {
            "type": "response.output_audio_transcript.delta",
            "response_id": "r1",
            "item_id": "a1",
            "delta": "The terminals view is open. Two Codex terminals",
        }
    )
    session.receive(_audio("a1", "r1", 3 * ONE_SECOND))
    clock.now += 1.25

    step = session.receive({"type": "input_audio_buffer.speech_started", "item_id": "u2"})
    late = [
        session.receive(_audio("a1", "r1", 100)),
        session.receive(
            {
                "type": "response.output_audio_transcript.done",
                "response_id": "r1",
                "item_id": "a1",
                "transcript": "whole text",
            }
        ),
    ]

    assert step.events == [
        WireCaption("assistant", "The terminals view is open. Two Codex terminals", final=True),
        WirePlaybackClear(2),
    ]
    assert step.commands == []
    # The playback clock differs from wire receipt; the final clear receipt
    # says only 500 ms were rendered, even though 1250 ms elapsed.
    confirmed = session.playback(PlaybackReceipt(1, 12_000, enabled=True, cleared=True))
    assert confirmed.commands == [
        {
            "type": "conversation.item.truncate",
            "item_id": "a1",
            "content_index": 0,
            "audio_end_ms": 500,
        }
    ]
    assert all(result.events == [] for result in late)


@pytest.mark.parametrize("played", [0, 24_000])
def test_barge_in_removes_unheard_audio_but_preserves_fully_played_items(played):
    clock = Clock()
    session = _session(clock=clock)
    session.receive(_created("r1"))
    session.receive(_audio("a1", "r1", ONE_SECOND))
    session.receive(_done("r1"))
    session.playback(PlaybackReceipt(1, played, enabled=True))
    clearing = session.receive(_SPEECH_STARTED)
    assert clearing.events == [WirePlaybackClear(2)]
    clock.now += 0.5  # The lost owner cannot supply a final receipt.
    if not played:
        assert session.next_deadline() == clock.now
    commands = session.tick()
    assert commands == (
        []
        if played
        else [
            {
                "type": "conversation.item.truncate",
                "item_id": "a1",
                "content_index": 0,
                "audio_end_ms": 0,
            }
        ]
    )


def test_barge_in_abandons_a_silent_response_so_the_gate_never_waits_for_it():
    session = _session()
    session.receive(_created("r1"))
    session.receive({"type": "input_audio_buffer.speech_started", "item_id": "u1"})
    session.receive({"type": "input_audio_buffer.speech_stopped", "item_id": "u1"})

    assert _creates(session.announce("vBot update: {}")) == [
        {"type": "response.create", "event_id": "vbot_rc_1"}
    ]


def test_playback_receipts_map_to_each_item_and_old_generations_cannot_resume_audio():
    session = _session()
    session.receive(_created("r1"))
    first = session.receive(_audio("a1", "r1", ONE_SECOND))
    second = session.receive(_audio("a2", "r1", ONE_SECOND))
    session.receive(_done("r1"))
    assert first.events[0].start_samples == 0
    assert second.events[0].start_samples == 24_000
    session.playback(PlaybackReceipt(1, 30_000, enabled=True))

    muted = session.playback(PlaybackReceipt(1, 12_000, enabled=False, cleared=True))
    assert muted.events == [WirePlaybackClear(2)]
    assert muted.commands == [
        {
            "type": "conversation.item.truncate",
            "item_id": "a2",
            "content_index": 0,
            "audio_end_ms": 250,
        }
    ]
    session.playback(PlaybackReceipt(1, 48_000, enabled=True, cleared=True))
    session.receive(_created("r2"))
    assert session.receive(_audio("a3", "r2", ONE_SECOND)).events == []
    hidden = session.receive(_done("r2"))
    assert hidden.events == [WirePlaybackClear(3)]
    assert hidden.commands == [
        {
            "type": "conversation.item.truncate",
            "item_id": "a3",
            "content_index": 0,
            "audio_end_ms": 0,
        }
    ]
    session.playback(PlaybackReceipt(3, 0, enabled=True))
    session.receive(_created("r3"))
    resumed = session.receive(_audio("a4", "r3", 100))
    assert resumed.events == [WireAudio("a4", bytes(100), generation=3, start_samples=0)]


def test_disconnected_playback_preserves_only_its_confirmed_prefix_and_does_not_cancel_tools():
    session = _session()
    session.receive(_created("r1"))
    session.receive(_audio("a1", "r1", ONE_SECOND))
    session.playback(PlaybackReceipt(1, 6000, enabled=True))
    lost = session.playback(PlaybackReceipt(0, 0, enabled=False, cleared=True))
    assert lost.commands[0]["audio_end_ms"] == 250
    # Generation can continue at the Provider while playback is disabled;
    # a Tool still runs, while its unseen speech retains the original cut.
    assert session.receive(_audio("a1", "r1", ONE_SECOND)).events == []
    session.receive(_call("r1", "c1"))
    done = session.receive(_done("r1"))
    assert done.commands[0]["audio_end_ms"] == 250
    assert any(isinstance(event, WireToolCall) for event in done.events)


# -- close and usage -----------------------------------------------------------


def test_max_duration_closes_the_socket_and_confirms_the_close():
    session = _session()
    step = session.receive({"type": "error", "error": {"type": "max_duration", "message": "x"}})

    assert step.close and step.events == []
    assert session.finish()[-1] == WireClosed(reason="max_duration", usage=None, confirmed=True)


def test_a_rejected_setup_is_a_problem_that_ends_the_call():
    session = XaiSession(tools=[REQUEST_TOOL])
    step = session.receive(
        {"type": "error", "error": {"type": "invalid_request_error", "message": "Input truncated."}}
    )

    assert step.close
    assert step.events == [WireProblem(code="invalid_request_error", message="Input truncated.")]


def test_usage_accumulates_numeric_counts_and_ignores_empty_usage():
    session = _session()
    session.receive(_created("r1"))
    empty = session.receive(_done("r1", usage={}))
    session.receive(_created("r2"))
    counted = session.receive(
        _done("r2", usage={"input_tokens": 3, "output_tokens": 5, "cache_read_tokens": 4})
    )
    duplicate = session.receive(_done("r2", usage={"input_tokens": 3, "output_tokens": 5}))
    assert duplicate.events == []
    assert (
        session.receive(
            {
                "type": "response.done",
                "response_id": "r2",
                "response": {
                    "usage": {"input_tokens": 3, "output_tokens": 5},
                },
            }
        ).events
        == []
    )
    assert session.finish()[-1].usage == {"input_tokens": 3, "output_tokens": 5}
    session.receive(_created("r3"))
    again = session.receive(_done("r3", usage={"input_tokens": 1, "details": {"x": 1}}))

    assert empty.events == []
    assert counted.events == [WireUsage({"input_tokens": 3, "output_tokens": 5})]
    assert again.events == [WireUsage({"input_tokens": 4, "output_tokens": 5})]
    # Remember counted responses for the whole call, beyond the recent-event cache.
    for index in range(300):
        session.receive(_done(f"empty-{index}", usage={}))
    assert session.receive(_done("r2", usage={"input_tokens": 3, "output_tokens": 5})).events == []
    assert session.finish()[-1].usage == {"input_tokens": 4, "output_tokens": 5}
    for index, count in enumerate((1_000_000_001, 1_000_000_000, 6)):
        session.receive(_done(f"later-{index}", usage={"input_tokens": count, "cost": 0.25}))
    usage = session.finish()[-1].usage
    assert usage is not None
    assert task_usage(usage) == {
        "input_tokens": 1_000_000_010,
        "output_tokens": 5,
        "reported_cost_usd": 0.75,
        "request_token_parts": {"input_tokens": [4, 1_000_000_000, 6]},
    }


# -- socket wire ---------------------------------------------------------------


class FakeSocket:
    """A realtime WebSocket fed from a queue of frames; ``None`` ends it."""

    def __init__(self, frames: list[Any] | None = None) -> None:
        self.frames: asyncio.Queue[Any] = asyncio.Queue()
        for frame in frames or []:
            self.push(frame)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def push(self, frame: Any) -> None:
        self.frames.put_nowait(frame)

    def __aiter__(self) -> FakeSocket:
        return self

    async def __anext__(self) -> Any:
        frame = await self.frames.get()
        if frame is None or self.closed:
            raise ConnectionClosedError(None, None)
        return frame if isinstance(frame, str | bytes) else json.dumps(frame)

    async def send(self, message: str) -> None:
        if self.closed:
            raise ConnectionClosedError(None, None)
        event = json.loads(message)
        assert message == json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        self.sent.append(event)

    async def close(self) -> None:
        self.closed = True
        self.frames.put_nowait(None)


class FakeConnect:
    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes) or [FakeSocket()]
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, url: str, **options: Any) -> FakeSocket:
        self.calls.append((url, options))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, FakeSocket)
        return outcome


class RefreshingTokenGetter:
    def __init__(self) -> None:
        self.token = "old-token"
        self.rejections: list[tuple[str, int]] = []

    async def __call__(self) -> str:
        return self.token

    async def refresh_after_rejection(
        self, rejected_access_token: str, *, status_code: int, response_body: str
    ) -> str | None:
        self.rejections.append((rejected_access_token, status_code))
        self.token = "new-token"
        return self.token


def _runtime(token_getter: Any = None) -> SimpleNamespace:
    provider = ProviderConfig(
        id="xai",
        name="xAI",
        adapter="xai",
        base_url="https://api.x.ai/v1",
        connections=[
            ConnectionConfig(
                id="subscription",
                type="oauth",
                label="SuperGrok",
                auth=AuthConfig(header="Authorization", prefix="Bearer ", credential_key=""),
            )
        ],
    )
    return SimpleNamespace(
        providers=SimpleNamespace(get=lambda provider_id: provider),
        prepare_provider_http=lambda connection: (
            token_getter or StaticTokenGetter("xai-token"),
            task_http_transport(connection),
        ),
    )


def _rejected(status: int, body: bytes = b'{"error":"denied"}') -> InvalidStatus:
    return InvalidStatus(Response(status, "Rejected", Headers(), body))


async def _open(connect: FakeConnect, token_getter: Any = None, **kwargs: Any) -> XaiLiveWire:
    return await open_xai_live_wire(
        _runtime(token_getter),
        parse_task_model_target_id(TARGET),
        instructions=kwargs.pop("instructions", INSTRUCTIONS),
        voice=kwargs.pop("voice", "eve"),
        tools=kwargs.pop("tools", [REQUEST_TOOL]),
        connect=connect,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_open_joins_the_pinned_model_with_connection_auth_and_configures_the_session():
    socket = FakeSocket()
    connect = FakeConnect(socket)

    wire = await _open(connect, tools=TOOLS)

    url, options = connect.calls[0]
    assert url == "wss://api.x.ai/v1/realtime?model=grok-voice-think-fast-2.0"
    assert options["additional_headers"]["Authorization"] == "Bearer xai-token"
    assert options["max_size"] == 16 * 1024 * 1024
    assert options["ssl"] is not None
    assert socket.sent[0]["type"] == "session.update"
    assert socket.sent[0]["session"]["instructions"] == INSTRUCTIONS
    assert [tool["name"] for tool in socket.sent[0]["session"]["tools"]] == ["overview", "open"]
    assert re.fullmatch(r"live_[a-z0-9]{16}", wire.call_id)
    assert wire.media == relay_media()
    assert wire.announces_as_user_input is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (_rejected(401), ProviderAuthError),
        (_rejected(403), ProviderAuthError),
        (_rejected(429), ProviderRateLimitError),
        (_rejected(500), ProviderError),
        (OSError("refused"), NetworkError),
        (TimeoutError(), NetworkError),
    ],
    ids=["401", "403", "429", "500", "refused", "timeout"],
)
async def test_handshake_failures_map_to_provider_errors(failure, error):
    with pytest.raises(error):
        await _open(FakeConnect(failure))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (ConnectionClosedError(None, None), NetworkError),
        (OSError("send failed"), OSError),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
    ids=["closed", "send-failed", "cancelled"],
)
async def test_failed_configuration_closes_the_opened_socket(failure, error):
    class SetupFailureSocket(FakeSocket):
        @override
        async def send(self, message: str) -> None:
            raise failure

    socket = SetupFailureSocket()

    with pytest.raises(error):
        await _open(FakeConnect(socket))

    assert socket.closed


@pytest.mark.asyncio
async def test_a_rejected_oauth_token_is_refreshed_once_and_the_join_retried():
    token_getter = RefreshingTokenGetter()
    socket = FakeSocket()
    connect = FakeConnect(_rejected(401), socket)

    await _open(connect, token_getter)

    assert token_getter.rejections == [("old-token", 401)]
    assert [options["additional_headers"]["Authorization"] for _url, options in connect.calls] == [
        "Bearer old-token",
        "Bearer new-token",
    ]


@pytest.mark.asyncio
async def test_socket_events_are_normalized_and_the_wire_answers_on_the_socket():
    socket = FakeSocket()
    wire = await _open(FakeConnect(socket))
    events: list[Any] = []

    async def read() -> None:
        async for event in wire.events():
            events.append(event)

    reader = asyncio.create_task(read())
    socket.push({"type": "ping"})
    socket.push(b"\x00\x01")
    socket.push("not json")
    socket.push({"type": "session.updated", "session": {}})
    socket.push(_created("r1"))
    socket.push(_call("r1", "c1"))
    socket.push(_done("r1"))
    async with asyncio.timeout(2):
        while not any(isinstance(event, WireToolCall) for event in events):
            await asyncio.sleep(0.005)
    await wire.send_audio(b"\x01\x00")
    await wire.deliver_result("c1", "Done.")
    await wire.request_close()
    async with asyncio.timeout(2):
        await reader

    assert isinstance(events[0], WireStarted)
    assert events[1] == WireToolCall(
        call_id="c1", name="vbot_request", arguments={"request": "Open the terminals"}
    )
    assert events[-1] == WireClosed(reason=None, usage=None, confirmed=False)
    assert _types(socket.sent[1:]) == [
        "input_audio_buffer.append",
        "conversation.item.create",
        "response.create",
    ]
    with pytest.raises(WireSendError):
        await wire.announce("vBot update: {}")


@pytest.mark.asyncio
async def test_the_wire_closes_on_max_duration_and_speaks_after_playback_drains():
    socket = FakeSocket()
    wire = await _open(FakeConnect(socket))
    await wire.update_playback(PlaybackReceipt(1, 0, enabled=True))
    events: list[Any] = []

    async def read() -> None:
        async for event in wire.events():
            events.append(event)

    reader = asyncio.create_task(read())
    socket.push({"type": "session.updated", "session": {}})
    socket.push(_created("r1"))
    socket.push(_audio("a1", "r1", ONE_SECOND // 10))
    socket.push(_done("r1"))
    async with asyncio.timeout(2):
        while not any(isinstance(event, WireAudio) for event in events):
            await asyncio.sleep(0.005)
    await wire.announce("vBot update: {}")
    assert _creates(socket.sent) == []
    await wire.update_playback(PlaybackReceipt(1, 2400, enabled=True))
    assert len(_creates(socket.sent)) == 1
    socket.push({"type": "error", "error": {"type": "max_duration", "message": "120 minutes"}})
    async with asyncio.timeout(2):
        await reader

    assert socket.closed
    assert events[-1] == WireClosed(reason="max_duration", usage=None, confirmed=True)
