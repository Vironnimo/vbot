"""Desktop dictation: record while the user speaks, then type the raw transcript.

The global shortcut (:data:`DICTATION_HOTKEY`, stored with the ``mode`` in the
``dictation`` settings section) works in any app while the Desktop runs:

- ``toggle`` mode: a press starts a recording, the next press ends it;
- ``hold`` mode: the recording runs while the combination is held; letting go
  of any of its keys ends it.

Escape cancels a recording or a running transcription. Each dictation (a
*take*) runs on its own thread (``vbot-dictation``): it opens its own capture of
the shared microphone (:class:`~desktop.speech.microphone.MicrophoneService`),
checks the server's speech-to-text in parallel (``vbot-dictation-prepare``),
uploads the recording to the server the window shows, and hands the stripped
transcript to the :class:`~desktop.dictation.insertion.TextInserter`. Cues of
the Desktop's :class:`~desktop.speech.cues.CuePlayer` mark the start (as soon as
the microphone delivers audio), the end, a cancel and a failure; audio during
the loud start of the listen cue is discarded so the cue is not transcribed.

A take has no length limit: it records until the user ends it. Long takes are
split into pieces at speech pauses (:mod:`desktop.dictation.pieces`), which
keeps every upload within the server's limit; each piece is transcribed on
``vbot-dictation-transcribe`` while the user keeps speaking, and the texts are
joined and inserted once at the end. A piece that cannot be transcribed ends
the take at once, so the user does not keep talking into nothing.

Only one take runs at a time; a press while one is transcribing is ignored. A
take that ends too short (under :data:`MIN_RECORDING_SECONDS`, for example a
tap in hold mode) is dropped like a cancel. A capture gap or microphone failure
ends the take with an explicit failure instead of inserting incomplete text.
The status keeps the latest failure
(``last_failure``) so the settings can explain a failure cue afterwards.
"""

from __future__ import annotations

import functools
import logging
import queue
import re
import threading
import unicodedata
from collections import deque
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any, Protocol

from desktop import settings as desktop_settings
from desktop._windows import url_origin
from desktop.dictation.insertion import (
    INSERT_CANCELLED,
    INSERT_CLIPBOARD,
    INSERT_PASTED,
    ClipboardTextInserter,
    TextInserter,
)
from desktop.dictation.pieces import (
    PIECE_SEARCH_SECONDS,
    PIECE_TARGET_SECONDS,
    PieceCutter,
    upload_pieces,
)
from desktop.hotkey import (
    HOTKEY_ERROR_INVALID,
    HotkeyApi,
    HotkeyController,
    HotkeyHandlers,
    HotkeyPreference,
)
from desktop.speech.cues import (
    CUE_CANCEL,
    CUE_DONE,
    CUE_FAILED,
    CUE_LISTEN,
    LISTEN_LOUD_SECONDS,
    CuePlayer,
)
from desktop.speech.destination import SpeechDestination
from desktop.speech.ducking import AudioDucking
from desktop.speech.microphone import MicrophoneService
from desktop.speech.server_client import (
    DEFAULT_WAV_UPLOAD_BUDGET_BYTES,
    ERROR_SERVER_UNREACHABLE,
    ERROR_SPEECH_TO_TEXT_UNAVAILABLE,
    ERROR_SPEECH_TO_TEXT_UNCONFIGURED,
    WAV_HEADER_BYTES,
    ServerAuthorization,
    SpeechRequestCancelled,
    SpeechServerClient,
    SpeechServerError,
    SpeechServerRejected,
)

logger = logging.getLogger("vbot.desktop.dictation")

DICTATION_HOTKEY = HotkeyPreference(
    section=desktop_settings.DICTATION_KEY,
    defaults={
        "enabled": False,
        "ctrl": True,
        "alt": True,
        "shift": False,
        "win": False,
        "key": "KeyD",
    },
    label="Dictation hotkey",
    thread_name="vbot-dictation-hotkey",
)

MODE_TOGGLE = "toggle"
MODE_HOLD = "hold"
MODES = frozenset({MODE_TOGGLE, MODE_HOLD})

STATE_IDLE = "idle"
STATE_RECORDING = "recording"
STATE_TRANSCRIBING = "transcribing"

