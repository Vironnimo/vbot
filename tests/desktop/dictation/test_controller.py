"""Desktop dictation: shortcut modes, cancel, failures, and the stored preference."""

from __future__ import annotations

import io
import json
import threading
import wave
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, override

import numpy as np
import pytest

from desktop import hotkey, settings
from desktop.dictation import controller as dictation
from desktop.dictation.controller import (
    DictationController,
)
from desktop.dictation.insertion import (
    INSERT_CANCELLED,
    INSERT_CLIPBOARD,
    INSERT_FAILED,
    INSERT_PASTED,
)
from desktop.dictation.pieces import PieceCutter
from desktop.speech.capture import CaptureGap, CaptureSubscription
from desktop.speech.microphone import MicrophoneService
from desktop.speech.server_client import SpeechServerError, SpeechServerRejected
from tests.desktop.hotkey_test_support import FakeHotkeyApi
from tests.desktop.speech.speech_test_support import (
    FakeInputStream,
    FakeSoundDevice,
    Overflow,
    silence,
    tone,
    wait_until,
)

TARGET_WINDOW = 7
HELD_KEYS = {ord("D"), hotkey.VK_CONTROL, hotkey.VK_MENU}
SERVER_URL = "http://server.lan:8420"
ESCAPE_REGISTRATION = (hotkey.ESCAPE_HOTKEY_ID, hotkey.MOD_NOREPEAT, hotkey.VK_ESCAPE)
RATE = 16000
LEAD_IN = silence(0.4, RATE)  # covers the audio dropped under the start cue
WORD = tone(0.6, RATE)


class StepClock:
    """The controller's clock: every reading moves it on by 5 ms.

    The take reads it once per round of its recording loop, and a round takes
    the next waiting audio block. The 0.2 s tail after an end request thus
    lasts about forty rounds instead of wall-clock time, in which a loaded
    machine may deliver too little fake audio for the take to count.
    """

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 0.005
        return self.now


class FakeMicrophone(FakeSoundDevice):
    """Opens only while ``can_open`` is set, so a test can hold a take before its first audio."""

    def __init__(self) -> None:
        super().__init__(pace=0.0025)
        self.can_open = threading.Event()
        self.can_open.set()

    @override
    def InputStream(  # noqa: N802 - mirrors sounddevice.InputStream
        self,
        *,
        samplerate: int,
        channels: int,
        dtype: str,
        blocksize: int,
        device: int,
        latency: str,
    ) -> FakeInputStream:
        assert self.can_open.wait(5)
        return super().InputStream(
            samplerate=samplerate,
            channels=channels,
            dtype=dtype,
            blocksize=blocksize,
            device=device,
            latency=latency,
        )


class FakeServer:
    """Speech server double behind the controller's client factory."""

    def __init__(self) -> None:
        self.readiness: str | None = None
        self.transcript: str | Exception = "  Hallo Welt  "
        self.release_transcription = threading.Event()
        self.release_transcription.set()
        self.transcribing = threading.Event()
        self.transcribed = threading.Event()
        self.uploads: list[bytes] = []
        self.urls: list[str] = []
        self.cancel: threading.Event | None = None
        # Supply a transcript per upload that holds sound, "" for silence.
        self.numbered: Callable[[int], str] | None = None
        self.budget_bytes: int | SpeechServerError = 10_000_000
        self.release_budget = threading.Event()
        self.release_budget.set()

    def client(self, server_url: str, cancel: threading.Event) -> Any:
        self.urls.append(server_url)
        self.cancel = cancel
        return _FakeClient(self)


@dataclass
class _FakeClient:
    server: FakeServer

    def speech_readiness(self) -> str | None:
        return self.server.readiness

    def prepare_transcription(self) -> str | None:
        return "loaded"

    def wav_upload_budget_bytes(self) -> int:
        assert self.server.release_budget.wait(5)
        budget = self.server.budget_bytes
        if isinstance(budget, SpeechServerError):
            raise budget
        return budget

    def transcribe(self, audio: bytes, *, filename: str) -> str:
        self.server.uploads.append(audio)
        self.server.transcribing.set()
        assert self.server.release_transcription.wait(5)
        self.server.transcribed.set()
        if isinstance(self.server.transcript, Exception):
            raise self.server.transcript
        if self.server.numbered is not None:
            heard = [upload for upload in self.server.uploads if _energy(upload) > 0]
            return self.server.numbered(len(heard)) if _energy(audio) > 0 else ""
        return self.server.transcript

    def close(self) -> None:
        pass


