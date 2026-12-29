"""The xAI Grok Voice session state, sans IO.

:class:`XaiSession` normalizes the realtime provider events into wire events,
keeps the response gate and the accessor's rendered audio prefix, and returns the client
events to send; :class:`core.model_tasks._live_xai.XaiLiveWire` drives it with
socket frames, commands, and timer ticks. Server VAD takes turns and cancels a
response the user talks over.

Wire facts verified live (2026-09-25): ``session.updated`` answers the
``session.update`` sent right after connect; audio arrives faster than real
time; function calls follow the spoken part of the same response; a response
the user talked over may end with ``status: "completed"`` and an empty
output, or never end; user transcription snapshots are cumulative and only a
``.completed`` event with ``status: "completed"`` is final; the transcript in
``conversation.item.truncated`` can belong to another item and is ignored;
``usage`` is empty on subscription sessions.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeGuard

from core.model_tasks._live_results import live_failure, live_result_text
from core.model_tasks._live_wire import (
    RELAY_SAMPLE_RATE,
    JsonObject,
    PlaybackReceipt,
    TurnUsage,
    WireAudio,
    WireCaption,
    WireClosed,
    WireEvent,
    WirePlaybackClear,
    WireProblem,
    WireStarted,
    WireToolCall,
    WireUsage,
)
from core.providers.tool_schema import render_tool_definitions
from core.tools._argument_repair import json_argument_decoder, same_json_value

SESSION_LIFETIME_SECONDS = 120 * 60
TURN_DETECTION: JsonObject = {
    "type": "server_vad",
    "threshold": 0.85,
    "prefix_padding_ms": 333,
    "silence_duration_ms": 500,
}
TRANSCRIPTION_MODEL = "grok-transcribe"
# A response.create that got no response.created is retried once, then dropped.
_CREATE_PENDING_SECONDS = 5.0
_CREATE_ATTEMPTS = 2
# A response without events for this long no longer blocks the gate.
_RESPONSE_STALL_SECONDS = 30.0
_REMEMBERED_IDS = 256
_REMEMBERED_RESPONSES = 32
# A clear acknowledgement supplies the exact last rendered prefix. A lost
# owner cannot answer, so fall back to its last confirmed prefix after this.
_PLAYBACK_CLEAR_SECONDS = 0.5
_CLOSE_ERROR_TYPES = ("max_duration", "timeout")
_AUDIO_DELTAS = frozenset({"response.output_audio.delta", "response.audio.delta"})
_AUDIO_DONES = frozenset({"response.output_audio.done", "response.audio.done"})
_TRANSCRIPT_DELTAS = frozenset(
    {
        "response.output_audio_transcript.delta",
        "response.audio_transcript.delta",
        "response.output_text.delta",
        "response.text.delta",
    }
)
_TRANSCRIPT_DONES = frozenset(
    {
        "response.output_audio_transcript.done",
        "response.audio_transcript.done",
        "response.output_text.done",
        "response.text.done",
    }
)
_USER_TRANSCRIPTS = frozenset(
    {
        "conversation.item.input_audio_transcription.updated",
        "conversation.item.input_audio_transcription.completed",
    }
)

Clock = Callable[[], float]


@dataclass
class _Step:
    """The result of one provider event: normalized events and client events."""

    events: list[WireEvent] = field(default_factory=list)
    commands: list[JsonObject] = field(default_factory=list)
    close: bool = False


@dataclass
class _Call:
    call_id: str
    name: str = ""
    arguments: Any = None
    conflict: bool = False

    def collect(self, source: JsonObject) -> None:
        name = _text(source.get("name"))
        if name.strip():
            if self.name and self.name != name:
                self.conflict = True
            self.name = name
        arguments = source.get("arguments")
        if arguments is None or (isinstance(arguments, str) and not arguments.strip()):
            return
        try:
            if isinstance(arguments, str):
                # Leave non-JSON spellings for the Tool's argument preparation.
                with contextlib.suppress(json.JSONDecodeError):
                    arguments = json_argument_decoder(allow_equal_duplicates=True).decode(arguments)
            if arguments is None:
                return
            if self.arguments is not None and not same_json_value(self.arguments, arguments):
                self.conflict = True
            self.arguments = arguments
        except ValueError, RecursionError:
            # Includes conflicting fields within one JSON argument object.
            self.conflict = True


@dataclass
class _Response:
    covers: int
    touched: float
    open_user_items: tuple[str, ...] = ()
    calls: dict[str, _Call] = field(default_factory=dict)
    has_output: bool = False


@dataclass
class _AudioItem:
    item_id: str
    response_id: str | None
    generation: int
    start_samples: int
    produced_bytes: int = 0
    complete: bool = False


@dataclass
class _Playback:
    samples: int = 0
    played: int = 0
    clear_at: float | None = None


class _Recent:
    """The most recent ids with an optional value, bounded."""

    def __init__(self, limit: int = _REMEMBERED_IDS) -> None:
        self._limit = limit
        self._items: OrderedDict[str, str] = OrderedDict()

    def __contains__(self, key: object) -> bool:
        return key in self._items

    def get(self, key: str) -> str | None:
        return self._items.get(key)

    def put(self, key: str, value: str = "") -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self._limit:
            self._items.popitem(last=False)


class XaiSession:
    """Sans-IO state of one xAI realtime session.

    Response gate: vBot sends ``response.create`` only for its own additions
    (Tool outputs and announcements) that no completed response covered yet,
    and only while no response is pending or active, the user is not
    speaking, every function call of the last completed response has an
    output, and the accessor has confirmed playback drained. One create covers every
    pending addition.
    """

    def __init__(
        self,
        *,
        tools: list[JsonObject],
        clock: Clock = time.monotonic,
        wall_clock: Clock = time.time,
    ) -> None:
        self._tools = [dict(tool) for tool in tools]
        self._clock = clock
        self._wall_clock = wall_clock
        self._started = False
        self._close_reason: str | None = None
        self._usage = TurnUsage()
        # Accounting identities must survive the whole call, not just recent events.
        self._usage_responses: set[str] = set()
        # Response gate.
        self._responses: OrderedDict[str, _Response] = OrderedDict()
        self._active: str | None = None
        self._create_sent_at: float | None = None
        self._create_event_id: str | None = None
        self._create_covers = 0
        self._create_attempts = 0
        self._creates = 0
        # Set when the provider reported a response vBot has not seen yet; its
        # next response event, or the stall bound, opens the gate again.
        self._unseen_response_at: float | None = None
        self._user_speaking = False
        self._speech_pending = False
        self._added = 0
        self._spoken = 0
        self._awaiting: dict[str, str] = {}
        self._last_completed_calls: frozenset[str] = frozenset()
        self._handled_calls: set[str] = set()
        self._fenced = _Recent()
        self._fence_next_response = False
        # Only the accessor knows what its AudioWorklet actually rendered.
        self._playback_generation = 1
        self._playback_enabled = False
        self._playback: dict[int, _Playback] = {1: _Playback()}
        self._audio_fenced = _Recent()
        self._audio_fenced_items = _Recent()
        self._audio_cutoffs: OrderedDict[str, list[JsonObject]] = OrderedDict()
        self._audio_items: OrderedDict[str, _AudioItem] = OrderedDict()
        self._audio_carrier = _Recent()
        # Captions.
        self._caption_carrier = _Recent()
        self._assistant_text: dict[str, str] = {}
        self._item_response: dict[str, str | None] = {}
        self._user_open: dict[str, str] = {}
        self._user_fallbacks: dict[str, WireCaption] = {}
        self._user_final: set[str] = set()
        self._user_turn = 0
        self._finalized = _Recent()

    # -- commands ---------------------------------------------------------

    def configure(self, instructions: str, voice: str | None) -> JsonObject:
        """Return the ``session.update`` that configures this session."""

        audio_format = {"type": "audio/pcm", "rate": RELAY_SAMPLE_RATE}
        tools = [dict(tool) for tool in self._tools]
        session: JsonObject = {
            "instructions": instructions,
            "turn_detection": dict(TURN_DETECTION),
            "audio": {
                "input": {
                    "format": dict(audio_format),
                    "transcription": {"model": TRANSCRIPTION_MODEL},
                },
                "output": {"format": dict(audio_format)},
            },
            "tools": [
                {"type": "function", **tool}
                for tool in render_tool_definitions(tools, profile="omit_strict")
            ],
        }
        if voice:
            session["voice"] = voice
        return {"type": "session.update", "session": session}

    def deliver(self, call_id: str, text: str) -> list[JsonObject]:
        """Answer one Tool call; unknown or answered calls are ignored."""

        if self._awaiting.pop(call_id, None) is None:
            return []
        commands = [_call_output(call_id, text)]
        self._added += 1
        commands.extend(self._flush())
        return commands

    def focus_changed(self) -> None:
        """Do not dispatch buffered calls of a response about the previous Session."""
        for response_id in self._responses:
            self._fence(response_id)
        # An outstanding create or the VAD turn after speech_stopped has no
        # response id until response.created arrives.
        self._fence_next_response = (
            self._create_event_id is not None
            or self._unseen_response_at is not None
            or self._speech_pending
            or (bool(self._user_open) and self._active is None)
        )

    def announce(self, text: str) -> list[JsonObject]:
        """Add application context the voice model should speak about.

        The voice model does not attend to system messages added during the
        conversation, so the context arrives as a user text message.
        """

        if not self._started:
            return []
        commands: list[JsonObject] = [
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        ]
        self._added += 1
        commands.extend(self._flush())
        return commands

    def audio(self, pcm: bytes) -> list[JsonObject]:
        """Append microphone audio; dropped until the session is configured."""

        if not self._started or self._close_reason is not None or not pcm:
            return []
        return [
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode("ascii")}
        ]

    def playback(self, receipt: PlaybackReceipt) -> _Step:
        """Keep a monotonically increasing rendered prefix, never a delivery estimate.

        Generation zero is the owner's initial readiness report. Older reports
        can finish a pending clear but cannot change the current playback state.
        """
        generation = receipt.generation
        step = _Step()
        progress = self._playback.get(generation)
        if progress is not None:
            progress.played = receipt.confirmed_prefix(progress.samples, progress.played)
        if not receipt.controls_generation(self._playback_generation):
            if progress is not None and receipt.cleared:
                step.commands.extend(self._truncate_playback(generation))
            step.commands.extend(self._flush())
            return step
        changed = receipt.enabled != self._playback_enabled
        self._playback_enabled = receipt.enabled
        if receipt.cleared or (changed and not receipt.enabled):
            self._clear_playback(step, wait=False)
        self._forget_played_audio()
        step.commands.extend(self._flush())
        return step

    def tick(self) -> list[JsonObject]:
        """Expire stale gate state and flush when the gate opened."""

        now = self._clock()
        commands: list[JsonObject] = []
        for generation, progress in list(self._playback.items()):
            if progress.clear_at is not None and now >= progress.clear_at:
                commands.extend(self._truncate_playback(generation))
        if (
            self._create_sent_at is not None
            and now >= self._create_sent_at + _CREATE_PENDING_SECONDS
        ):
            # A late response.created can still refer to a previous selection.
            self._clear_create()
            if self._create_attempts >= _CREATE_ATTEMPTS:
                # The provider ignores the request; the additions stay in context.
                self._spoken = max(self._spoken, self._create_covers)
                self._create_attempts = 0
        if (
            self._unseen_response_at is not None
            and now >= self._unseen_response_at + _RESPONSE_STALL_SECONDS
        ):
            self._unseen_response_at = None
        active = self._responses.get(self._active) if self._active is not None else None
        if active is not None and now >= active.touched + _RESPONSE_STALL_SECONDS:
            self._fenced.put(self._active or "")
            self._active = None
        return [*commands, *self._flush()]

    def next_deadline(self) -> float | None:
        """Return the next time :meth:`tick` can change anything, if any."""
        deadlines: list[float] = []
        if self._create_sent_at is not None:
            deadlines.append(self._create_sent_at + _CREATE_PENDING_SECONDS)
        active = self._responses.get(self._active) if self._active is not None else None
        if active is not None:
            deadlines.append(active.touched + _RESPONSE_STALL_SECONDS)
        if self._unseen_response_at is not None:
            deadlines.append(self._unseen_response_at + _RESPONSE_STALL_SECONDS)
        deadlines.extend(
            progress.clear_at
            for progress in self._playback.values()
            if progress.clear_at is not None
        )
        # A state change can wake the timer after a deadline already passed.
        # Keep overdue work visible so the driver ticks immediately.
        return min(deadlines) if deadlines else None

    def finish(self) -> list[WireEvent]:
        """Return the final events once the socket ended; the last is :class:`WireClosed`."""

        step = _Step()
        for item_id in list(self._assistant_text):
            self._finish_assistant(step, item_id)
        self._finish_user_items(step)
        step.events.append(
            WireClosed(
                reason=self._close_reason,
                usage=TurnUsage(self._usage) or None,
                confirmed=self._close_reason is not None,
            )
        )
        return step.events

    # -- provider events --------------------------------------------------

    def receive(self, event: JsonObject) -> _Step:
        """Apply one provider event."""

        step = _Step()
        kind = event.get("type")
        response_id = _text(event.get("response_id"))
        touched = self._responses.get(response_id) if response_id else None
        if touched is not None:
            touched.touched = self._clock()
        if kind == "session.updated":
            if not self._started:
                self._started = True
                step.events.append(
                    WireStarted(expires_at=self._wall_clock() + SESSION_LIFETIME_SECONDS)
                )
        elif kind == "error":
            self._on_error(step, event)
        elif kind == "input_audio_buffer.speech_started":
            self._on_speech_started(step, event)
        elif kind == "input_audio_buffer.speech_stopped":
            self._user_speaking = False
        elif kind in _USER_TRANSCRIPTS:
            self._on_user_transcript(step, event, kind)
        elif kind == "conversation.item.added":
            item = event.get("item")
            if _is_user_speech(item):
                self._finish_user_items(step, keep=_text(item.get("id")))
        elif kind == "response.created":
            self._on_response_created(event)
        elif kind in _AUDIO_DELTAS:
            self._on_audio(step, event, kind)
        elif kind in _AUDIO_DONES:
            item = self._audio_items.get(_text(event.get("item_id")))
            if item is not None:
                item.complete = True
        elif kind in _TRANSCRIPT_DELTAS:
            self._on_transcript_delta(step, event, kind)
        elif kind in _TRANSCRIPT_DONES:
            self._on_transcript_done(step, event)
        elif kind == "response.function_call_arguments.done":
            self._collect_call(response_id, event)
        elif kind == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                self._collect_call(response_id, item)
        elif kind == "response.done":
            self._unseen_response_at = None
            self._on_response_done(step, event)
        step.commands.extend(self._flush())
        return step

    def _on_error(self, step: _Step, event: JsonObject) -> None:
        error = event.get("error")
        error = error if isinstance(error, dict) else {}
        error_type = _text(error.get("type"))
        code = _text(error.get("code"))
        message = _text(error.get("message"))
        closing = next((kind for kind in _CLOSE_ERROR_TYPES if kind in {error_type, code}), None)
        if closing is not None:
            # The session ended on the provider side; the socket closes next.
            self._close_reason = closing
            step.close = True
            return
        lowered = message.lower()
        refused_create = (
            self._create_event_id is not None and error.get("event_id") == self._create_event_id
        )
        if (
            self._started
            and not refused_create
            and (
                code == "response_cancel_not_active"
                or (not code and lowered.rstrip(".") == "audio truncation failed")
            )
        ):
            return
        if self._started and "already has an active response" in lowered:
            # The unseen response cannot cover anything added after our
            # create, or after the first busy notice if no create is pending.
            if self._unseen_response_at is None:
                if self._create_event_id is None:
                    self._create_covers = self._added
                self._unseen_response_at = self._clock()
            self._clear_create()
            return
        step.events.append(WireProblem(code=code or error_type or "unknown", message=message))
        if not self._started:
            # The session configuration was rejected; the call cannot run.
            step.close = True
        elif refused_create:
            # The provider refused the response; the additions stay in context.
            self._spoken = max(self._spoken, self._create_covers)
            self._create_attempts = 0
            self._clear_create()
            self._fence_next_response = False

    def _on_speech_started(self, step: _Step, event: JsonObject) -> None:
        self._user_speaking = True
        self._speech_pending = True
        self._finish_user_items(step, keep=_text(event.get("item_id")))
        for item in self._audio_items.values():
            # The caption keeps the text received so far; the provider's
            # truncated transcript is not reliable.
            self._finish_assistant(step, item.item_id)
            if item.response_id:
                self._fence(item.response_id)
        self._clear_playback(step, wait=True)
        if self._active is not None:
            # Server VAD cancels the running response; late output is stale.
            active = self._responses.get(self._active)
            self._fence(self._active)
            if active is None or not active.has_output:
                # Such a response may never report done; never wait for it.
                self._active = None

    def _on_user_transcript(self, step: _Step, event: JsonObject, kind: str) -> None:
        item_id = _text(event.get("item_id"))
        transcript = event.get("transcript")
        if not item_id or item_id in self._user_final or not isinstance(transcript, str):
            return
        text = transcript.strip()
        if kind.endswith(".completed") and event.get("status") == "completed":
            self._user_final.add(item_id)
            fallback = self._user_fallbacks.pop(item_id, None)
            if fallback is not None:
                if text and text != fallback.text:
                    step.events.append(
                        WireCaption(
                            "user",
                            text,
                            True,
                            fallback.turn,
                            correction=bool(fallback.text),
                            late=not fallback.text,
                        )
                    )
                return
            shown = self._user_open.pop(item_id, None)
            if text or shown:
                self._user_turn += 1
                step.events.append(WireCaption(role="user", text=text, final=True))
            return
        if item_id not in self._user_fallbacks and self._user_open.get(item_id) != text:
            self._user_open[item_id] = text
            step.events.append(WireCaption(role="user", text=text, final=False))

    def _on_response_created(self, event: JsonObject) -> None:
        response = event.get("response")
        response_id = _text(response.get("id")) if isinstance(response, dict) else ""
        if not response_id:
            return
        # Our create can only cover items sent before it, even if a new
        # announcement crossed its acknowledgement. VAD can start its own turn.
        pending = self._create_event_id is not None or self._unseen_response_at is not None
        covers = self._create_covers if pending else self._added
        self._unseen_response_at = None
        self._speech_pending = False
        if self._fence_next_response:
            self._fence(response_id)
            self._fence_next_response = False
        self._clear_create()
        self._create_attempts = 0
        self._active = response_id
        self._responses[response_id] = _Response(
            covers=covers,
            touched=self._clock(),
            open_user_items=tuple(self._user_open),
        )
        while len(self._responses) > _REMEMBERED_RESPONSES:
            self._responses.popitem(last=False)

    def _on_audio(self, step: _Step, event: JsonObject, kind: str) -> None:
        response_id = _text(event.get("response_id")) or None
        item_id = _text(event.get("item_id"))
        delta = event.get("delta")
        if not item_id or not isinstance(delta, str):
            return
        if response_id and (response_id in self._fenced or response_id in self._audio_fenced):
            # A cancelled response can still introduce another audio item.
            # Its speech was never forwarded, so retain none of that item.
            cuts = self._audio_cutoffs.setdefault(response_id, [])
            if item_id not in self._audio_items and item_id not in self._audio_fenced_items:
                cut = {
                    "type": "conversation.item.truncate",
                    "item_id": item_id,
                    "content_index": 0,
                    "audio_end_ms": 0,
                }
                cuts.append(cut)
                step.commands.append(cut)
                self._audio_fenced_items.put(item_id)
                while len(self._audio_cutoffs) > _REMEMBERED_RESPONSES:
                    self._audio_cutoffs.popitem(last=False)
            return
        if not _carrier_matches(self._audio_carrier, item_id, kind):
            return
        try:
            pcm = base64.b64decode(delta, validate=True)
        except binascii.Error, ValueError:
            return
        if not pcm:
            return
        self._mark_output(response_id)
        generation = self._playback_generation
        progress = self._playback[generation]
        start = progress.samples
        progress.samples += len(pcm) // 2
        item = self._audio_items.get(item_id)
        if item is None:
            item = _AudioItem(
                item_id=item_id,
                response_id=response_id,
                generation=generation,
                start_samples=start,
            )
            self._audio_items[item_id] = item
        item.produced_bytes += len(pcm)
        if self._playback_enabled:
            step.events.append(
                WireAudio(item_id=item_id, pcm=pcm, generation=generation, start_samples=start)
            )

    def _on_transcript_delta(self, step: _Step, event: JsonObject, kind: str) -> None:
        response_id = _text(event.get("response_id")) or None
        item_id = _text(event.get("item_id"))
        delta = event.get("delta")
        if not item_id or not isinstance(delta, str) or not delta:
            return
        if response_id in self._fenced or item_id in self._finalized:
            return
        if not _carrier_matches(self._caption_carrier, item_id, kind.removesuffix(".delta")):
            return
        self._mark_output(response_id)
        text = self._assistant_text.get(item_id, "") + delta
        self._assistant_text[item_id] = text
        self._item_response[item_id] = response_id
        step.events.append(WireCaption(role="assistant", text=text.strip(), final=False))

    def _on_transcript_done(self, step: _Step, event: JsonObject) -> None:
        response_id = _text(event.get("response_id")) or None
        item_id = _text(event.get("item_id"))
        if not item_id or response_id in self._fenced or item_id in self._finalized:
            return
        if not _carrier_matches(
            self._caption_carrier, item_id, event["type"].removesuffix(".done")
        ):
            return
        text = event.get("transcript")
        if not isinstance(text, str):
            text = event.get("text")
        self._finish_assistant(step, item_id, text if isinstance(text, str) else None)

    def _collect_call(self, response_id: str, source: JsonObject) -> None:
        call_id = _text(source.get("call_id"))
        if not call_id or call_id in self._handled_calls:
            return
        response = self._responses.get(response_id) if response_id else None
        if response is None:
            return
        response.has_output = True
        response.calls.setdefault(call_id, _Call(call_id)).collect(source)

    def _on_response_done(self, step: _Step, event: JsonObject) -> None:
        response = event.get("response")
        response = response if isinstance(response, dict) else {}
        response_id = _text(response.get("id")) or _text(event.get("response_id"))
        if not response_id or response_id not in self._usage_responses:
            self._add_usage(step, response.get("usage"))
            if response_id:
                self._usage_responses.add(response_id)
        output = response.get("output")
        for item in output if isinstance(output, list) else []:
            if isinstance(item, dict) and item.get("type") == "function_call":
                self._collect_call(response_id, item)
        record = self._responses.pop(response_id, None)
        if self._active == response_id:
            self._active = None
        step.commands.extend(self._audio_cutoffs.pop(response_id, []))
        for item_id, owner in list(self._item_response.items()):
            if owner == response_id:
                self._finish_assistant(step, item_id)
        for item in self._audio_items.values():
            if item.response_id == response_id:
                item.complete = True
        if not self._playback_enabled and self._playback[self._playback_generation].samples:
            self._clear_playback(step, wait=False)
        self._forget_played_audio()
        if record is None:
            return
        self._finish_user_items(step, only=record.open_user_items)
        # A fenced response stays interrupted even when the provider reports
        # it completed afterwards.
        if response.get("status") == "completed" and response_id not in self._fenced:
            self._spoken = max(self._spoken, record.covers)
            self._last_completed_calls = frozenset(record.calls)
            for call in record.calls.values():
                self._dispatch(step, call)
            return
        if response.get("status") == "failed" and response_id not in self._fenced:
            # An acknowledged failure is not a missing create acknowledgement.
            self._spoken = max(self._spoken, record.covers)
            step.events.append(
                WireProblem(code="response_failed", message="The voice response failed.")
            )
        for call in record.calls.values():
            # The call was cut off with its response; it never runs.
            self._handled_calls.add(call.call_id)
            step.commands.append(
                _call_output(
                    call.call_id,
                    live_result_text(
                        live_failure(
                            "interrupted",
                            "The call was interrupted before it started; nothing was done. "
                            "Call it again if the user still wants it.",
                        )
                    ),
                )
            )

    def _dispatch(self, step: _Step, call: _Call) -> None:
        if call.call_id in self._handled_calls:
            return
        self._handled_calls.add(call.call_id)
        if call.conflict or not call.name or call.arguments is None:
            failure = live_failure(
                "invalid_tool_call",
                "This Tool call did not run. Its name or arguments were missing or inconsistent. "
                "If still needed, send one complete call with the intended arguments.",
            )
            step.commands.append(_call_output(call.call_id, live_result_text(failure)))
            self._added += 1
            return
        # The call prepares every name and argument spelling itself.
        self._awaiting[call.call_id] = call.name
        step.events.append(
            WireToolCall(call_id=call.call_id, name=call.name, arguments=call.arguments)
        )

    # -- helpers ----------------------------------------------------------

    def _flush(self) -> list[JsonObject]:
        if (
            not self._started
            or self._close_reason is not None
            or self._added <= self._spoken
            or self._create_sent_at is not None
            or self._active is not None
            or self._user_speaking
            or self._last_completed_calls & self._awaiting.keys()
            or self._unseen_response_at is not None
            or any(progress.clear_at is not None for progress in self._playback.values())
            or (
                self._playback_enabled
                and self._playback[self._playback_generation].played
                < self._playback[self._playback_generation].samples
            )
        ):
            return []
        self._creates += 1
        self._create_attempts += 1
        self._create_sent_at = self._clock()
        self._create_event_id = f"vbot_rc_{self._creates}"
        self._create_covers = self._added
        return [{"type": "response.create", "event_id": self._create_event_id}]

    def _clear_create(self) -> None:
        self._create_sent_at = None
        self._create_event_id = None

    def _fence(self, response_id: str) -> None:
        self._fenced.put(response_id)

    def _mark_output(self, response_id: str | None) -> None:
        response = self._responses.get(response_id) if response_id else None
        if response is not None:
            response.has_output = True

    def _forget_played_audio(self) -> None:
        for item_id, item in list(self._audio_items.items()):
            progress = self._playback.get(item.generation)
            if (
                item.complete
                and progress is not None
                and item.start_samples + item.produced_bytes // 2 <= progress.played
            ):
                del self._audio_items[item_id]

    def _clear_playback(self, step: _Step, *, wait: bool) -> None:
        generation = self._playback_generation
        progress = self._playback[generation]
        for item in self._audio_items.values():
            if item.generation == generation and item.response_id:
                self._audio_fenced.put(item.response_id)
        progress.clear_at = self._clock() + (_PLAYBACK_CLEAR_SECONDS if wait else 0)
        self._playback_generation += 1
        self._playback[self._playback_generation] = _Playback()
        step.events.append(WirePlaybackClear(self._playback_generation))
        if not wait or progress.played == progress.samples:
            step.commands.extend(self._truncate_playback(generation))

    def _truncate_playback(self, generation: int) -> list[JsonObject]:
        progress = self._playback.pop(generation, None)
        if progress is None:
            return []
        commands: list[JsonObject] = []
        for item_id, item in list(self._audio_items.items()):
            if item.generation != generation:
                continue
            del self._audio_items[item_id]
            samples = min(item.produced_bytes // 2, max(0, progress.played - item.start_samples))
            if item.complete and samples == item.produced_bytes // 2:
                continue
            command = {
                "type": "conversation.item.truncate",
                "item_id": item_id,
                "content_index": 0,
                "audio_end_ms": samples * 1000 // RELAY_SAMPLE_RATE,
            }
            commands.append(command)
            self._audio_fenced_items.put(item_id)
            if not item.complete and item.response_id:
                # Muting playback need not cancel a Tool-bearing response.
                # Reapply its heard boundary once generation has finished.
                self._audio_cutoffs.setdefault(item.response_id, []).append(command)
                while len(self._audio_cutoffs) > _REMEMBERED_RESPONSES:
                    self._audio_cutoffs.popitem(last=False)
        return commands

    def _finish_assistant(self, step: _Step, item_id: str, text: str | None = None) -> None:
        accumulated = self._assistant_text.pop(item_id, None)
        self._item_response.pop(item_id, None)
        if item_id in self._finalized:
            return
        self._finalized.put(item_id)
        final = (text if text is not None else accumulated or "").strip()
        if final or accumulated:
            step.events.append(WireCaption(role="assistant", text=final, final=True))

    def _finish_user_items(
        self, step: _Step, *, keep: str = "", only: tuple[str, ...] | None = None
    ) -> None:
        for item_id in list(self._user_open):
            if item_id == keep or (only is not None and item_id not in only):
                continue
            text = self._user_open.pop(item_id)
            # Release speech immediately, but a boundary is not confirmation.
            self._user_turn += 1
            caption = WireCaption("user", text, final=True, turn=self._user_turn)
            self._user_fallbacks[item_id] = caption
            step.events.append(caption)

    def _add_usage(self, step: _Step, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        changed = False
        for key, value in usage.items():
            if self._usage.add(key, value):
                changed = True
        if changed:
            step.events.append(WireUsage(usage=TurnUsage(self._usage)))


def _is_user_speech(item: Any) -> TypeGuard[JsonObject]:
    """Whether an added item is user speech rather than vBot's own text message."""

    if not isinstance(item, dict) or item.get("type") != "message" or item.get("role") != "user":
        return False
    content = item.get("content")
    parts = content if isinstance(content, list) else []
    return not any(isinstance(part, dict) and part.get("type") == "input_text" for part in parts)


def _call_output(call_id: str, output: str) -> JsonObject:
    return {
        "type": "conversation.item.create",
        "item": {"type": "function_call_output", "call_id": call_id, "output": output},
    }


def _carrier_matches(carriers: _Recent, item_id: str, kind: str) -> bool:
    """Accept one of the duplicate event names per item: the first one seen."""

    carrier = carriers.get(item_id)
    if carrier is None:
        carriers.put(item_id, kind)
        return True
    return carrier == kind


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""
