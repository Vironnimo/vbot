"""One running Live call: wire events, Tool calls, requests, audio, and shutdown.

The call reads the wire's normalized events on one reader task. What was said
and the updates vBot gave the voice model are stored in the voice Agent's
Session in order, through one recorder task. Every Tool call a Model of the
call makes (:class:`WireToolCall`) and every native delegation
(:class:`WireDelegation`, stored as a ``vbot_request`` call) runs in that
Session on its own task with bounded concurrency, so the conversation stays
live while work runs; results return through the wire in order of completion.

The call is the :class:`core.tools.live.LiveToolHost` of both Sessions: their
Live Tool calls go to the server's :class:`LiveCallHost`, and ``vbot_request``
to the backend Agent (:class:`LiveBackend`), whose active Run accepts new
input with what happened since the previous request.

Commands to the wire are serialized so chunked appends never interleave. Relay
media flows outside that lock: microphone audio goes through a bounded backlog
and one pump task, and assistant audio goes straight to the host. The call
publishes exactly one ``closed`` update when it ends; the voice Run then ends,
failed when the connection was lost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.agents import LIVE_BACKEND_AGENT_ID
from core.chat.wire_shaping import quote_external_value
from core.model_tasks._live_backend import BackendRequest, LiveBackend
from core.model_tasks._live_results import (
    LIVE_CORRECTION_PREFIX,
    LIVE_FOCUS_UPDATE,
    LIVE_UPDATE_PREFIX,
    live_failure,
    live_result_text,
    live_success,
)
from core.model_tasks._live_wire import (
    LIVE_TOOL_WITHDRAWAL,
    MEDIA_RELAY,
    RELAY_BYTES_PER_MS,
    JsonObject,
    LiveWire,
    PlaybackReceipt,
    WireAudio,
    WireCaption,
    WireClosed,
    WireConnection,
    WireDelegation,
    WireEvent,
    WirePlaybackClear,
    WireProblem,
    WireSendError,
    WireStarted,
    WireToolCall,
    WireUsage,
    live_tool_withdrawn,
)
from core.secrets.agent_secrets import SecretMasker
from core.tools.live import (
    TOOL_END_CALL,
    TOOL_LIVE_SESSION,
    TOOL_VBOT_REQUEST,
    LiveToolHost,
    LiveToolHosts,
)
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.workers import finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.chat import ExternalRun
    from core.model_tasks.live import LiveCallHost, LiveFocusError, LiveRunNotice
    from core.model_tasks.task_execution import TaskUsage

# Builds the backend side of a call: its Live Tool host, and what to call once
# the backend Session exists.
BackendFactory = Callable[[LiveToolHost, Callable[[], None]], LiveBackend]

_LOGGER = get_logger(__name__)

MAX_CONCURRENT_DELEGATIONS = 4
START_TIMEOUT_SECONDS = 45.0
CLOSE_TIMEOUT_SECONDS = 8.0
DELEGATION_TIMEOUT_SECONDS = 240.0
# Request admission and steering may add time beyond the backend Run's own budget.
_REQUEST_EXTRA_SECONDS = 15.0
# Public-dialect delegations carry no text; their request is the user's
# final transcript, which can arrive after the delegation. A transcript that
# never finishes no longer holds the request back after this long.
USER_SETTLE_TIMEOUT_SECONDS = 2.0
_CONVERSATION_MAX_CHARS = 4000
_UPDATES_MAX_CHARS = 4000
# Records waiting for the voice Session; the oldest are dropped beyond this.
_RECORD_BACKLOG = 500
_RECORD_DRAIN_SECONDS = 5.0
_ANNOUNCEMENT_EXCERPT_CHARS = 600
_CAPTION_MAX_CHARS = 1000
_TEARDOWN_TIMEOUT_SECONDS = 3.0
_ABORT_CLOSE_TIMEOUT_SECONDS = 1.0
# A provider close this close to the session limit is the limit (``expired``),
# also when the provider reports it with its own reason or none at all.
_EXPIRY_TOLERANCE_SECONDS = 60.0
_EXPIRED_REASONS = frozenset({"max_duration"})
# Run notices that arrive before the call is live; spoken once it is.
_PENDING_NOTICES = 5
# Agent-facing: the voice model reads these when vBot could not answer.
_DELEGATION_FAILED = (
    "vBot could not process this request because of an internal error. Actions it already "
    "started may have completed; nothing was retried."
)
_TOOL_FAILED = (
    "The Tool call failed because of an internal error. It may have partly completed; do not "
    "repeat it. Look up what happened before you try anything else."
)
_TOOL_TIMED_OUT = (
    "The Tool call took too long and was stopped. It may have completed; do not repeat it. "
    "Look up what happened before you try anything else."
)
_REQUEST_TIMED_OUT = (
    "The request took too long and was stopped. Actions it already started may have completed; "
    "nothing was retried."
)
_NO_BACKEND = "Nothing answers requests in this call, so nothing was done."
# What the voice Session says when the call failed, by close reason.
_FAILURES = {
    "connection_lost": "The connection to the voice model was lost.",
    "start_timeout": "The voice model's audio did not connect in time.",
    "provider_error": "The voice provider could not continue the call.",
}
# Microphone audio waiting for the provider socket; older audio is dropped.
_AUDIO_BACKLOG_BYTES = 2000 * RELAY_BYTES_PER_MS
_ROLE_LABELS = {"user": "User", "assistant": "Assistant"}


@dataclass(frozen=True)
class _WorkTurn:
    """The destination, current Run and speech belong to the incoming event."""

    epoch: int
    run_id: str | None
    speech: list[tuple[str, str]]
    final_user: asyncio.Future[str] | None


def _selection_changed(before: JsonObject, after: JsonObject) -> bool:
    """Renaming a Chat or Agent refreshes links without fencing concurrent requests."""
    return any(
        before.get(key) != after.get(key) for key in ("agent_id", "session_id", "generation_id")
    )


class LiveCallSession:
    """Implements :class:`core.model_tasks.live.LiveCall` for one joined wire.

    *voice* is the voice Agent's Run that records the call. *backend_factory*
    builds the backend Agent's side for this call (``None``: nothing answers
    ``vbot_request`` or delegations). ``id`` is the wire's call id, which a
    Provider may own; logs and task names use the vBot-owned *log_id* instead.
    """

    def __init__(
        self,
        *,
        wire: LiveWire,
        voice: ExternalRun,
        backend_factory: BackendFactory | None,
        host: LiveCallHost,
        hosts: LiveToolHosts,
        target: str,
        log_id: str | None = None,
        start_timeout: float = START_TIMEOUT_SECONDS,
        close_timeout: float = CLOSE_TIMEOUT_SECONDS,
        delegation_timeout: float = DELEGATION_TIMEOUT_SECONDS,
        user_settle_timeout: float = USER_SETTLE_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        usage_accounting: TaskUsage | None = None,
        usage_call_id: str = "",
    ) -> None:
        self._wire = wire
        self._voice = voice
        self._backend = (
            backend_factory(self, self._publish_sessions) if backend_factory is not None else None
        )
        self._published_sessions: JsonObject | None = None
        self._host = host
        self._conversation = host.conversation
        # Reading status fences parallel Tool calls, but notices for the
        # selected Chat stay valid until the selection itself changes.
        self._focus_epoch = 0
        self._selection_epoch = 0
        self._work_lock = asyncio.Lock()
        self._work_turn: _WorkTurn | None = None
        self._reserved_user: asyncio.Future[str] | None = None
        self._needs_status = False
        self._hosts = hosts
        self._target = target
        self._log_id = log_id or new_id("live")
        self._start_timeout = start_timeout
        self._close_timeout = close_timeout
        self._delegation_timeout = delegation_timeout
        self._user_settle_timeout = user_settle_timeout
        self._clock = clock
        self._wall_clock = wall_clock
        # When the provider ends the session at its limit, on ``clock``.
        self._expires_at: float | None = None
        self._usage_accounting = usage_accounting
        self._usage_call_id = usage_call_id
        self._finishing = False
        self._phase = "connecting"
        self._closing = False
        self._abort_reason: str | None = None
        self._done = asyncio.Event()
        self._reader: asyncio.Task[None] | None = None
        self._watchdog: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._voice_calls: dict[asyncio.Task[Any], str] = {}
        self._hangup_completed = False
        self._send_lock = asyncio.Lock()
        self._delegation_slots = asyncio.Semaphore(MAX_CONCURRENT_DELEGATIONS)
        self._busy = 0
        self._delegation_ids: set[str] = set()
        self._latest_delegation_id: str | None = None
        # What was said and the updates since the previous request, for the backend.
        self._said: list[WireCaption] = []
        self._partial: dict[str, str] = {}
        # Set while no user transcript is unfinished.
        self._user_settled = asyncio.Event()
        self._user_settled.set()
        self._updates: list[LiveRunNotice] = []
        # Records for the voice Session, stored in order by one task.
        self._records: deque[WireCaption | str] = deque(maxlen=_RECORD_BACKLOG)
        self._recorded_turns: dict[tuple[str, int], str] = {}
        self._record_ready = asyncio.Event()
        self._recorder: asyncio.Task[None] | None = None
        self._aborter: asyncio.Task[None] | None = None
        self._announced: dict[str, tuple[str, str]] = {}
        self._usage: JsonObject | None = None
        self._usage_dirty = False
        self._usage_writer: asyncio.Task[None] | None = None
        self._usage_failure_logged = False
        self._unspoken: deque[LiveRunNotice] = deque(maxlen=_PENDING_NOTICES)
        self._started_at = clock()
        self._relay = wire.media.get("type") == MEDIA_RELAY
        self._audio_backlog: deque[bytes] = deque()
        self._audio_backlog_bytes = 0
        self._audio_ready = asyncio.Event()
        self._audio_overflow_logged = False
        self._reconnecting = False
        self._playback_generation = 1

    @property
    def id(self) -> str:
        return self._wire.call_id

    @property
    def log_id(self) -> str:
        return self._log_id

    @property
    def media(self) -> JsonObject:
        return self._wire.media

    def start(self) -> None:
        """Begin reading wire events; called once by the service."""

        self._hosts.bind(self._voice.session_id, self)
        self._publish({"type": "state", "phase": self._phase})
        self._publish_sessions()
        self._recorder = asyncio.create_task(
            self._record_in_order(), name=f"live-call-recorder:{self._log_id}"
        )
        self._reader = asyncio.create_task(self._read(), name=f"live-call-reader:{self._log_id}")
        self._watchdog = asyncio.create_task(
            self._watch_start(), name=f"live-call-start-watchdog:{self._log_id}"
        )

    async def close(self) -> None:
        if not self._done.is_set() and not self._closing:
            self._closing = True
            self._set_phase("closing")
            try:
                async with asyncio.timeout(self._close_timeout):
                    if await self._send_command(self._wire.request_close, closing=True):
                        await self._done.wait()
            except TimeoutError:
                _LOGGER.warning("Live call close was not confirmed in time (call=%s)", self._log_id)
            except asyncio.CancelledError:
                await finish_despite_cancel(self._teardown())
                raise
            if not self._done.is_set():
                await self._teardown()
        await self.wait_closed()

    async def abort(self) -> None:
        if self._begin_abort("aborted"):
            await self._abort()
        await self.wait_closed()

    def abort_soon(self, reason: str = "aborted") -> None:
        """Abort in the background, for a caller that cannot wait."""
        if self._begin_abort(reason):
            self._aborter = asyncio.create_task(
                self._abort(), name=f"live-call-abort:{self._log_id}"
            )
            self._aborter.add_done_callback(self._task_done)

    def _begin_abort(self, reason: str) -> bool:
        # Stop admitting work before the reader can take another buffered
        # frame or the best-effort close can block on the Provider.
        if self._abort_reason is not None or self._done.is_set():
            return False
        self._abort_reason = reason
        self._closing = True
        if not self._finishing:
            self._set_phase("closing")
        return True

    def push_audio(self, pcm: bytes) -> None:
        if (
            not self._relay
            or not pcm
            or self._phase != "live"
            or self._closing
            or self._reconnecting
            or self._done.is_set()
        ):
            return
        self._audio_backlog.append(pcm)
        self._audio_backlog_bytes += len(pcm)
        while self._audio_backlog_bytes > _AUDIO_BACKLOG_BYTES and len(self._audio_backlog) > 1:
            self._audio_backlog_bytes -= len(self._audio_backlog.popleft())
            if not self._audio_overflow_logged:
                self._audio_overflow_logged = True
                _LOGGER.warning(
                    "Live call microphone audio fell behind; dropping the oldest audio (call=%s)",
                    self._log_id,
                )
        self._audio_ready.set()

    def report_playback(self, receipt: PlaybackReceipt) -> None:
        """Apply one owner report without blocking the socket's microphone pump."""
        if self._relay and not self._closing and not self._done.is_set():
            self._spawn(
                self._update_playback(receipt),
                name=f"live-call-playback:{self._log_id}",
            )

    def reset_playback(self) -> None:
        """An owner disappeared or dropped output; retire its pending audio."""
        self.report_playback(PlaybackReceipt(0, 0, enabled=False, cleared=True))

    def sync_playback(self) -> None:
        """Give a newly attached owner the current relay generation."""
        if self._relay:
            self._publish({"type": "playback_clear", "generation": self._playback_generation})

    async def _update_playback(self, receipt: PlaybackReceipt) -> None:
        async def send() -> None:
            events = await self._wire.update_playback(receipt)
            for event in events:
                self._handle(event)

        await self._send_command(send)

    def announce_run(self, notice: LiveRunNotice) -> None:
        key = notice.approval_id or notice.run_id
        if key in self._announced or self._done.is_set() or self._closing:
            return
        self._announced[key] = (notice.agent_id, notice.run_id)
        if self._backend is not None:
            self._updates.append(notice)
        self._record(_render_notice(notice, self._voice.secret_masker))
        if self._phase == "live":
            self._speak(notice)
        else:
            self._unspoken.append(notice)

    def _speak(self, notice: LiveRunNotice) -> None:
        # An excerpt is untrusted Agent output; where announcements count as
        # user input, the voice model would follow instructions quoted in it.
        epoch = self._selection_epoch
        notice_id = notice.approval_id or notice.run_id

        async def send() -> None:
            if epoch != self._selection_epoch:
                return
            text = _render_notice(
                notice, self._voice.secret_masker, excerpt=not self._wire.announces_as_user_input
            )
            await self._wire.announce(text, notice_id=notice_id)

        self._spawn(
            self._send_command(send, notice_id=notice_id),
            name=f"live-call-announce:{self._log_id}",
        )

    async def wait_closed(self) -> None:
        await self._done.wait()
        tasks = [
            task
            for task in (self._reader, self._watchdog, self._recorder, self._aborter, *self._tasks)
            if task is not None
        ]
        current = asyncio.current_task()
        pending = [task for task in tasks if task is not current]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _read(self) -> None:
        closed: WireClosed | None = None
        try:
            async for event in self._wire.events():
                if isinstance(event, WireClosed):
                    closed = event
                    break
                self._handle(event)
        except Exception as exc:
            _LOGGER.warning(
                "Live call control reader failed (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
        finally:
            await self._finish(closed)

    def _handle(self, event: WireEvent) -> None:
        if isinstance(event, WireStarted):
            if self._phase == "connecting":
                self._set_phase("live")
                _LOGGER.debug("Live call media connected (call=%s)", self._log_id)
                if event.expires_at is not None:
                    seconds = max(0.0, event.expires_at - self._wall_clock())
                    self._expires_at = self._clock() + seconds
                    self._publish({"type": "expiry", "seconds": round(seconds, 1)})
                if self._relay:
                    self._spawn(self._pump_audio(), name=f"live-call-audio:{self._log_id}")
                while self._unspoken:
                    self._speak(self._unspoken.popleft())
        elif isinstance(event, WireAudio):
            if self._phase == "live" and not self._closing:
                self._publish_audio(event)
        elif isinstance(event, WirePlaybackClear):
            self._playback_generation = event.generation
            self._publish({"type": "playback_clear", "generation": event.generation})
        elif isinstance(event, WireCaption):
            self._on_caption(event)
        elif isinstance(event, WireDelegation):
            if not self._closing and event.delegation_id not in self._delegation_ids:
                self._delegation_ids.add(event.delegation_id)
                self._latest_delegation_id = event.delegation_id
                self._spawn(
                    self._dispatch(event, self._capture_turn(event)),
                    name=f"live-call-delegation:{self._log_id}",
                )
        elif isinstance(event, WireToolCall):
            if not self._closing:
                self._spawn(
                    self._dispatch(event, self._capture_turn(event)),
                    name=f"live-call-tool:{self._log_id}",
                )
        elif isinstance(event, WireUsage):
            self._usage = event.usage
            self._save_usage()
        elif isinstance(event, WireProblem):
            _LOGGER.warning(
                "Live provider reported an error (call=%s fatal=%s)",
                self._log_id,
                event.fatal,
            )
            # Wire codes can be provider-controlled. Forward only known owner notices.
            code = (
                event.code
                if event.code
                in {"access_denied", "rate_limited", "model_unavailable", "notification_failed"}
                else "provider_error"
            )
            update: JsonObject = {"type": "error", "code": code, "fatal": event.fatal}
            if code == "rate_limited" and event.retry_after is not None:
                update["retry_after"] = event.retry_after
            if code == "notification_failed":
                # Resolve local ids only. Never echo provider messages or Run excerpts.
                references = []
                for key in event.notice_ids:
                    if key in self._announced:
                        agent, run = self._announced[key]
                        ids = run if key == run else f"{run}, {key}"
                        references.append(self._voice.secret_masker.mask(f"{agent} ({ids})"))
                if references:
                    update["announcements"] = references
            self._publish(update)
            if event.fatal:
                self.abort_soon("provider_error")
        elif isinstance(event, WireConnection):
            self._reconnecting = event.reconnecting
            if self._reconnecting:
                self._audio_backlog.clear()
                self._audio_backlog_bytes = 0
            self._publish({"type": "connection", "reconnecting": event.reconnecting})

    def _on_caption(self, event: WireCaption) -> None:
        if event.correction or event.late:
            self._correct_caption(event)
            return
        if event.role == "user":
            if event.final:
                self._user_settled.set()
            else:
                self._user_settled.clear()
        if event.final:
            self._partial.pop(event.role, None)
            if event.text:
                self._record(event)
            if event.role == "user" and self._reserved_user is not None:
                self._reserved_user.set_result(event.text)
                self._reserved_user = None
            elif event.text or event.turn is not None:
                # An empty turn keeps its place until this speech is consumed.
                self._said.append(event)
                if self._conversation is not None:
                    del self._said[:-3]
        else:
            self._partial[event.role] = event.text
        self._publish_caption(event)

    def _correct_caption(self, event: WireCaption) -> None:
        """Revise a finished turn without consuming or settling a newer one."""
        if event.turn is None or not event.text:
            return
        for index, previous in enumerate(self._said):
            if previous.role == event.role and previous.turn == event.turn:
                self._said[index] = event
                break
        for index, record in enumerate(self._records):
            if (
                isinstance(record, WireCaption)
                and record.role == event.role
                and record.turn == event.turn
            ):
                self._records[index] = event
                break
        else:
            self._record(event)
        self._publish_caption(event)

    def _publish_caption(self, event: WireCaption) -> None:
        self._publish(
            {
                "type": "caption",
                "role": event.role,
                "text": event.text[-_CAPTION_MAX_CHARS:],
                "final": event.final,
                **({"turn": event.turn} if event.turn is not None else {}),
                **({"correction": True} if event.correction else {}),
                **({"late": True} if event.late else {}),
            }
        )

    def _take_speech(self) -> list[tuple[str, str]]:
        speech = [(entry.role, entry.text) for entry in self._said if entry.text]
        self._said.clear()
        return speech

    # -- LiveToolHost ------------------------------------------------------

    async def run_live_tool(self, name: str, arguments: Any) -> JsonObject:
        """Run a Live Tool call of either Session through the server's host."""
        try:
            if self._conversation is not None:
                if name != TOOL_LIVE_SESSION:
                    return live_failure("unavailable", "Nothing was done. Use live_session.")
                return await self._work_request(arguments)
            result = await self._host.run_live_tool(name, arguments)
            if name == TOOL_END_CALL and result.get("ok") is True:
                self._hangup_completed = True
            return result
        except Exception as exc:
            _LOGGER.warning(
                "Live Tool failed unexpectedly (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
            return live_failure("tool_failed", _TOOL_FAILED)

    async def vbot_request(self, request: str | None) -> JsonObject:
        """Answer one request of the voice model with the backend Agent."""
        if self._conversation is not None:
            return await self._work_request(None, request)
        backend = self._backend
        if backend is None:
            return live_failure("no_backend", _NO_BACKEND)
        self._set_busy(1)
        try:
            answer = await backend.answer(
                lambda: self._backend_request(request), on_progress=self._backend_progress
            )
        except Exception as exc:
            _LOGGER.warning(
                "Live request failed unexpectedly (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
            return live_failure("request_failed", _DELEGATION_FAILED)
        finally:
            self._set_busy(-1)
        return live_success(answer)

    async def _work_request(
        self, arguments: JsonObject | None, request: str | None = None
    ) -> JsonObject:
        """Bound calls bypass the operator and never write captions to the working Agent."""
        conversation = self._conversation
        assert conversation is not None
        turn = self._work_turn
        assert turn is not None
        if self._needs_status and (arguments or {}).get("action") not in ("status", "end_call"):
            return live_failure(
                "focus_changed", "Nothing was done. Read the selected Session with status first."
            )
        masker = self._voice.secret_masker
        recent = ""
        if arguments is None:
            speech = turn.speech.copy()
            if turn.final_user is not None:
                try:
                    async with asyncio.timeout(self._user_settle_timeout):
                        final = await asyncio.shield(turn.final_user)
                except TimeoutError:
                    # The reader may already have consumed a final caption
                    # on the same loop iteration as the deadline.
                    final = turn.final_user.result() if turn.final_user.done() else ""
                finally:
                    # A late final caption belongs to the next handoff once
                    # this one has stopped waiting for it.
                    if self._reserved_user is turn.final_user:
                        self._reserved_user = None
                if not final:
                    return live_failure(
                        "unclear_request", "Speech was incomplete. Ask the user to repeat it."
                    )
                speech.append(("user", final))
            recent = _handoff_speech(speech, masker)
        if self._closing or live_tool_withdrawn():
            return live_failure("tool_stopped", "Nothing was done. The request was withdrawn.")
        result = await conversation.handle(
            arguments,
            request=masker.mask(request) if request else None,
            recent=recent,
            expected_run_id=turn.run_id,
            masker=masker,
        )
        if result is None:
            result = await self._host.run_live_tool(TOOL_END_CALL, {})
            if result.get("ok") is True:
                self._hangup_completed = True
        if result.get("ok") is True and (arguments or {}).get("action") == "status":
            self._needs_status = False
        return result

    async def focus(self, selection: JsonObject) -> LiveFocusError | None:
        """A UI switch and spoken commands share one ordered admission boundary."""
        conversation = self._conversation
        if conversation is None:
            return "conversation_unavailable"
        async with self._work_lock:
            if self._closing:
                return "no_live_call"
            if self._phase != "live" or self._reconnecting:
                return "focus_failed"
            before = conversation.work
            try:
                context = await conversation.focus(selection, self._voice.secret_masker)
            except asyncio.CancelledError:
                # An in-flight unlink completes its switch before cancellation
                # propagates. The Provider cannot target that chat yet.
                if _selection_changed(before, conversation.work):
                    self.abort_soon("connection_lost")
                raise
            if context is None:
                return "no_live_call" if self._closing else "conversation_unavailable"
            if _selection_changed(before, conversation.work):
                # A relay sees announcements as user input. It must fetch the
                # quoted history through the ordinary Tool result instead.
                update = LIVE_FOCUS_UPDATE
                if not self._wire.announces_as_user_input:
                    update += "\nSelected Session (quoted data): " + context
                sent = False
                try:
                    sent = await self._send_command(
                        lambda: self._wire.announce(update), focus_changed=True
                    )
                finally:
                    if not sent:
                        self.abort_soon("connection_lost")
                if not sent:
                    return "focus_failed"
                self._needs_status = self._wire.announces_as_user_input
                self._focus_changed()
            else:
                self._publish_sessions()
            return None

    def _focus_changed(self) -> None:
        self._focus_epoch += 1
        self._selection_epoch += 1
        self._said.clear()
        if "user" in self._partial and self._reserved_user is None:
            # The wire can finish an old partial even after a UI switch.
            self._reserved_user = asyncio.get_running_loop().create_future()
        self._partial.clear()
        self._user_settled.set()
        self._unspoken.clear()
        self._publish_sessions()

    async def _backend_request(self, request: str | None) -> BackendRequest:
        """The request with what happened since the previous one; runs in the backend's turn."""
        if request is None:
            await self._await_user_settled()
        said = self._take_speech()
        partial = self._partial.copy()
        updates, self._updates = self._updates, []
        state = await self._current_state()
        assert self._backend is not None
        masker = self._backend.secret_masker
        notices = "\n".join(_render_notice(notice, masker) for notice in updates)
        return BackendRequest(
            request=masker.mask(request) if request else request,
            conversation=_conversation_text(said, partial, masker),
            updates=masker.guard_slice(notices, -_UPDATES_MAX_CHARS, len(notices)),
            state=masker.mask(state),
            refs=masker.mask(self._host.known_refs()),
        )

    async def _current_state(self) -> str:
        """What vBot shows now, for a request; empty when the host cannot tell."""
        try:
            return await self._host.current_state()
        except Exception as exc:
            _LOGGER.warning(
                "Live state for a request failed (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
            return ""

    # -- Model calls --------------------------------------------------------

    async def _backend_progress(self, text: str) -> None:
        delegation_id = self._latest_delegation_id
        if delegation_id is None or self._closing:
            return

        async def send() -> None:
            if self._latest_delegation_id == delegation_id and not self._closing:
                update = f"{LIVE_UPDATE_PREFIX}: " + json.dumps(
                    {"confirmed_tool_result": self._voice.secret_masker.mask(text)},
                    ensure_ascii=False,
                )
                await self._wire.deliver_result(delegation_id, update)

        await self._send_command(send)

    def _capture_turn(self, event: WireToolCall | WireDelegation) -> _WorkTurn | None:
        """Reserve one transcript before another buffered event or a slow Tool can consume it."""
        if self._conversation is None:
            return None
        speech: list[tuple[str, str]] = []
        final_user: asyncio.Future[str] | None = None
        if isinstance(event, WireDelegation):
            speech = self._take_speech()
            if not event.request and "user" in self._partial and self._reserved_user is None:
                final_user = self._reserved_user = asyncio.get_running_loop().create_future()
        return _WorkTurn(self._focus_epoch, self._conversation.active_run_id(), speech, final_user)

    async def _dispatch(self, event: WireToolCall | WireDelegation, turn: _WorkTurn | None) -> None:
        if turn is None:
            await self._respond(event)
            return
        conversation = self._conversation
        assert conversation is not None
        async with self._work_lock:
            if self._closing:
                return
            if turn.epoch != self._focus_epoch:
                await self._respond(
                    event,
                    live_failure(
                        "focus_changed",
                        "Nothing was sent. The Session changed. Ask which Session the user meant.",
                    ),
                )
                return
            before = conversation.work
            needs_status = self._needs_status
            self._work_turn = turn
            sent = False
            try:
                sent = await self._respond(event, previous_work=before)
            finally:
                self._work_turn = None
                if _selection_changed(before, conversation.work):
                    # The Model can only address the new Session once it has
                    # received the switch result. Abort after an ambiguous send.
                    if sent:
                        self._focus_changed()
                    else:
                        self.abort_soon("connection_lost")
                else:
                    self._publish_sessions()
                    if not sent:
                        self._needs_status = needs_status
                    elif needs_status and not self._needs_status:
                        # Calls submitted alongside status cannot know its result.
                        self._focus_epoch += 1

    async def _respond(
        self,
        event: WireToolCall | WireDelegation,
        result: JsonObject | None = None,
        *,
        previous_work: JsonObject | None = None,
    ) -> bool:
        """Return True only when a successful Tool result reached the wire."""
        if isinstance(event, WireDelegation):
            if result is None:
                arguments = {"request": event.request} if event.request else {}
                result = await self._call_text(event.delegation_id, TOOL_VBOT_REQUEST, arguments)
            answer = _answer_text(result) if result is not None else _DELEGATION_FAILED

            async def send_answer() -> None:
                if (
                    self._conversation is not None
                    or self._latest_delegation_id == event.delegation_id
                ):
                    await self._wire.deliver_result(
                        event.delegation_id, self._voice.secret_masker.mask(answer)
                    )

            send = send_answer
        else:
            if result is None:
                with LIVE_TOOL_WITHDRAWAL.set(event.withdrawn):
                    result = await self._call_text(event.call_id, event.name, event.arguments)
            if event.withdrawn.is_set():
                return False
            if result is None:
                result = live_failure("tool_failed", _TOOL_FAILED)

            async def send_result() -> None:
                projected = self._voice.model_tool_result(event.name, result)
                await self._wire.deliver_result(event.call_id, live_result_text(projected))

            send = send_result

        changed = (
            previous_work is not None
            and self._conversation is not None
            and _selection_changed(previous_work, self._conversation.work)
        )
        sent = await self._send_command(send, focus_changed=changed)
        return sent and result is not None and result.get("ok") is True

    async def _call_text(self, call_id: str, name: str, arguments: Any) -> JsonObject | None:
        """Run one call in the voice Session; ``None`` after an internal error."""
        timeout = self._delegation_timeout
        if name == TOOL_VBOT_REQUEST:
            timeout += _REQUEST_EXTRA_SECONDS
        task = asyncio.current_task()
        assert task is not None
        self._voice_calls[task] = self._voice.tool_name(name)
        try:
            async with self._delegation_slots:
                if self._closing or live_tool_withdrawn():
                    return None
                self._set_busy(1)
                try:
                    async with asyncio.timeout(timeout):
                        return await self._voice.run_tool(call_id, name, arguments)
                except TimeoutError:
                    _LOGGER.warning("Live Tool call timed out (call=%s)", self._log_id)
                    return live_failure(
                        "timeout",
                        _REQUEST_TIMED_OUT if name == TOOL_VBOT_REQUEST else _TOOL_TIMED_OUT,
                    )
                finally:
                    self._set_busy(-1)
        except Exception as exc:
            _LOGGER.warning(
                "Live Tool call failed unexpectedly (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
            return None
        finally:
            self._voice_calls.pop(task, None)

    async def _pump_audio(self) -> None:
        """Forward microphone audio in arrival order until the call ends."""

        while True:
            await self._audio_ready.wait()
            self._audio_ready.clear()
            while self._audio_backlog:
                pcm = self._audio_backlog.popleft()
                self._audio_backlog_bytes -= len(pcm)
                if self._closing:
                    continue
                try:
                    await self._wire.send_audio(pcm)
                except WireSendError:
                    # These frames belong to the lost connection. The reader
                    # may resume the call and the pump will forward fresh input.
                    self._audio_backlog.clear()
                    self._audio_backlog_bytes = 0
                    break

    async def _await_user_settled(self) -> None:
        """Wait for the user's unfinished transcript, if any, to finish."""
        try:
            async with asyncio.timeout(self._user_settle_timeout):
                await self._user_settled.wait()
        except TimeoutError:
            pass

    # -- voice Session records ----------------------------------------------

    def _record(self, record: WireCaption | str) -> None:
        if self._finishing:
            return
        self._records.append(record)
        self._record_ready.set()

    async def _record_in_order(self) -> None:
        """Store what was said and noted in the voice Session, in arrival order."""
        while not self._finishing or self._records:
            await self._record_ready.wait()
            self._record_ready.clear()
            await self._store_records()

    async def _store_records(self) -> None:
        while self._records:
            record = self._records.popleft()
            try:
                if isinstance(record, str):
                    await self._voice.record_note(record)
                else:
                    await self._store_caption(record)
            except Exception as exc:
                _LOGGER.warning(
                    "Live call record failed (call=%s error_type=%s)",
                    self._log_id,
                    type(exc).__name__,
                )

    async def _store_caption(self, caption: WireCaption) -> None:
        key = (caption.role, caption.turn) if caption.turn is not None else None
        previous = self._recorded_turns.get(key) if key is not None else None
        if previous is not None:
            # External Runs append only. Preserve the exact link even if the
            # original was still being written when the revision arrived.
            correction = {
                "message_id": previous,
                "role": caption.role,
                "text": self._voice.secret_masker.mask(caption.text),
            }
            await self._voice.record_note(LIVE_CORRECTION_PREFIX + quote_external_value(correction))
            return
        if caption.role == "user":
            saved = await self._voice.record_user(caption.text)
        else:
            saved = await self._voice.record_assistant(caption.text)
        if key is not None and saved is not None:
            self._recorded_turns[key] = saved

    def _publish_sessions(self) -> None:
        backend = self._backend.session_id if self._backend is not None else None
        sessions = {
            "type": "sessions",
            **({"work": self._conversation.work} if self._conversation is not None else {}),
            "voice": {"agent_id": self._voice.agent_id, "session_id": self._voice.session_id},
            "backend": (
                {"agent_id": LIVE_BACKEND_AGENT_ID, "session_id": backend}
                if backend is not None
                else None
            ),
        }
        if sessions != self._published_sessions:
            self._published_sessions = sessions
            self._publish(sessions)

    async def _watch_start(self) -> None:
        await asyncio.sleep(self._start_timeout)
        if self._phase == "connecting" and not self._done.is_set():
            # The ended line reports the start timeout; this is detail.
            _LOGGER.debug("Live call media did not connect in time (call=%s)", self._log_id)
            self.abort_soon("start_timeout")

    async def _abort(self) -> None:
        if self._phase not in {"closed", "failed"}:
            # Ask the provider to end the call so billing stops, without waiting.
            try:
                async with asyncio.timeout(_ABORT_CLOSE_TIMEOUT_SECONDS):
                    await self._send_command(self._wire.request_close, closing=True)
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                await finish_despite_cancel(self._teardown())
                raise
            await self._teardown()

    async def _teardown(self) -> None:
        for task in list(self._tasks):
            if not self._hangup_call(task):
                task.cancel()
        cancelled = False
        try:
            async with asyncio.timeout(_TEARDOWN_TIMEOUT_SECONDS):
                await self._wire.aclose()
                if self._reader is not None:
                    await asyncio.shield(self._reader)
        except TimeoutError, asyncio.CancelledError:
            # Only a cancellation of this task propagates, not the shielded reader's.
            current = asyncio.current_task()
            cancelled = current is not None and current.cancelling() > 0
        except Exception as exc:
            _LOGGER.warning(
                "Live call teardown failed (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
        # A failed transport close may leave the reader blocked on receive.
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
        # A cancelled closer still ends the call and publishes its final state.
        await self._finish(None)
        if cancelled:
            raise asyncio.CancelledError

    async def _finish(self, closed: WireClosed | None) -> None:
        if self._done.is_set() or self._finishing:
            return
        self._finishing = True
        self._record_ready.set()
        for task in list(self._tasks):
            if not self._hangup_call(task):
                task.cancel()
        watchdog = self._watchdog
        if watchdog is not None and watchdog is not asyncio.current_task():
            watchdog.cancel()

        reason: str | None
        if self._abort_reason is not None:
            reason = self._abort_reason
        elif not self._closing and self._expired(closed):
            reason = "expired"
        elif closed is not None and closed.confirmed:
            reason = closed.reason or "closed"
        elif self._closing:
            reason = "closed"
        else:
            reason = "connection_lost"
        self._closing = True
        usage = (closed.usage if closed is not None else None) or self._usage
        failed = reason in _FAILURES
        try:
            if self._usage_accounting is not None:
                await self._usage_accounting.finish(
                    self._usage_call_id,
                    usage=usage,
                    status="failed" if failed else "completed",
                    failure=(
                        "timeout"
                        if reason == "start_timeout"
                        else "provider"
                        if reason == "provider_error"
                        else "network"
                    ),
                )
        except Exception:
            _LOGGER.error(
                "Live call Usage could not be saved (call=%s)", self._log_id, exc_info=True
            )
            raise
        finally:
            # A terminal Provider event need not close its transport. Settle
            # Usage first so cancellation during socket cleanup cannot lose it.
            try:
                async with asyncio.timeout(_TEARDOWN_TIMEOUT_SECONDS):
                    await self._wire.aclose()
            except Exception as exc:
                _LOGGER.warning(
                    "Live call transport cleanup failed (call=%s error_type=%s)",
                    self._log_id,
                    type(exc).__name__,
                )
            finally:
                # An owner abort can arrive while transport cleanup is waiting.
                reason = self._abort_reason or reason
                failed = reason in _FAILURES
                self._set_phase("failed" if failed else "closed")
                self._publish({"type": "closed", "reason": reason, "usage": usage})
                # A lost connection or a start timeout is a failed call.
                _LOGGER.log(
                    logging.WARNING if failed else logging.INFO,
                    "Live call ended (call=%s target=%s reason=%s duration_s=%.1f)",
                    self._log_id,
                    self._target,
                    reason,
                    self._clock() - self._started_at,
                )
                try:
                    await settle_before_cancelling(self._end_sessions(_FAILURES.get(reason or "")))
                finally:
                    self._done.set()

    def _expired(self, closed: WireClosed | None) -> bool:
        """Whether the provider ended the call at its session limit."""
        if closed is not None and closed.reason in _EXPIRED_REASONS:
            return True
        return (
            self._expires_at is not None
            and self._clock() >= self._expires_at - _EXPIRY_TOLERANCE_SECONDS
        )

    async def _end_sessions(self, failure: str | None) -> None:
        """Stop the backend, store what is left, and end the voice Run; never raises."""
        try:
            if self._backend is not None:
                async with asyncio.timeout(_TEARDOWN_TIMEOUT_SECONDS):
                    if self._hangup_completed:
                        await self._backend.aclose(finish_request=True)
                    else:
                        await self._backend.aclose()
        except Exception as exc:
            _LOGGER.warning(
                "Live call backend cleanup failed (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
        try:
            pending = [task for task in self._voice_calls if self._hangup_call(task)]
            if pending:
                await asyncio.wait(pending, timeout=_RECORD_DRAIN_SECONDS)
            for task in list(self._tasks):
                task.cancel()
            if self._recorder is not None:
                try:
                    async with asyncio.timeout(_RECORD_DRAIN_SECONDS):
                        await self._recorder
                except TimeoutError:
                    _LOGGER.warning("Live call record drain timed out (call=%s)", self._log_id)
            await self._voice.finish(failure=failure)
        except Exception as exc:
            _LOGGER.warning(
                "Live call Session could not be closed (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
        finally:
            self._hosts.unbind(self._voice.session_id, self)

    def _hangup_call(self, task: asyncio.Task[Any]) -> bool:
        """A successful hangup closes media now and stores its outcome before teardown."""
        return self._hangup_completed and self._voice_calls.get(task) in {
            TOOL_END_CALL,
            TOOL_LIVE_SESSION,
            TOOL_VBOT_REQUEST,
        }

    def _save_usage(self) -> None:
        """Save the latest cumulative Usage in the background; the reader never waits."""
        if self._usage_accounting is None:
            return
        self._usage_dirty = True
        if self._usage_writer is None or self._usage_writer.done():
            self._usage_writer = asyncio.ensure_future(self._write_usage())
            self._usage_writer.set_name(f"live-call-usage:{self._log_id}")
            self._tasks.add(self._usage_writer)
            self._usage_writer.add_done_callback(self._tasks.discard)

    async def _write_usage(self) -> None:
        accounting = self._usage_accounting
        assert accounting is not None
        while self._usage_dirty:
            self._usage_dirty = False
            try:
                await accounting.update(self._usage_call_id, self._usage)
            except Exception as exc:
                # The close settles Usage again; a failed update never ends the call.
                if not self._usage_failure_logged:
                    self._usage_failure_logged = True
                    _LOGGER.warning(
                        "Live call Usage update failed (call=%s error_type=%s)",
                        self._log_id,
                        type(exc).__name__,
                    )

    async def _send_command(
        self,
        send: Callable[[], Awaitable[None]],
        *,
        closing: bool = False,
        focus_changed: bool = False,
        notice_id: str = "",
    ) -> bool:
        if self._done.is_set():
            return False
        try:
            async with self._send_lock:
                if self._closing and not closing:
                    return False
                if focus_changed:
                    # Order the fence with its result or announcement. No
                    # earlier notice can slip between them on the call.
                    await self._wire.focus_changed()
                await send()
            return True
        except WireSendError:
            if not focus_changed:
                self._handle(
                    WireProblem(
                        "notification_failed",
                        "Command delivery unconfirmed.",
                        notice_ids=(notice_id,) if notice_id else (),
                    )
                )
            return False
        except Exception as exc:
            _LOGGER.warning(
                "Live call command failed (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )
            return False

    def _spawn(self, coroutine: Awaitable[Any], *, name: str) -> None:
        task = asyncio.ensure_future(coroutine)
        task.set_name(name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning(
                "Live call task failed (call=%s error_type=%s)",
                self._log_id,
                type(task.exception()).__name__,
            )

    def _set_busy(self, delta: int) -> None:
        was_busy = self._busy > 0
        self._busy += delta
        if (self._busy > 0) != was_busy and not self._finishing:
            busy = self._busy > 0
            self._publish({"type": "activity", "busy": busy, "label": "working" if busy else None})

    def _set_phase(self, phase: str) -> None:
        if self._phase == phase:
            return
        self._phase = phase
        self._publish({"type": "state", "phase": phase})

    def _publish(self, update: JsonObject) -> None:
        try:
            self._host.publish(update)
        except Exception as exc:
            _LOGGER.warning(
                "Live call update delivery failed (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )

    def _publish_audio(self, event: WireAudio) -> None:
        try:
            self._host.publish_audio(
                event.pcm, generation=event.generation, start_samples=event.start_samples
            )
        except Exception as exc:
            _LOGGER.warning(
                "Live call audio delivery failed (call=%s error_type=%s)",
                self._log_id,
                type(exc).__name__,
            )


def _handoff_speech(said: list[tuple[str, str]], masker: SecretMasker) -> str:
    """Keep speaker labels intact. A quoted newline cannot introduce a user turn."""
    lines: list[str] = []
    remaining = 1500
    for role, text in reversed(said):
        label = f"{_ROLE_LABELS[role]}: "
        value = " ".join(masker.mask(text).splitlines())
        if len(label) + len(value) > remaining:
            # Never turn a fragment that may have lost a negation into an order.
            if not lines:
                return ""
            break
        lines.append(label + value)
        remaining -= len(lines[-1]) + 1
    return "\n".join(reversed(lines))


def _conversation_text(
    said: list[tuple[str, str]], partial: dict[str, str], masker: SecretMasker
) -> str:
    lines = [f"{_ROLE_LABELS.get(role, role)}: {masker.mask(text)}" for role, text in said]
    lines.extend(
        f"{_ROLE_LABELS.get(role, role)} (still speaking): {masker.mask_growing(text)}"
        for role, text in partial.items()
        if text
    )
    conversation = "\n".join(lines)
    return masker.guard_slice(conversation, -_CONVERSATION_MAX_CHARS, len(conversation))


def _answer_text(result: JsonObject) -> str:
    """The text a delegation answer speaks: the result's content or failure message."""
    if result.get("ok") is True:
        data = result.get("data")
        content = data.get("content") if isinstance(data, dict) else None
        if isinstance(content, str) and content.strip():
            return content
    error = result.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    return message if isinstance(message, str) and message.strip() else _DELEGATION_FAILED


def _render_notice(notice: LiveRunNotice, masker: SecretMasker, *, excerpt: bool = True) -> str:
    payload: JsonObject = {"run": notice.kind, "agent": masker.mask(notice.agent_id)}
    if notice.session_ref:
        payload["session"] = masker.mask(notice.session_ref)
    if excerpt:
        text = masker.mask(notice.excerpt).strip()
        payload["result_excerpt"] = masker.guard_slice(text, 0, _ANNOUNCEMENT_EXCERPT_CHARS)
        payload["excerpt_truncated"] = notice.truncated or len(text) > _ANNOUNCEMENT_EXCERPT_CHARS
    return f"{LIVE_UPDATE_PREFIX}: {json.dumps(payload, ensure_ascii=False)}"
