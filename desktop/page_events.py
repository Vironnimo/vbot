"""Pushes from the Desktop into the loaded page: Live voice requests, Voice updates,
requests to open a Session, application update restarts, and Desktop dictation.

The main window and Quick Chat use separate dispatchers:

- ``vbot-desktop-live`` (cancelable), ``detail``
  ``{action: "start" | "toggle", source: "wakeword" | "hotkey"}``: a wake phrase
  with the Live voice action or the global hotkey asks the page to start or
  toggle a Live voice call. The page acknowledges with ``preventDefault()``.
- ``vbot-desktop-voice``, ``detail`` ``{type: "status", status}`` or
  ``{type: "event", event}``: Voice status snapshots and events (see
  :mod:`desktop.wakeword.controller`).
- ``vbot-desktop-open-session`` (cancelable), ``detail`` ``{agent, session}``:
  a later ``--open-session`` launch asks the page to open that Session (the
  Agent address and the Session id). The page acknowledges with
  ``preventDefault()``.
- ``vbot-desktop-update``, ``detail`` ``{pending, restarting, failed}``: the
  Desktop's update restart status (see :mod:`desktop.restart`).
- ``vbot-desktop-restart`` (cancelable), ``detail`` ``{reason: "update"}``: the
  Desktop restarts into a newly activated version now. A page that handles it
  calls ``preventDefault()``, saves its edits and restarts through
  ``restartDesktop``; the Desktop restarts on its own shortly after or, for an
  unhandled request, at once.
- ``vbot-desktop-dictation``, ``detail`` ``{recording}``: whether a Desktop
  dictation records from the microphone right now (see :mod:`desktop.dictation`),
  so the page can hold a Live voice call meanwhile.
- ``vbot-quick-chat`` (popup only): visibility and pending image ids, never pixels.

``Window.evaluate_js`` blocks until the page answers and deadlocks on the GUI
thread, so one daemon thread (``vbot-desktop-page-events``) delivers every push
in order from one queue. Producers never block:

- Live requests: at most :data:`MAX_PENDING_LIVE_REQUESTS` wait; more are
  dropped, and a request older than :data:`MAX_LIVE_REQUEST_AGE_SECONDS` at
  delivery is dropped, so a call never starts long after the user asked;
- Voice events: at most :data:`MAX_PENDING_VOICE_EVENTS` wait; the oldest is
  dropped (the page notices the sequence gap and reads the status again);
- Voice status: at most one snapshot waits; a newer one replaces it at the
  tail so intervening events keep their sequence order;
- Session requests: at most one waits; a newer one replaces it where it waits;
- update status, dictation state and Quick Chat: at most one of each waits,
  like the Voice status;
- restart requests: at most one waits; a later one while it waits is dropped.

A page without handlers (the connection screen) ignores the events.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from desktop._windows import url_origin

logger = logging.getLogger("vbot.desktop.page_events")

LIVE_REQUEST_EVENT = "vbot-desktop-live"
VOICE_PUSH_EVENT = "vbot-desktop-voice"
OPEN_SESSION_EVENT = "vbot-desktop-open-session"
UPDATE_EVENT = "vbot-desktop-update"
RESTART_REQUEST_EVENT = "vbot-desktop-restart"
DICTATION_EVENT = "vbot-desktop-dictation"
COMPUTER_SHARING_EVENT = "vbot-desktop-computer-sharing"
LIVE_REQUEST_ACTIONS = frozenset({"start", "toggle"})
LIVE_REQUEST_SOURCES = frozenset({"wakeword", "hotkey"})
MAX_PENDING_LIVE_REQUESTS = 4
MAX_LIVE_REQUEST_AGE_SECONDS = 5.0
MAX_PENDING_VOICE_EVENTS = 64
_CLOSE_TIMEOUT_SECONDS = 1.0


def live_request_script(action: str, source: str) -> str:
    """Return JavaScript that dispatches one Live request and reports whether it was handled.

    The event is cancelable: the page calls ``preventDefault()`` to acknowledge
    it, so ``dispatchEvent`` returning ``false`` means handled.
    """
    detail = json.dumps({"action": action, "source": source})
    return (
        f"!window.dispatchEvent(new CustomEvent({json.dumps(LIVE_REQUEST_EVENT)}, "
        f"{{cancelable: true, detail: {detail}}}))"
    )


def _for_origin(script: str, origin: str) -> str:
    return f"window.location.origin === {json.dumps(origin)} && {script}"


def voice_push_script(detail: Mapping[str, Any], *, origin: str | None = None) -> str:
    """Return JavaScript that dispatches one Voice push with ``detail``."""
    script = (
        f"window.dispatchEvent(new CustomEvent({json.dumps(VOICE_PUSH_EVENT)}, "
        f"{{detail: {json.dumps(detail)}}}))"
    )
    # A result can still be queued when the user switches to another server.
    return _for_origin(script, origin) if origin else script


def open_session_script(agent: str, session: str) -> str:
    """Return JavaScript that asks the page to open one Session and reports whether it did.

    Like a Live request, the event is cancelable: ``dispatchEvent`` returning
    ``false`` means the page took the request.
    """
    detail = json.dumps({"agent": agent, "session": session})
    return (
        f"!window.dispatchEvent(new CustomEvent({json.dumps(OPEN_SESSION_EVENT)}, "
        f"{{cancelable: true, detail: {detail}}}))"
    )


def update_push_script(status: Mapping[str, Any]) -> str:
    """Return JavaScript that dispatches one update restart status."""
    return (
        f"window.dispatchEvent(new CustomEvent({json.dumps(UPDATE_EVENT)}, "
        f"{{detail: {json.dumps(dict(status))}}}))"
    )


def restart_request_script(reason: str) -> str:
    """Return JavaScript that offers the page a restart and reports whether it took it."""
    detail = json.dumps({"reason": reason})
    return (
        f"!window.dispatchEvent(new CustomEvent({json.dumps(RESTART_REQUEST_EVENT)}, "
        f"{{cancelable: true, detail: {detail}}}))"
    )


def dictation_push_script(recording: bool) -> str:
    """Return JavaScript that dispatches whether a Desktop dictation records."""
    detail = json.dumps({"recording": recording})
    return (
        f"window.dispatchEvent(new CustomEvent({json.dumps(DICTATION_EVENT)}, "
        f"{{detail: {detail}}}))"
    )


def computer_sharing_push_script(status: Mapping[str, Any]) -> str:
    """Dispatch this Desktop's public sharing state to its settings surface."""
    origin = url_origin(status.get("server_url"))
    if not origin:
        return "false"
    return (
        f"window.location.origin === {json.dumps(origin)} && "
        f"window.dispatchEvent(new CustomEvent({json.dumps(COMPUTER_SHARING_EVENT)}, "
        f"{{detail: {json.dumps(dict(status))}}}))"
    )