@dataclass
class FakeInserter:
    outcome: str = INSERT_PASTED
    inserted: list[tuple[str, int]] = field(default_factory=list)
    wait_for_cancel: bool = False
    inserting: threading.Event = field(default_factory=threading.Event)

    def foreground_window(self) -> int:
        return TARGET_WINDOW

    def insert(self, text: str, target_window: int, *, cancel: threading.Event) -> str:
        if self.wait_for_cancel:
            self.inserting.set()
            assert cancel.wait(1)
            return INSERT_CANCELLED
        self.inserted.append((text, target_window))
        return self.outcome


@dataclass
class FakeCues:
    played: list[str] = field(default_factory=list)
    done_playback: Future[None] | None = None

    def play(self, cue: str) -> Future[None]:
        self.played.append(cue)
        if cue == "done" and self.done_playback is not None:
            return self.done_playback
        finished: Future[None] = Future()
        finished.set_result(None)
        return finished


@dataclass
class FakeDucking:
    """Records when a take asks other apps to play quieter, and when it lets go."""

    calls: list[str] = field(default_factory=list)

    def hold(self) -> Callable[[], None]:
        self.calls.append("hold")
        return lambda: self.calls.append("release")


@dataclass
class FakePage:
    """The page and the Voice controller: both learn when a take records."""

    recording: list[bool] = field(default_factory=list)
    wake_phrases_paused: list[bool] = field(default_factory=list)

    def publish_dictation(self, recording: bool) -> None:
        self.recording.append(recording)

    def pause_wake_phrases(self, paused: bool) -> None:
        self.wake_phrases_paused.append(paused)


@dataclass
class Rig:
    controller: DictationController
    sd: FakeMicrophone
    server: FakeServer
    inserter: FakeInserter
    cues: FakeCues
    page: FakePage
    apis: list[FakeHotkeyApi]
    path: Path
    echo_stages: list[str]

    def inserted_text(self) -> str:
        assert len(self.inserter.inserted) == 1
        return self.inserter.inserted[0][0]

    @property
    def api(self) -> FakeHotkeyApi:
        return self.apis[-1]

    def press(self) -> None:
        self.api.messages.put((hotkey.WM_HOTKEY, hotkey.HOTKEY_ID))

    def escape(self) -> None:
        wait_until(lambda: ESCAPE_REGISTRATION in self.api.registrations())
        self.api.messages.put((hotkey.WM_HOTKEY, hotkey.ESCAPE_HOTKEY_ID))

    def wait_idle(self) -> None:
        wait_until(lambda: not self.controller.is_busy())

    def start_take(self) -> None:
        """Press, then wait until the microphone delivered a spoken word to the take."""
        self.sd.feed(LEAD_IN, WORD)
        self.press()
        wait_until(lambda: "listen" in self.cues.played and self.sd.drained)

    def dictate(self) -> None:
        """One toggle take: start, speak, end."""
        self.start_take()
        self.press()
        self.wait_idle()