ERROR_DICTATION_CONFIG_INVALID = "dictation_config_invalid"
# ``last_failure`` codes besides the speech server's and the microphone's.
ERROR_INSERT_FAILED = "insert_failed"
ERROR_DICTATION_FAILED = "dictation_failed"
ERROR_RECORDING_INTERRUPTED = "recording_interrupted"
ERROR_MICROPHONE_READ_FAILED = "microphone_read_failed"
NOTICE_INSERTED_TO_CLIPBOARD = "inserted_to_clipboard"
NOTICE_NOTHING_HEARD = "nothing_heard"

MIN_RECORDING_SECONDS = 0.3
# Recording continues this long after the end request, so the last word is not
# clipped when the shortcut comes right at its end.
TAIL_SECONDS = 0.2
# Audio this long after the microphone opened is dropped: the listen cue is loud
# then. It is shorter than anyone takes to start speaking after hearing the cue.
START_SKIP_SECONDS = LISTEN_LOUD_SECONDS + 0.05

_HOTKEY_FIELDS = ("enabled", "ctrl", "alt", "shift", "win", "key")
_MODE_KEY = "mode"
_UPLOAD_LIMIT_LIFETIME_SECONDS = 30 * 60
_SUBSCRIPTION_SECONDS = 30.0
_READ_TIMEOUT_SECONDS = 0.05
_CAPTURE_JOIN_SECONDS = 2.0
_STOP_JOIN_SECONDS = 2.0
_DONE_CUE_WAIT_SECONDS = 2.0  # Bound the Live hold when the playback driver stalls.
_SERVER_NOT_READY = frozenset(
    {ERROR_SERVER_UNREACHABLE, ERROR_SPEECH_TO_TEXT_UNCONFIGURED, ERROR_SPEECH_TO_TEXT_UNAVAILABLE}
)


class DictationPage(Protocol):
    """Where the page learns whether a dictation records (to hold a Live voice call)."""

    def publish_dictation(self, recording: bool) -> None: ...


class WakePhrases(Protocol):
    """Desktop Voice, which must not act on wake phrases spoken into a dictation."""

    def pause_wake_phrases(self, paused: bool) -> None: ...


SpeechClientFactory = Callable[[str, threading.Event], SpeechServerClient]


class _Cancelled(Exception):  # noqa: N818 - a signal, not a failure
    """The user cancelled, or the take was too short to keep."""


class _Failed(Exception):  # noqa: N818 - names the outcome
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Take:
    """One dictation from the start press to the inserted text."""

    def __init__(self, mode: str, target_window: int, server_url: str) -> None:
        self.mode = mode
        self.target_window = target_window
        self.server_url = server_url
        self.finish_requested = threading.Event()
        self.cancelled = threading.Event()
        self.server_problem: str | None = None  # set by the preparation thread
        self.budget_bytes: int | None = None
        self.thread: threading.Thread | None = None

    def cancel(self) -> bool:
        """Cancel once; ``True`` for the first request."""
        if self.cancelled.is_set():
            return False
        self.cancelled.set()
        return True


