"""Desktop cues: rendered as short WAV files and played in order off the caller's thread."""

from __future__ import annotations

import io
import threading
import wave

import pytest

from desktop.speech.cues import (
    CUE_CANCEL,
    CUE_DONE,
    CUE_ERROR,
    CUE_FAILED,
    CUE_LISTEN,
    CUE_NO_SPEECH,
    LISTEN_LOUD_SECONDS,
    CuePlayer,
    render_cue,
)


def _seconds(sound: bytes) -> float:
    with wave.open(io.BytesIO(sound)) as wav_file:
        assert (wav_file.getnchannels(), wav_file.getsampwidth()) == (1, 2)
        frames: int = wav_file.getnframes()
        rate: int = wav_file.getframerate()
    return frames / rate


@pytest.mark.parametrize(
    "cue", [CUE_LISTEN, CUE_DONE, CUE_CANCEL, CUE_NO_SPEECH, CUE_FAILED, CUE_ERROR]
)
def test_each_cue_is_a_short_mono_wav(cue: str) -> None:
    assert 0.05 < _seconds(render_cue(cue)) < 0.4


def test_the_listen_cue_rings_out_past_its_loud_start() -> None:
    # Heard even when a waking headset swallows the start.
    assert _seconds(render_cue(CUE_LISTEN)) > 2 * LISTEN_LOUD_SECONDS


def test_cues_play_in_order_on_their_own_thread_past_a_failing_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    played: list[bytes] = []
    threads: set[str] = set()
    playing_first = threading.Event()
    release_first = threading.Event()

    def play(sound: bytes) -> None:
        threads.add(threading.current_thread().name)
        played.append(sound)
        if len(played) == 1:
            playing_first.set()
            assert release_first.wait(2)
            raise RuntimeError("audio device busy")

    player = CuePlayer(play)
    start = threading.Thread.start

    def fail_player_start(thread: threading.Thread) -> None:
        if thread.name == "vbot-desktop-cues":
            raise RuntimeError("thread unavailable")
        start(thread)

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_player_start)
        assert player.play(CUE_ERROR).done()

    first = player.play(CUE_LISTEN)
    try:
        assert playing_first.wait(2)
        assert not first.done()
        assert player.play(CUE_CANCEL).cancel()
        second = player.play(CUE_DONE)
        last = player.play(CUE_FAILED)
        assert not second.done()
    finally:
        release_first.set()
        player.close()

    assert first.done() and second.done() and last.done()
    assert player.play(CUE_DONE).done()
    assert played == [render_cue(CUE_LISTEN), render_cue(CUE_DONE), render_cue(CUE_FAILED)]
    assert threads == {"vbot-desktop-cues"}