@pytest.fixture
def make_rig(tmp_path: Path) -> Iterator[Any]:
    rigs: list[Rig] = []

    def make(*, mode: object = "toggle", server_url: str = SERVER_URL, **options: Any) -> Rig:
        path = tmp_path / "settings.json"
        path.write_text(
            json.dumps(
                {
                    # Enabled: a take records without it all the same.
                    "microphone": {"echo_cancellation": True},
                    "dictation": {"hotkey": {"enabled": True}, "mode": mode},
                }
            ),
            encoding="utf-8",
        )
        sd = FakeMicrophone()
        server, inserter, cues, page = FakeServer(), FakeInserter(), FakeCues(), FakePage()
        apis: list[FakeHotkeyApi] = []
        echo_stages: list[str] = []

        def api_factory() -> FakeHotkeyApi:
            apis.append(FakeHotkeyApi())
            return apis[-1]

        controller = DictationController(
            settings_path=path,
            microphone=MicrophoneService(
                settings_path=path,
                audio_backend=sd,
                echo_stage_factory=lambda: echo_stages.append("created"),
            ),
            server_url=server_url,
            own_server=lambda origin: origin == SERVER_URL,
            page=page,
            wake_phrases=page,
            cues=cues,  # type: ignore[arg-type]
            inserter=inserter,
            client_factory=server.client,
            hotkey_supported=True,
            hotkey_api_factory=api_factory,
            clock=StepClock(),
            **options,
        )
        controller.start()
        rig = Rig(controller, sd, server, inserter, cues, page, apis, path, echo_stages)
        rigs.append(rig)
        return rig

    yield make
    for rig in rigs:
        rig.server.release_budget.set()
        rig.sd.can_open.set()
        rig.server.release_transcription.set()
        rig.controller.stop()


def _samples(audio: bytes | np.ndarray) -> np.ndarray:
    if isinstance(audio, np.ndarray):
        return audio.astype(np.int64)
    with wave.open(io.BytesIO(audio)) as wav_file:
        frames = wav_file.readframes(wav_file.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.int64)


def _energy(audio: bytes | np.ndarray) -> int:
    return int(np.abs(_samples(audio)).sum())