class DictationController:
    """Desktop dictation preference, its global shortcut, and the running take.

    :meth:`start` (after the window is shown) and :meth:`stop` (on exit; final)
    bound the shortcut's registration. Every public method is thread-safe. The
    shortcut handlers run on the hotkey thread and only flag the running take.
    ``cues`` is the Desktop's shared player (its owner closes it); without one
    the takes are silent. ``ducking`` lowers other apps while a take records.
    ``authorization`` signs the speech requests in to the
    server (``desktop.access.ServerAccess``).
    """

    def __init__(
        self,
        *,
        settings_path: Path | None,
        microphone: MicrophoneService,
        server_url: str,
        page: DictationPage,
        wake_phrases: WakePhrases | None = None,
        cues: CuePlayer | None = None,
        ducking: AudioDucking | None = None,
        inserter: TextInserter | None = None,
        client_factory: SpeechClientFactory | None = None,
        authorization: ServerAuthorization | None = None,
        own_server: Callable[[str], bool] = lambda _url: False,
        hotkey_supported: bool | None = None,
        hotkey_api_factory: Callable[[], HotkeyApi] | None = None,
        clock: Callable[[], float] = monotonic,
        piece_target_seconds: float = PIECE_TARGET_SECONDS,
        piece_search_seconds: float = PIECE_SEARCH_SECONDS,
    ) -> None:
        self._settings_path = settings_path
        self._microphone = microphone
        self._page = page
        self._wake_phrases = wake_phrases
        self._cues = cues
        self._ducking = ducking
        self._inserter_instance = inserter
        self._client_factory = client_factory or functools.partial(
            _create_client, authorization=authorization
        )
        self._clock = clock
        self._piece_target_seconds = piece_target_seconds
        self._piece_search_seconds = piece_search_seconds
        self._destination = SpeechDestination(server_url, own_server)
        self._hotkey = HotkeyController(
            preference=DICTATION_HOTKEY,
            destination=self._destination,
            settings_path=settings_path,
            handlers=HotkeyHandlers(
                on_press=self._on_press,
                on_release=self._on_release,
                on_escape=self._on_escape,
                on_failure=self._shortcut_failed,
            ),
            supported=hotkey_supported,
            api_factory=hotkey_api_factory,
        )
        self._lock = threading.Lock()
        self._mutation_lock = threading.Lock()
        self._server_url = server_url.strip()
        self._recent_upload_limit: tuple[int, float] | None = None
        self._switching = False
        self._running = False
        self._stopped = False
        self._take: _Take | None = None
        self._state = STATE_IDLE
        self._last_failure: dict[str, str] | None = None

    @property
    def supported(self) -> bool:
        """Whether this platform can register the global shortcut."""
        return self._hotkey.supported

    # -- Lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Register the saved shortcut when enabled."""
        with self._lock:
            if self._running or self._stopped:
                return
            self._running = True
        self._hotkey.start()

    def stop(self) -> None:
        """Unregister the shortcut and cancel a running take for good."""
        with self._lock:
            self._running = False
            self._stopped = True
            take = self._take
            if take is not None:
                take.cancel()
        self._hotkey.stop()
        if take is not None and take.thread is not None:
            take.thread.join(_STOP_JOIN_SECONDS)

    def set_server_url(self, server_url: str) -> None:
        """Follow the window's server; the next take transcribes there."""
        with self._mutation_lock:
            with self._lock:
                if url_origin(self._server_url) == url_origin(server_url):
                    return
                self._switching = True
                if self._take is not None:
                    self._take.cancel()
            try:
                self._hotkey.set_destination(url_origin(server_url))
            finally:
                with self._lock:
                    self._server_url = server_url.strip()
                    self._recent_upload_limit = None
                    self._switching = False

    def is_busy(self) -> bool:
        """Whether a take records or transcribes right now."""
        with self._lock:
            return self._take is not None

    # -- Settings ------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """Return ``{supported, enabled, hotkey, mode, error_code, state, last_failure}``."""
        with self._mutation_lock:
            return self._compose(self._hotkey.status())

    def update(self, changes: object) -> dict[str, Any]:
        """Apply a partial change of the shortcut (``enabled``, ``ctrl``, ``alt``,
        ``shift``, ``win``, ``key``) and ``mode``; returns the status.

        An invalid combination reports ``hotkey_invalid``, an invalid mode or a
        non-object ``dictation_config_invalid``; neither persists anything.
        """
        if not isinstance(changes, Mapping) or (
            _MODE_KEY in changes
            and (not isinstance(changes[_MODE_KEY], str) or changes[_MODE_KEY] not in MODES)
        ):
            return {**self.status(), "error_code": ERROR_DICTATION_CONFIG_INVALID}
        hotkey_changes = {name: changes[name] for name in _HOTKEY_FIELDS if name in changes}
        mode_change = {_MODE_KEY: changes[_MODE_KEY]} if _MODE_KEY in changes else {}
        with self._mutation_lock:
            if hotkey_changes:
                hotkey_status = self._update_shortcut(hotkey_changes, mode_change)
            else:
                hotkey_status = self._hotkey.status()
            if mode_change and hotkey_status["error_code"] != HOTKEY_ERROR_INVALID:
                if not hotkey_changes:
                    desktop_settings.update_section(
                        desktop_settings.DICTATION_KEY,
                        lambda section: {**section, **mode_change},
                        self._settings_path,
                    )
                logger.info("Dictation mode set to %s", mode_change[_MODE_KEY])
            return self._compose(hotkey_status)

    def _update_shortcut(
        self, changes: dict[str, Any], mode_change: dict[str, Any]
    ) -> dict[str, Any]:
        with self._lock:
            self._switching = True
        try:
            status = self._hotkey.update(
                changes, section_changes=mode_change, before_reregister=self._changing_shortcut
            )
            if status["error_code"] not in (None, HOTKEY_ERROR_INVALID):
                self._shortcut_failed()
            return status
        finally:
            with self._lock:
                self._switching = False

    def _cancel_active_take(self) -> bool:
        with self._lock:
            return self._state != STATE_IDLE and self._take is not None and self._take.cancel()

    def _shortcut_failed(self) -> None:
        if self._cancel_active_take():
            self._play(CUE_FAILED)

    def _changing_shortcut(self, enabled: bool) -> None:
        """Settle the take before its shortcut stops observing the original keys."""
        with self._lock:
            if self._take is not None:
                if not enabled:
                    self._take.cancel()
                elif self._take.mode == MODE_HOLD:
                    self._take.finish_requested.set()

    def _settings(self) -> dict[str, Any]:
        return desktop_settings.read_section(desktop_settings.DICTATION_KEY, self._settings_path)

    @staticmethod
    def _mode(section: Mapping[str, Any]) -> str:
        mode = section.get(_MODE_KEY)
        return mode if isinstance(mode, str) and mode in MODES else MODE_TOGGLE

    def _compose(self, hotkey_status: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            state = self._state
            last_failure = dict(self._last_failure) if self._last_failure else None
        return {
            **hotkey_status,
            "mode": self._mode(self._settings()),
            "state": state,
            "last_failure": last_failure,
        }

    # -- Shortcut handlers (hotkey thread) -----------------------------------

    def _on_press(self) -> None:
        with self._lock:
            if not self._running or self._switching:
                return
            take = self._take
            if take is None:
                try:
                    self._begin_locked()
                    return
                except Exception:
                    logger.exception("Dictation could not start")
                    self._remember_failure_locked(ERROR_DICTATION_FAILED)
        if take is None:
            self._play(CUE_FAILED)
            self._page.publish_dictation(False)
        elif take.mode == MODE_TOGGLE:
            take.finish_requested.set()

    def _on_release(self) -> None:
        with self._lock:
            take = self._take
        if take is not None and take.mode == MODE_HOLD:
            take.finish_requested.set()

    def _on_escape(self) -> None:
        if self._cancel_active_take():
            logger.info("Dictation cancelled")
            self._play(CUE_CANCEL)

    def _begin_locked(self) -> None:
        section = self._settings()
        hotkey = section.get("hotkey")
        if not isinstance(hotkey, dict) or not self._destination.enabled(hotkey):
            return
        mode = self._mode(section)
        take = _Take(mode, self._inserter().foreground_window(), self._server_url)
        if self._recent_upload_limit is not None:
            limit, expires_at = self._recent_upload_limit
            if self._clock() < expires_at:
                take.budget_bytes = limit
        take.thread = threading.Thread(
            target=self._run_take, args=(take,), name="vbot-dictation", daemon=True
        )
        # Commit the take only once it owns a thread that can finish it.
        take.thread.start()
        self._take = take
        self._state = STATE_RECORDING
        logger.info("Dictation started (mode=%s)", mode)

    def _remember_failure_locked(self, code: str) -> None:
        self._last_failure = {"code": code, "at": datetime.now(UTC).isoformat(timespec="seconds")}

    # -- Take (take thread) --------------------------------------------------

    def _run_take(self, take: _Take) -> None:
        self._hotkey.arm_escape(True)
        failure: str | None = None
        try:
            self._dictate(take)
        except _Cancelled:
            pass
        except _Failed as exc:
            failure = exc.code
        except Exception:
            logger.exception("Dictation failed")
            failure = ERROR_DICTATION_FAILED
        finally:
            self._hotkey.arm_escape(False)
            with self._lock:
                self._state = STATE_IDLE
                # A read or a request already in flight can fail after cancellation.
                if take.cancelled.is_set():
                    failure = None
                elif failure is not None:
                    self._remember_failure_locked(failure)
            if failure is not None:
                logger.warning("Dictation ended without inserting text: %s", failure)
                self._play(CUE_FAILED)
            try:
                self._announce_recording(False)
            finally:
                with self._lock:
                    self._take = None

    def _dictate(self, take: _Take) -> None:
        if not take.server_url:
            raise _Failed(ERROR_SERVER_UNREACHABLE)
        client = self._client_factory(take.server_url, take.cancelled)
        try:
            preparation = threading.Thread(
                target=_prepare_server,
                args=(take, client),
                name="vbot-dictation-prepare",
                daemon=True,
            )
            preparation.start()
            transcriber = _Transcriber(take, client, preparation)
            try:
                self._announce_recording(True)
                try:
                    release_ducking = self._ducking.hold() if self._ducking else None
                    try:
                        self._record(take, transcriber)
                    finally:
                        if release_ducking is not None:
                            release_ducking()
                    self._play_done(take)
                finally:
                    with self._lock:
                        self._state = STATE_TRANSCRIBING
                    self._announce_recording(False)
                text = transcriber.finish()
                if transcriber.reduced_upload_limit is not None:
                    with self._lock:
                        if not take.cancelled.is_set() and self._server_url == take.server_url:
                            self._recent_upload_limit = (
                                transcriber.reduced_upload_limit,
                                self._clock() + _UPLOAD_LIMIT_LIFETIME_SECONDS,
                            )
            finally:
                transcriber.stop()
        finally:
            client.close()
        if take.cancelled.is_set():
            raise _Cancelled
        self._insert(take, text)

    def _play(self, cue: str) -> None:
        if self._cues is not None:
            self._cues.play(cue)

    def _play_done(self, take: _Take) -> None:
        """Keep Live voice held through playback. Cancelling drops a still-queued cue."""
        if take.cancelled.is_set():
            raise _Cancelled
        if self._cues is None:
            return
        deadline = monotonic() + _DONE_CUE_WAIT_SECONDS
        finished = self._cues.play(CUE_DONE)
        while True:
            if take.cancelled.is_set():
                with self._lock:
                    stopping = self._stopped
                if finished.cancel() or stopping:
                    raise _Cancelled
            remaining = deadline - monotonic()
            if remaining <= 0:
                finished.cancel()  # A cue still queued must not sound after releasing the hold.
                return
            try:
                finished.result(timeout=min(_READ_TIMEOUT_SECONDS, remaining))
                return
            except TimeoutError:
                continue

    def _announce_recording(self, recording: bool) -> None:
        """While a take records, the page holds a Live call and wake phrases pause."""
        self._page.publish_dictation(recording)
        if self._wake_phrases is not None:
            try:
                self._wake_phrases.pause_wake_phrases(recording)
            except Exception:
                logger.warning("Dictation could not pause the wake phrases", exc_info=True)

    def _record(self, take: _Take, transcriber: _Transcriber) -> None:
        """Record until the take ends, handing each finished piece to ``transcriber``."""
        # Imported per take: the capture stack (numpy) stays out of Desktop startup.
        from desktop.speech.capture import (
            CAPTURE_CAPTURING,
            CAPTURE_OPENING,
            ERROR_MICROPHONE_UNAVAILABLE,
            GAP_READ_FAILED,
            AudioBlock,
            CaptureGap,
        )

        stop = threading.Event()
        # Without echo cancellation: a take starts a new canceller, which needs
        # 10-20 s of playback to learn that no echo returns (a headset) and
        # until then removes the user's speech along with whatever plays.
        capture = self._microphone.create_capture(
            on_status=lambda _status: None, stop_event=stop, echo_cancellation=False
        )
        subscription = capture.subscribe(max_seconds=_SUBSCRIPTION_SECONDS)
        capture.start()
        cutter = PieceCutter(
            budget_bytes=lambda: take.budget_bytes or DEFAULT_WAV_UPLOAD_BUDGET_BYTES,
            target_seconds=self._piece_target_seconds,
            search_seconds=self._piece_search_seconds,
        )
        seconds = 0.0
        skipped = 0.0
        stream_opened = False
        has_audio = False
        end_at: float | None = None
        buffered: deque[AudioBlock | CaptureGap] | None = None
        try:
            while True:
                if take.cancelled.is_set():
                    raise _Cancelled
                if take.server_problem is not None:
                    raise _Failed(take.server_problem)
                if transcriber.failure is not None:
                    raise _Failed(transcriber.failure)
                # An end requested before the start cue (a tap) drops the take.
                if take.finish_requested.is_set() and end_at is None:
                    if not has_audio:
                        if self._cancel_active_take():
                            self._play(CUE_CANCEL)
                        raise _Cancelled
                    end_at = self._clock() + TAIL_SECONDS
                if buffered is None:
                    state = capture.status.state
                    if state == CAPTURE_CAPTURING:
                        stream_opened = True
                    elif stream_opened:
                        raise _Failed(ERROR_MICROPHONE_READ_FAILED)
                    elif state != CAPTURE_OPENING:
                        raise _Failed(ERROR_MICROPHONE_UNAVAILABLE)
                    if end_at is not None and self._clock() >= end_at:
                        # The microphone can be ahead of the piece cutter. Freeze
                        # its pending audio before stopping capture closes the queue.
                        buffered = subscription.drain_pending()
                        if buffered is None:
                            raise _Failed(ERROR_MICROPHONE_READ_FAILED)
                        stop.set()
                        continue
                    item = subscription.read(timeout=_READ_TIMEOUT_SECONDS)
                elif buffered:
                    item = buffered.popleft()
                else:
                    break
                if isinstance(item, CaptureGap):
                    logger.debug("Dictation capture lost audio (reason=%s)", item.reason)
                    raise _Failed(
                        ERROR_MICROPHONE_READ_FAILED
                        if item.reason == GAP_READ_FAILED
                        else ERROR_RECORDING_INTERRUPTED
                    )
                if not isinstance(item, AudioBlock):
                    continue
                if not has_audio:
                    if take.finish_requested.is_set() or take.cancelled.is_set():
                        continue
                    has_audio = True
                    self._play(CUE_LISTEN)
                    continue  # This block arrived before the cue.
                if skipped < START_SKIP_SECONDS:
                    skipped += item.duration
                    continue
                seconds += item.duration
                for piece in cutter.add(item.recording, item.recording_rate, item.duration):
                    transcriber.submit(piece.pcm, piece.rate, piece.seconds)
        finally:
            stop.set()
            subscription.close()
            capture.join(_CAPTURE_JOIN_SECONDS)
        if seconds < MIN_RECORDING_SECONDS:
            logger.info("Dictation too short (%.2f s); dropped", seconds)
            if self._cancel_active_take():
                self._play(CUE_CANCEL)
            raise _Cancelled
        last = cutter.finish()
        if last is not None:
            transcriber.submit(last.pcm, last.rate, last.seconds)
        logger.info("Dictation recorded %.1f s", seconds)

    def _insert(self, take: _Take, text: str) -> None:
        if not text:
            raise _Failed(NOTICE_NOTHING_HEARD)
        outcome = self._inserter().insert(text, take.target_window, cancel=take.cancelled)
        if outcome == INSERT_CANCELLED:
            raise _Cancelled
        if outcome == INSERT_PASTED:
            logger.info("Dictation inserted %d characters", len(text))
            return
        if outcome == INSERT_CLIPBOARD:
            raise _Failed(NOTICE_INSERTED_TO_CLIPBOARD)
        raise _Failed(ERROR_INSERT_FAILED)

    def _inserter(self) -> TextInserter:
        # Created on first use: the Win32 binding exists only on Windows.
        if self._inserter_instance is None:
            self._inserter_instance = ClipboardTextInserter()
        return self._inserter_instance


# Word boundaries in these scripts normally have no separator. Hangul uses spaces.
_UNSPACED = re.compile(
    r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3000-\u30ff"
    r"\u3400-\u9fff\uf900-\ufaff\uff01-\uff9f\U00020000-\U000323af]"
)
# German low quotes close with English opening marks. Guillemets can face either way.
_QUOTE_PAIRS = {"„": "“", "‚": "‘", "“": "”", "‘": "’", "«": "»", "»": "«", "‹": "›", "›": "‹"}


def _join_transcripts(texts: list[str]) -> str:
    """Separate words at upload cuts without changing text inside each piece."""
    parts: list[str] = []
    expected_quotes: list[str] = []
    ends_with_opener = False
    for text in texts:
        # Drop upload padding, not an explicit line break between utterances.
        text = text.strip(" \t")
        if not text:
            continue
        if parts:
            left, right = parts[-1][-1], text[0]
            if not (
                left.isspace()
                or right.isspace()
                or right in ".,?!:;…。，、？！：；،؛؟”’"
                or (expected_quotes and right == expected_quotes[-1])
                or unicodedata.category(right) in {"Pe", "Mn", "Mc"}
                or unicodedata.category(left) == "Ps"
                or ends_with_opener
                or (_UNSPACED.match(left) and _UNSPACED.match(right))
            ):
                parts.append(" ")
        parts.append(text)
        for char in text:
            ends_with_opener = False
            if expected_quotes and char == expected_quotes[-1]:
                expected_quotes.pop()
            elif char in _QUOTE_PAIRS:
                expected_quotes.append(_QUOTE_PAIRS[char])
                ends_with_opener = True
    return "".join(parts).strip()


class _Transcriber:
    """Transcribes a take's pieces in order on one thread while the take records.

    The first piece waits for the server check. The first failure stops the
    work and is reported through :attr:`failure`; later pieces are not sent.
    """

    def __init__(
        self, take: _Take, client: SpeechServerClient, preparation: threading.Thread
    ) -> None:
        self._take = take
        self._client = client
        self._preparation = preparation
        self._pieces: queue.SimpleQueue[tuple[bytes, int, float] | None] = queue.SimpleQueue()
        self._texts: list[str] = []
        self.reduced_upload_limit: int | None = None
        self._stopped = threading.Event()
        self.failure: str | None = None
        self._thread = threading.Thread(
            target=self._run, name="vbot-dictation-transcribe", daemon=True
        )
        self._thread.start()

    def submit(self, pcm: bytes, rate: int, seconds: float) -> None:
        self._pieces.put((pcm, rate, seconds))

    def finish(self) -> str:
        """Wait for every submitted piece; returns their joined texts."""
        self._pieces.put(None)
        while self._thread.is_alive():
            if self._take.cancelled.is_set():
                raise _Cancelled
            self._thread.join(_READ_TIMEOUT_SECONDS)
        if self._take.cancelled.is_set():
            raise _Cancelled
        if self.failure is not None:
            raise _Failed(self.failure)
        return _join_transcripts(self._texts)

    def stop(self) -> None:
        """Send no further piece (the take ended without :meth:`finish`)."""
        self._stopped.set()
        self._pieces.put(None)

    def _run(self) -> None:
        # Its verdict is more precise than a failed upload's.
        self._preparation.join()
        while True:
            item = self._pieces.get()
            if item is None or self._stopped.is_set() or self._take.cancelled.is_set():
                return
            if self._take.server_problem is not None:
                self.failure = self._take.server_problem
                return
            pcm, rate, _seconds = item
            try:
                self._transcribe(pcm, rate)
            except SpeechRequestCancelled:
                return
            except SpeechServerError as exc:
                self.failure = exc.error_code
                return
            except Exception:
                logger.exception("Dictation could not transcribe a piece")
                self.failure = ERROR_DICTATION_FAILED
                return

    def _transcribe(self, pcm: bytes, rate: int) -> None:
        """Retry only rejected audio, keeping the accepted pieces in spoken order."""
        from desktop.speech.capture import encode_wav

        if self._stopped.is_set() or self._take.cancelled.is_set():
            raise SpeechRequestCancelled
        budget = self._take.budget_bytes or DEFAULT_WAV_UPLOAD_BUDGET_BYTES
        if len(pcm) + WAV_HEADER_BYTES > budget:
            for piece in upload_pieces(pcm, rate, budget):
                self._transcribe(piece.pcm, rate)
            return
        try:
            text = self._client.transcribe(encode_wav(pcm, rate), filename="dictation.wav")
        except SpeechServerRejected as exc:
            # Two whole PCM16 halves, each long enough to transcribe. A proxy
            # rejecting every upload must not turn speech into individual samples.
            half = len(pcm) // 4 * 2
            if exc.status_code != 413 or half < 2 * rate * MIN_RECORDING_SECONDS:
                raise
            self.reduced_upload_limit = WAV_HEADER_BYTES + half
            self._take.budget_bytes = self.reduced_upload_limit
            self._transcribe(pcm, rate)
            return
        self._texts.append(text)
        logger.info(
            "Dictation piece %d transcribed (%.1f s)", len(self._texts), len(pcm) / (2 * rate)
        )


def _prepare_server(take: _Take, client: SpeechServerClient) -> None:
    """Check speech-to-text and warm it up while the user speaks."""
    try:
        problem = client.speech_readiness()
        if problem in _SERVER_NOT_READY:
            take.server_problem = problem
            return
        client.prepare_transcription()
        reported = client.wav_upload_budget_bytes()
        take.budget_bytes = min(reported, take.budget_bytes or reported)
    except SpeechRequestCancelled:
        return
    except SpeechServerError as exc:
        take.server_problem = exc.error_code
    except Exception:
        logger.warning("Dictation could not prepare the server", exc_info=True)


def _create_client(
    server_url: str, cancel: threading.Event, *, authorization: ServerAuthorization | None
) -> SpeechServerClient:
    return SpeechServerClient(server_url, cancel=cancel, authorization=authorization)