@dataclass
class _LiveRequest:
    action: str
    source: str
    requested_at: float
    origin: str


@dataclass
class _OpenSession:
    agent: str
    session: str
    origin: str
    handled: Future[bool]


@dataclass
class _UpdatePush:
    status: dict[str, Any]


@dataclass
class _ComputerSharingPush:
    status: dict[str, Any]


@dataclass
class _DictationPush:
    recording: bool


@dataclass
class _RestartRequest:
    on_result: Callable[[bool], None]


@dataclass
class _QuickChatPush:
    detail: dict[str, Any]
    origin: str


@dataclass
class _VoicePush:
    detail: dict[str, Any]
    origin: str

    @property
    def is_status(self) -> bool:
        return self.detail.get("type") == "status"


_Push = (
    _LiveRequest
    | _VoicePush
    | _OpenSession
    | _UpdatePush
    | _DictationPush
    | _RestartRequest
    | _ComputerSharingPush
    | _QuickChatPush
)


class PageEventDispatcher:
    """Deliver Live voice requests, Voice pushes, Session requests, update restarts and
    the Desktop dictation state.

    Delivery runs off the GUI thread. Implements the Voice event sink
    (``publish_status`` / ``publish_event``).
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._condition = threading.Condition()
        self._window: Any = None
        self._queue: deque[_Push] = deque()
        self._pending_status: _VoicePush | None = None
        self._pending_open: _OpenSession | None = None
        self._pending_quick_chat: _QuickChatPush | None = None
        self._pending_update: _UpdatePush | None = None
        self._pending_computer_sharing: _ComputerSharingPush | None = None
        self._pending_dictation: _DictationPush | None = None
        self._pending_restart: _RestartRequest | None = None
        self._live_count = 0
        self._event_count = 0
        self._thread: threading.Thread | None = None
        self._closed = False
        self._failing = False

    def attach_window(self, window: Any) -> None:
        """Bind the pywebview window whose page receives the pushes."""
        with self._condition:
            self._window = window

    def request_live(self, action: str, source: str, origin: str | None) -> None:
        """Queue one Live voice request; invalid or excess requests are dropped."""
        if action not in LIVE_REQUEST_ACTIONS or source not in LIVE_REQUEST_SOURCES:
            logger.warning(
                "Ignoring invalid Live voice request (action=%s, source=%s)", action, source
            )
            return
        with self._condition:
            if self._closed or not origin:
                return
            if self._live_count >= MAX_PENDING_LIVE_REQUESTS:
                logger.info("Dropping Live voice request; earlier requests are still pending")
                return
            self._live_count += 1
            self._enqueue_locked(_LiveRequest(action, source, self._clock(), origin))
        logger.info("Live voice requested (action=%s, source=%s)", action, source)

    def request_open_session(self, agent: str, session: str, origin: str | None) -> Future[bool]:
        """Report whether the main WebUI accepted this particular handoff."""
        handled: Future[bool] = Future()
        if not agent or not session:
            logger.warning("Ignoring a Session request without an Agent address or Session id")
            handled.set_result(False)
            return handled
        with self._condition:
            if self._closed or not origin:
                handled.set_result(False)
                return handled
            if self._pending_open is not None:
                replaced = self._pending_open.handled
                self._pending_open.agent = agent
                self._pending_open.session = session
                self._pending_open.origin = origin
                self._pending_open.handled = handled
                if replaced.set_running_or_notify_cancel():
                    replaced.set_result(False)
                return handled
            request = _OpenSession(agent, session, origin, handled)
            self._pending_open = request
            self._enqueue_locked(request)
        logger.info("Asking the page to open Session %s of %s", session, agent)
        return handled

    def publish_quick_chat(self, detail: dict[str, Any], origin: str) -> None:
        """Only the newest snapshot matters, even during rapid activation changes."""
        with self._condition:
            if self._closed:
                return
            if self._pending_quick_chat is not None:
                self._queue.remove(self._pending_quick_chat)
            self._pending_quick_chat = _QuickChatPush(detail, origin)
            self._enqueue_locked(self._pending_quick_chat)

    def publish_update(self, status: Mapping[str, Any]) -> None:
        """Queue an update restart status, replacing one that still waits."""
        with self._condition:
            if self._closed:
                return
            if self._pending_update is not None:
                self._pending_update.status = dict(status)
                return
            push = _UpdatePush(dict(status))
            self._pending_update = push
            self._enqueue_locked(push)

    def publish_dictation(self, recording: bool) -> None:
        """Queue the Desktop dictation recording state, replacing one that still waits."""
        with self._condition:
            if self._closed:
                return
            if self._pending_dictation is not None:
                self._pending_dictation.recording = recording
                return
            push = _DictationPush(recording)
            self._pending_dictation = push
            self._enqueue_locked(push)

    def publish_computer_sharing(self, status: Mapping[str, Any]) -> None:
        """Publish the latest local sharing state, retaining at most one waiting push."""
        with self._condition:
            if self._closed:
                return
            if self._pending_computer_sharing is not None:
                self._pending_computer_sharing.status = dict(status)
                return
            push = _ComputerSharingPush(dict(status))
            self._pending_computer_sharing = push
            self._enqueue_locked(push)

    def request_restart(self, on_result: Callable[[bool], None]) -> None:
        """Ask the page to restart; ``on_result`` learns whether the page took it.

        Runs ``on_result`` on the delivery thread, or on the caller if the thread
        cannot start. A failed delivery counts as not taken.
        """
        with self._condition:
            if self._closed or self._pending_restart is not None:
                return
            request = _RestartRequest(on_result)
            self._pending_restart = request
            if self._enqueue_locked(request):
                return
        self._deliver_restart(None, request)

    def publish_status(self, status: Mapping[str, Any], *, origin: str | None) -> None:
        """Queue a Voice status snapshot, replacing one that still waits."""
        detail = {"type": "status", "status": dict(status)}
        with self._condition:
            if self._closed or not origin:
                return
            if self._pending_status is not None:
                self._queue.remove(self._pending_status)
            push = _VoicePush(detail, origin)
            self._pending_status = push
            self._enqueue_locked(push)

    def publish_event(self, event: Mapping[str, Any], *, origin: str | None) -> None:
        """Queue a Voice event; the oldest waiting event is dropped beyond the bound."""
        with self._condition:
            if self._closed or not origin:
                return
            self._event_count += 1
            self._enqueue_locked(_VoicePush({"type": "event", "event": dict(event)}, origin))
            if self._event_count > MAX_PENDING_VOICE_EVENTS:
                oldest = next(
                    item
                    for item in self._queue
                    if isinstance(item, _VoicePush) and not item.is_status
                )
                self._queue.remove(oldest)
                self._event_count -= 1
                logger.debug("Dropping the oldest Voice event; the page is not keeping up")

    def close(self, *, wait: bool = True) -> None:
        """Stop delivering; waiting pushes are discarded."""
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._discard_pending_locked()
            self._condition.notify_all()
            thread = self._thread
        if wait and thread is not None:
            thread.join(_CLOSE_TIMEOUT_SECONDS)

    def _discard_pending_locked(self) -> None:
        self._queue.clear()
        self._live_count = self._event_count = 0
        self._pending_status = None
        if self._pending_open and self._pending_open.handled.set_running_or_notify_cancel():
            self._pending_open.handled.set_result(False)
        self._pending_open = None
        self._pending_quick_chat = None
        self._pending_update = None
        self._pending_computer_sharing = None
        self._pending_dictation = None
        self._pending_restart = None

    def _enqueue_locked(self, item: _Push) -> bool:
        self._queue.append(item)
        if self._thread is None:
            thread = threading.Thread(
                target=self._run, name="vbot-desktop-page-events", daemon=True
            )
            try:
                thread.start()
            except RuntimeError:
                self._discard_pending_locked()
                logger.warning("Desktop page delivery could not start", exc_info=True)
                return False
            self._thread = thread
        self._condition.notify()
        return True

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or bool(self._queue))
                if self._closed:
                    return
                item = self._queue.popleft()
                window = self._window
                if isinstance(item, _LiveRequest):
                    self._live_count -= 1
                elif isinstance(item, _OpenSession):
                    self._pending_open = None
                elif isinstance(item, _QuickChatPush):
                    self._pending_quick_chat = None
                elif isinstance(item, _UpdatePush):
                    self._pending_update = None
                elif isinstance(item, _ComputerSharingPush):
                    self._pending_computer_sharing = None
                elif isinstance(item, _DictationPush):
                    self._pending_dictation = None
                elif isinstance(item, _RestartRequest):
                    self._pending_restart = None
                elif item is self._pending_status:
                    self._pending_status = None
                else:
                    self._event_count -= 1
                status = (
                    dict(item.status)
                    if isinstance(item, _UpdatePush | _ComputerSharingPush)
                    else {}
                )
                recording = item.recording if isinstance(item, _DictationPush) else False
            if isinstance(item, _LiveRequest):
                self._deliver_live(window, item)
            elif isinstance(item, _OpenSession):
                self._deliver_open_session(window, item)
            elif isinstance(item, _QuickChatPush):
                if window is not None:
                    script = (
                        'window.dispatchEvent(new CustomEvent("vbot-quick-chat", '
                        f"{{detail: {json.dumps(item.detail)}}}))"
                    )
                    self._evaluate(window, _for_origin(script, item.origin), scoped=True)
            elif isinstance(item, _UpdatePush):
                if window is not None:
                    self._evaluate(window, update_push_script(status))
            elif isinstance(item, _DictationPush):
                if window is not None:
                    self._evaluate(window, dictation_push_script(recording))
            elif isinstance(item, _ComputerSharingPush):
                if window is not None:
                    self._evaluate(window, computer_sharing_push_script(status), scoped=True)
            elif isinstance(item, _RestartRequest):
                self._deliver_restart(window, item)
            elif isinstance(item, _VoicePush):
                self._deliver_voice(window, item)

    def _deliver_live(self, window: Any, request: _LiveRequest) -> None:
        if self._clock() - request.requested_at > MAX_LIVE_REQUEST_AGE_SECONDS:
            logger.info(
                "Dropping stale Live voice request (action=%s, source=%s)",
                request.action,
                request.source,
            )
            return
        if window is None:
            logger.debug("Dropping Live voice request; no window is attached")
            return
        handled = self._evaluate(
            window,
            _for_origin(live_request_script(request.action, request.source), request.origin),
            scoped=True,
        )
        if handled is not True:
            logger.debug(
                "Live voice request was not handled by the page (action=%s, source=%s)",
                request.action,
                request.source,
            )

    def _deliver_open_session(self, window: Any, request: _OpenSession) -> None:
        if not request.handled.set_running_or_notify_cancel():
            return
        if window is None:
            request.handled.set_result(False)
            logger.debug("Dropping the Session request; no window is attached")
            return
        handled = self._evaluate(
            window,
            _for_origin(open_session_script(request.agent, request.session), request.origin),
            scoped=True,
        )
        request.handled.set_result(handled is True)
        if handled is not True:
            logger.info(
                "The page did not open Session %s of %s; it shows no WebUI",
                request.session,
                request.agent,
            )

    def _deliver_restart(self, window: Any, request: _RestartRequest) -> None:
        handled = (
            self._evaluate(window, restart_request_script("update")) is True
            if window is not None
            else False
        )
        try:
            request.on_result(handled)
        except Exception:
            logger.exception("The restart request answer could not be handled")

    def _deliver_voice(self, window: Any, push: _VoicePush) -> None:
        if window is None:
            return
        try:
            script = voice_push_script(push.detail, origin=push.origin)
        except TypeError, ValueError:
            logger.exception("Voice push is not serializable; dropping it")
            return
        self._evaluate(window, script, scoped=True)

    def _evaluate(self, window: Any, script: str, *, scoped: bool = False) -> Any:
        try:
            # run_js applies the origin guard directly in the destination document.
            # evaluate_js passes the whole script to that page's eval first.
            result = window.run_js(script) if scoped else window.evaluate_js(script)
        except Exception:
            # One warning per failure streak: a closing window fails every push.
            if not self._failing:
                logger.warning("A Desktop push could not reach the page", exc_info=not scoped)
            self._failing = True
            return None
        self._failing = False
        return result