def test_a_toggle_take_records_until_the_second_press_and_types_the_stripped_transcript(
    make_rig: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ducking = FakeDucking()
    rig = make_rig(ducking=ducking)
    snapshots: list[tuple[bool, str]] = []
    publish = rig.page.publish_dictation

    def record_with_snapshot(recording: bool) -> None:
        snapshots.append((recording, rig.controller.status()["state"]))
        publish(recording)

    monkeypatch.setattr(rig.page, "publish_dictation", record_with_snapshot)

    rig.cues.done_playback = Future()
    rig.start_take()
    assert ducking.calls == ["hold"]  # other apps play quieter while the take records
    rig.press()
    wait_until(lambda: "done" in rig.cues.played)
    assert ducking.calls == ["hold", "release"]
    assert rig.server.transcribing.wait(1)
    assert rig.page.recording == [True]
    assert rig.controller.status()["state"] == "recording"
    rig.cues.done_playback.set_result(None)
    rig.wait_idle()

    assert rig.inserter.inserted == [("Hallo Welt", TARGET_WINDOW)]
    assert rig.cues.played == ["listen", "done"]
    assert rig.page.recording[0] is True
    assert rig.page.recording[-1] is False
    assert rig.page.wake_phrases_paused == rig.page.recording
    assert all(recording == (state == "recording") for recording, state in snapshots)
    # Echo cancellation stays out of a take although the setting enables it.
    assert rig.echo_stages == []
    assert len(rig.server.uploads) == 1
    assert rig.server.urls == [SERVER_URL]
    # Escape belongs to the take: claimed while it runs, released after.
    assert ESCAPE_REGISTRATION in rig.api.registrations()
    wait_until(lambda: ("unregister", hotkey.ESCAPE_HOTKEY_ID) in rig.api.calls)
    status = rig.controller.status()
    assert (status["state"], status["last_failure"]) == ("idle", None)


@pytest.mark.parametrize("playback", ["queued", "blocked", "blocked-at-escape"])
def test_a_stalled_done_cue_releases_the_hold_after_its_budget(
    make_rig: Any,
    monkeypatch: pytest.MonkeyPatch,
    playback: str,
) -> None:
    rig: Rig = make_rig()
    now = 0.0
    monkeypatch.setattr(dictation, "monotonic", lambda: now)
    finished: Future[None] = Future()
    rig.cues.done_playback = finished
    if playback != "queued":
        assert finished.set_running_or_notify_cancel()
    rig.start_take()
    rig.press()
    wait_until(lambda: "done" in rig.cues.played)
    if playback == "blocked-at-escape":
        rig.escape()
        wait_until(lambda: "cancel" in rig.cues.played)
    assert rig.page.recording == [True]
    now += dictation._DONE_CUE_WAIT_SECONDS
    rig.wait_idle()

    assert rig.page.recording[-1] is False
    assert finished.cancelled() == (playback == "queued")
    assert rig.inserter.inserted == (
        [] if playback == "blocked-at-escape" else [("Hallo Welt", TARGET_WINDOW)]
    )


@pytest.mark.parametrize("tap_stage", ["opening", "awaiting-pcm"])
def test_a_hold_take_ends_when_the_combination_is_let_go_and_a_tap_is_dropped(
    make_rig: Any, monkeypatch: pytest.MonkeyPatch, tap_stage: str
) -> None:
    rig: Rig = make_rig(mode="hold")
    rig.api.down |= HELD_KEYS

    rig.start_take()
    assert rig.controller.status()["state"] == "recording"  # held: still recording
    rig.api.down -= HELD_KEYS
    rig.wait_idle()
    assert rig.inserter.inserted == [("Hallo Welt", TARGET_WINDOW)]

    # A tap may also occur after the backend opens, while the first read blocks.
    release_pcm = threading.Event()
    awaiting_pcm = threading.Event()
    if tap_stage == "opening":
        rig.sd.can_open.clear()
    else:
        read_pcm = rig.sd.read

        def read_when_ready(stream: FakeInputStream, frames: int) -> tuple[np.ndarray, bool]:
            awaiting_pcm.set()
            assert release_pcm.wait(5)
            return read_pcm(stream, frames)

        monkeypatch.setattr(rig.sd, "read", read_when_ready)
        rig.api.down |= HELD_KEYS
    try:
        rig.press()
        if tap_stage == "awaiting-pcm":
            assert awaiting_pcm.wait(5)
            rig.api.down -= HELD_KEYS
        wait_until(lambda: "cancel" in rig.cues.played)
    finally:
        rig.sd.can_open.set()
        release_pcm.set()
    rig.wait_idle()

    assert rig.cues.played == ["listen", "done", "cancel"]
    assert len(rig.server.uploads) == 1
    assert rig.controller.status()["last_failure"] is None


@pytest.mark.parametrize(
    "during", ["recording", "recording-gap", "queued-done-cue", "transcribing", "inserting"]
)
def test_escape_cancels_the_take_without_inserting(
    make_rig: Any, during: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig()
    rig.inserter.wait_for_cancel = during == "inserting"
    if during != "inserting":
        rig.server.release_transcription.clear()
    if during == "queued-done-cue":
        rig.cues.done_playback = Future()
    rig.start_take()
    if during == "recording-gap":
        reading = threading.Event()

        def late_gap(_subscription: CaptureSubscription, *, timeout: float) -> CaptureGap:
            reading.set()
            assert rig.server.cancel.wait(2)
            return CaptureGap("overflow")

        monkeypatch.setattr(CaptureSubscription, "read", late_gap)
        assert reading.wait(2)
    if during == "queued-done-cue":
        rig.press()
        wait_until(lambda: "done" in rig.cues.played)
    if during in {"transcribing", "inserting"}:
        rig.press()
        wait_until(lambda: rig.controller.status()["state"] == "transcribing")
        assert rig.server.transcribing.wait(5)
        if during == "inserting":
            assert rig.inserter.inserting.wait(1)

    rig.escape()
    wait_until(lambda: "cancel" in rig.cues.played)
    rig.wait_idle()

    assert rig.inserter.inserted == []
    assert rig.cues.played[-1] == "cancel"
    assert rig.controller.status()["last_failure"] is None
    if during == "queued-done-cue":
        assert rig.cues.done_playback.cancelled()
        assert rig.page.recording[-1] is False

    if during == "transcribing":
        # A cancelled request that replies late cannot end or insert into the next take.
        rig.start_take()
        rig.server.release_transcription.set()
        assert rig.server.transcribed.wait(1)
        assert rig.controller.status()["state"] == "recording"
        assert rig.inserter.inserted == []
        rig.press()
        rig.wait_idle()
        assert rig.inserter.inserted == [("Hallo Welt", TARGET_WINDOW)]


@pytest.mark.parametrize(
    ("gap", "code"),
    [(Overflow(), "recording_interrupted"), (OSError("lost microphone"), "microphone_read_failed")],
    ids=["overflow", "read-failure"],
)
def test_lost_audio_ends_the_take_without_inserting_an_incomplete_transcript(
    make_rig: Any, gap: object, code: str
) -> None:
    rig = make_rig()
    rig.start_take()

    rig.sd.feed(gap, WORD)
    rig.wait_idle()

    assert rig.inserter.inserted == []
    assert rig.cues.played == ["listen", "failed"]
    assert rig.controller.status()["last_failure"]["code"] == code
    assert rig.page.recording[-1] is False
    assert rig.page.wake_phrases_paused[-1] is False


@pytest.mark.parametrize(
    ("transcript", "outcome", "code"),
    [
        (
            SpeechServerRejected("transcription_failed", "HTTP 500", status_code=500),
            INSERT_PASTED,
            "transcription_failed",
        ),
        ("  ", INSERT_PASTED, "nothing_heard"),
        ("Hallo", INSERT_CLIPBOARD, "inserted_to_clipboard"),
        ("Hallo", INSERT_FAILED, "insert_failed"),
    ],
    ids=["transcription", "silence", "clipboard", "insert"],
)
def test_a_take_that_types_nothing_signals_and_reports_why(
    make_rig: Any, transcript: str | Exception, outcome: str, code: str
) -> None:
    rig = make_rig()
    rig.server.transcript = transcript
    rig.inserter.outcome = outcome

    rig.dictate()

    assert rig.cues.played == ["listen", "done", "failed"]
    failure = rig.controller.status()["last_failure"]
    assert failure["code"] == code
    assert datetime.fromisoformat(failure["at"]).tzinfo is not None


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("no-speech-to-text", "speech_to_text_unconfigured"),
        ("no-microphone", "microphone_unavailable"),
        ("upload-limit-below-wav-minimum", "speech_to_text_unavailable"),
        ("start-thread", "dictation_failed"),
    ],
)
def test_a_take_that_cannot_run_ends_by_itself_with_an_error_cue(
    make_rig: Any,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    code: str,
) -> None:
    rig = make_rig()
    if failure == "no-speech-to-text":
        rig.server.readiness = code
    elif failure == "no-microphone":
        rig.sd.devices.clear()
    elif failure == "upload-limit-below-wav-minimum":
        rig.server.budget_bytes = SpeechServerError(code, "WAV does not fit")
    with monkeypatch.context() as patch:
        if failure == "start-thread":
            start = threading.Thread.start

            def fail_take_start(thread: threading.Thread) -> None:
                if thread.name == "vbot-dictation":
                    raise RuntimeError("thread unavailable")
                start(thread)

            patch.setattr(threading.Thread, "start", fail_take_start)

        rig.press()
        wait_until(lambda: "failed" in rig.cues.played)
        rig.wait_idle()

    assert rig.cues.played[-1] == "failed"
    assert rig.server.uploads == []
    assert rig.controller.status()["state"] == "idle"
    assert rig.controller.status()["last_failure"]["code"] == code
    if failure == "start-thread":
        wait_until(lambda: rig.page.recording == [False])
        rig.dictate()
        assert rig.inserted_text() == "Hallo Welt"


@pytest.mark.parametrize(
    ("options", "budget", "script", "whole_words", "budget_ready"),
    [
        (
            {"piece_target_seconds": 0.5, "piece_search_seconds": 1.0},
            10_000_000,
            [WORD, silence(0.5, RATE), WORD, silence(0.5, RATE), WORD],
            True,
            "immediate",
        ),
        (
            {"piece_target_seconds": 0.5, "piece_search_seconds": 0.3},
            10_000_000,
            [tone(2.0, RATE)],
            False,
            "immediate",
        ),
        ({}, 44 + RATE, [tone(2.0, RATE)], False, "immediate"),
        ({}, 44 + RATE, [tone(2.0, RATE)], False, "while-recording"),
        ({}, 44 + RATE, [tone(2.0, RATE)], False, "after-recording"),
    ],
    ids=["cut-at-pauses", "no-pause", "upload-limit", "late-limit", "limit-after-stop"],
)
def test_a_long_take_is_transcribed_in_pieces_and_inserted_as_one_text(
    make_rig: Any,
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, float],
    budget: int,
    script: list[np.ndarray],
    whole_words: bool,
    budget_ready: str,
) -> None:
    """No length limit: pieces keep every upload within the server's limit and lose no audio."""
    rig = make_rig(server_url="http://other.lan:8420", **options)
    if whole_words:
        rig.server.numbered = lambda n: ("Hallo", ", Welt. 你", "好！")[n - 1]
    else:
        rig.server.numbered = lambda n: f"Teil {n}\n"
    rig.server.budget_bytes = budget
    if budget_ready != "immediate":
        rig.server.release_budget.clear()
    captured = threading.Event()
    if budget_ready == "after-recording":
        expected_energy = sum(_energy(part) for part in script)
        received_energy = 0
        original_add = PieceCutter.add

        def observe_add(cutter: PieceCutter, pcm: bytes, rate: int, seconds: float) -> Any:
            nonlocal received_energy
            result = original_add(cutter, pcm, rate, seconds)
            received_energy += int(
                np.abs(np.frombuffer(pcm, dtype=np.int16).astype(np.int64)).sum()
            )
            if received_energy >= expected_energy:
                captured.set()
            return result

        monkeypatch.setattr(PieceCutter, "add", observe_add)
    rig.sd.feed(LEAD_IN, *script)
    assert rig.controller.status()["enabled"] is False
    rig.controller.set_server_url(SERVER_URL)
    assert rig.controller.status()["enabled"] is True

    rig.press()
    if budget_ready != "immediate":
        wait_until(lambda: rig.sd.drained)
        if budget_ready == "after-recording":
            wait_until(captured.is_set)
            rig.press()
            wait_until(lambda: rig.controller.status()["state"] == "transcribing")
        rig.server.release_budget.set()
    if budget_ready != "after-recording":
        wait_until(lambda: rig.sd.drained and len(rig.server.uploads) >= 2)
        rig.press()
    rig.wait_idle()

    heard = [upload for upload in rig.server.uploads if _energy(upload) > 0]
    assert len(heard) >= 2
    assert sum(_energy(upload) for upload in heard) == sum(_energy(part) for part in script)
    assert all(len(upload) <= budget for upload in rig.server.uploads)
    if whole_words:
        assert [_energy(upload) for upload in heard] == [_energy(WORD)] * 3
        assert rig.inserted_text() == "Hallo, Welt. 你好！"
    else:
        assert rig.inserted_text() == "\n".join(f"Teil {n}" for n in range(1, len(heard) + 1))
    assert rig.server.urls == [SERVER_URL]
    assert rig.cues.played == ["listen", "done"]


@pytest.mark.parametrize(
    ("pieces", "joined"),
    [
        (["Er sagt „Hallo“", "und geht."], "Er sagt „Hallo“ und geht."),
        (["Er sagt „Hallo", "“ und geht."], "Er sagt „Hallo“ und geht."),
        (["Er sagt ‚", "Hallo", "‘", "und geht."], "Er sagt ‚Hallo‘ und geht."),
        (["He says", "“", "hi", "”", "and leaves."], "He says “hi” and leaves."),
        (["مرحبا", "، كيف الحال", "؟"], "مرحبا، كيف الحال؟"),
        (["  Eins ", "\r\nZwei  ", "\n", "Drei\n"], "Eins\r\nZwei\nDrei"),
        (["Eins\n", "\nZwei", "  ", " Drei"], "Eins\n\nZwei Drei"),
    ],
)
def test_dictation_preserves_quote_pairs_and_punctuation_across_upload_cuts(
    pieces: list[str], joined: str
) -> None:
    assert dictation._join_transcripts(pieces) == joined


def test_dictation_learns_a_proxy_limit_and_only_transcribes_each_sample_once(
    make_rig: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig()
    rig.server.numbered = lambda n: f"Teil {n}"
    refused: list[int] = []
    original = _FakeClient.transcribe

    def limited(client: _FakeClient, audio: bytes, *, filename: str) -> str:
        if len(audio) > 44 + 2 * RATE:
            refused.append(len(audio))
            raise SpeechServerRejected("transcription_failed", "too large", status_code=413)
        return original(client, audio, filename=filename)

    monkeypatch.setattr(_FakeClient, "transcribe", limited)
    add = PieceCutter.add

    def process_after_stop(cutter: PieceCutter, pcm: bytes, rate: int, seconds: float) -> Any:
        # The worker can reach the cutter before the shortcut thread has
        # published the take. Let that thread finish startup and handle Stop.
        with rig.controller._lock:
            take = rig.controller._take
        assert take is not None and take.finish_requested.wait(5)
        return add(cutter, pcm, rate, seconds)

    monkeypatch.setattr(PieceCutter, "add", process_after_stop)
    for attempt in range(2):
        rig.server.uploads.clear()
        rig.cues.played.clear()
        rig.inserter.inserted.clear()
        script = tone(2.0, RATE)
        # The final device read occurs after the previous speech block was published.
        rig.sd.feed(LEAD_IN, script, silence(0.02, RATE))
        rig.press()
        wait_until(lambda: "listen" in rig.cues.played and rig.sd.drained)
        rig.press()
        rig.wait_idle()
        heard = [upload for upload in rig.server.uploads if _energy(upload)]
        captured = np.concatenate([_samples(upload) for upload in heard])
        np.testing.assert_array_equal(np.trim_zeros(captured), np.trim_zeros(script))
        assert rig.inserted_text() == " ".join(f"Teil {n}" for n in range(1, len(heard) + 1))
        assert bool(refused) is (attempt == 0)
        refused.clear()


def test_a_piece_that_cannot_be_transcribed_ends_the_take_at_once(make_rig: Any) -> None:
    rig = make_rig(piece_target_seconds=0.5, piece_search_seconds=0.4)
    rig.server.transcript = SpeechServerRejected(
        "transcription_failed", "HTTP 500", status_code=500
    )
    rig.sd.feed(LEAD_IN, WORD, silence(0.5, RATE))

    rig.press()  # never ended by the user
    wait_until(lambda: "failed" in rig.cues.played)
    rig.wait_idle()

    assert rig.inserter.inserted == []
    assert rig.cues.played == ["listen", "failed"]
    assert rig.controller.status()["last_failure"]["code"] == "transcription_failed"


def test_piece_cutter_waits_for_the_search_window_in_continuous_loud_audio() -> None:
    block = tone(0.125, RATE).tobytes()
    cutter = PieceCutter(budget_bytes=lambda: 100_000, target_seconds=0.5, search_seconds=0.5)
    for _ in range(7):
        assert cutter.add(block, RATE, 0.125) == []

    pieces = cutter.add(block, RATE, 0.125)
    assert len(pieces) == 1
    remainder = cutter.finish()
    assert remainder is not None
    assert pieces[0].pcm + remainder.pcm == block * 8


@pytest.mark.parametrize("stored_mode", ["toggle", "push", [], {}])
def test_settings_persist_mode_and_shortcut_and_reject_invalid_changes(
    make_rig: Any,
    stored_mode: object,
) -> None:
    rig = make_rig(mode=stored_mode)
    assert rig.controller.status() == {
        "supported": True,
        "enabled": True,
        "hotkey": {"ctrl": True, "alt": True, "shift": False, "win": False, "key": "KeyD"},
        "mode": "toggle",
        "error_code": None,
        "state": "idle",
        "last_failure": None,
    }

    assert rig.controller.update({"mode": "hold"})["mode"] == "hold"
    assert len(rig.apis) == 1  # a mode change keeps the registration
    assert rig.controller.update({"key": "KeyJ", "shift": True})["hotkey"]["key"] == "KeyJ"
    assert len(rig.apis) == 2
    invalid_modes: tuple[object, ...] = ("push", [], {})
    for invalid_mode in invalid_modes:
        assert (
            rig.controller.update({"mode": invalid_mode, "key": "KeyK"})["error_code"]
            == "dictation_config_invalid"
        )
    invalid_key = rig.controller.update({"mode": "toggle", "key": "Enter"})
    not_an_object = rig.controller.update(["mode"])

    assert invalid_key["error_code"] == "hotkey_invalid"
    assert not_an_object["error_code"] == "dictation_config_invalid"
    stored = json.loads(rig.path.read_text(encoding="utf-8"))["dictation"]
    assert stored["mode"] == "hold"
    assert stored["hotkey"]["key"] == "KeyJ"


def test_combined_shortcut_and_mode_change_is_atomic(
    make_rig: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig()
    before = rig.path.read_bytes()
    change = {"key": "KeyJ", "mode": "hold"}
    write = settings._write_settings_unlocked

    def fail_mode_save(document: dict[str, Any], path: Path) -> None:
        if document["dictation"]["mode"] == "hold":
            raise OSError("write refused")
        write(document, path)

    with monkeypatch.context() as patch:
        patch.setattr(settings, "_write_settings_unlocked", fail_mode_save)
        with pytest.raises(OSError):
            rig.controller.update(change)
    assert rig.path.read_bytes() == before
    assert len(rig.apis) == 1
    saved = rig.controller.update(change)
    assert saved["mode"] == "hold"
    assert saved["hotkey"]["key"] == "KeyJ"
    assert len(rig.apis) == 2


@pytest.mark.parametrize(
    "change", ["rebind", "unregister", "registration-failure", "rebind-thread-failure"]
)
def test_a_take_ends_when_its_shortcut_is_replaced_or_lost(
    make_rig: Any, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig: Rig = make_rig(mode="hold" if change == "rebind" else "toggle")
    rig.api.down |= HELD_KEYS
    rig.start_take()
    if change == "registration-failure":
        rig.api.messages.put(None)
    elif change == "rebind-thread-failure":
        start = threading.Thread.start

        def fail_registration(thread: threading.Thread) -> None:
            if thread.name == dictation.DICTATION_HOTKEY.thread_name:
                raise RuntimeError("thread unavailable")
            start(thread)

        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", fail_registration)
            assert rig.controller.update({"key": "KeyJ"})["error_code"] == "hotkey_failed"
    elif change == "unregister":
        rig.server.release_transcription.clear()
        rig.press()
        assert rig.server.transcribing.wait(2)
        post = rig.api.post

        def release_transcription_on_quit(thread_id: int, message: int, wparam: int) -> bool:
            if message == hotkey.WM_QUIT:
                assert rig.server.cancel is not None and rig.server.cancel.is_set()
                rig.server.release_transcription.set()
            return post(thread_id, message, wparam)

        monkeypatch.setattr(rig.api, "post", release_transcription_on_quit)
        rig.controller.update({"enabled": False})
    else:
        rig.controller.update({"key": "KeyJ"})
    rig.wait_idle()
    if change in {"registration-failure", "rebind-thread-failure"}:
        assert "failed" in rig.cues.played
        assert rig.controller.status()["error_code"] == "hotkey_failed"
    assert rig.inserter.inserted == ([("Hallo Welt", TARGET_WINDOW)] if change == "rebind" else [])


@pytest.mark.parametrize("during", ["recording", "playing-done-cue", "transcribing"])
def test_stop_cancels_a_running_take_and_is_final(
    make_rig: Any, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    rig = make_rig()
    if during == "recording":
        rig.press()
        wait_until(lambda: "listen" in rig.cues.played)
        rig.controller.stop()
    elif during == "playing-done-cue":
        rig.cues.done_playback = Future()
        assert rig.cues.done_playback.set_running_or_notify_cancel()
        rig.start_take()
        rig.press()
        wait_until(lambda: "done" in rig.cues.played)
        rig.controller.stop()
        assert rig.page.recording[-1] is False
    else:
        rig.server.release_transcription.clear()
        rig.start_take()
        rig.press()
        assert rig.server.transcribing.wait(5)
        shortcut = rig.controller._hotkey  # noqa: SLF001
        original_stop = shortcut.stop

        def slow_shortcut_teardown() -> None:
            rig.server.release_transcription.set()
            rig.wait_idle()
            original_stop()

        with monkeypatch.context() as patch:
            patch.setattr(shortcut, "stop", slow_shortcut_teardown)
            rig.controller.stop()

    assert not rig.controller.is_busy()
    assert rig.inserter.inserted == []
    rig.controller.start()
    assert len(rig.apis) == 1
