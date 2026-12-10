"""Audio ducking: other apps play quieter while a recording holds it, and get their volume back."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from desktop.speech.ducking import (
    AppSession,
    AudioDucking,
    AudioDuckingConfigError,
    AudioDuckingSettings,
    apply_audio_ducking_changes,
    parse_audio_ducking_settings,
)
from tests.desktop.speech.speech_test_support import wait_until

MUSIC = AppSession(instance="music#1", identifier="music", volume=0.8)
VIDEO = AppSession(instance="video#1", identifier="video", volume=1.0)


class FakeSessions:
    """Other apps' sessions; the test plays the user who moves a slider."""

    def __init__(self, *sessions: AppSession) -> None:
        self._lock = threading.Lock()
        self._sessions = {session.instance: session for session in sessions}
        self.opened = False
        self.closed = False

    def volume(self, instance: str) -> float:
        with self._lock:
            return self._sessions[instance].volume

    def move(self, instance: str, volume: float) -> None:
        with self._lock:
            session = self._sessions[instance]
            self._sessions[instance] = AppSession(session.instance, session.identifier, volume)

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.closed = True

    def sessions(self) -> list[AppSession]:
        with self._lock:
            return list(self._sessions.values())

    def set_volumes(self, volumes: Mapping[str, float]) -> None:
        for instance, volume in volumes.items():
            if instance in self._sessions:
                self.move(instance, volume)


def _ducking(path: Path, backend: FakeSessions | None, **section: Any) -> AudioDucking:
    settings = path / "settings.json"
    if section:
        settings.write_text(json.dumps({"audio_ducking": section}), encoding="utf-8")
    return AudioDucking(
        settings_path=settings, backend=backend, duck_seconds=0.0, restore_seconds=0.0
    )


def _journal(path: Path) -> Path:
    return path / "audio-ducking.json"


def _approx(backend: FakeSessions, instance: str, volume: float) -> bool:
    return abs(backend.volume(instance) - volume) < 1e-6


def test_holds_duck_other_apps_until_the_last_release(tmp_path: Path) -> None:
    backend = FakeSessions(MUSIC, VIDEO)
    ducking = _ducking(tmp_path, backend)
    try:
        first = ducking.hold()
        wait_until(lambda: _approx(backend, "video#1", 0.25))
        assert _approx(backend, "music#1", 0.2)  # 25 % of its own volume
        assert _journal(tmp_path).exists()
        second = ducking.hold()
        first()
        first()  # releases are idempotent
        assert _approx(backend, "music#1", 0.2)
        second()
        wait_until(lambda: _approx(backend, "music#1", 0.8) and _approx(backend, "video#1", 1.0))
        wait_until(lambda: not _journal(tmp_path).exists())
    finally:
        ducking.close()
    assert backend.closed


def test_restoring_leaves_a_volume_someone_changed_meanwhile(tmp_path: Path) -> None:
    backend = FakeSessions(MUSIC, VIDEO)
    ducking = _ducking(tmp_path, backend, level=0.5)
    try:
        release = ducking.hold()
        wait_until(lambda: _approx(backend, "music#1", 0.4))
        backend.move("music#1", 0.6)  # the user turned the music up again
        release()
        wait_until(lambda: _approx(backend, "video#1", 1.0))
        assert _approx(backend, "music#1", 0.6)
    finally:
        ducking.close()


def test_disabled_ducking_leaves_other_apps_alone(tmp_path: Path) -> None:
    backend = FakeSessions(MUSIC)
    ducking = _ducking(tmp_path, backend, enabled=False)
    try:
        release = ducking.hold()
        assert not backend.opened  # no worker, no Core Audio
        ducking.update({"enabled": True})  # enabling during a hold ducks at once
        wait_until(lambda: _approx(backend, "music#1", 0.2))
        ducking.update({"enabled": False})  # disabling restores at once
        wait_until(lambda: _approx(backend, "music#1", 0.8))
        release()
    finally:
        ducking.close()


def test_the_page_holds_until_it_stops_recording(tmp_path: Path) -> None:
    backend = FakeSessions(MUSIC)
    ducking = _ducking(tmp_path, backend)
    try:
        ducking.set_page_recording(True)
        ducking.set_page_recording(True)  # one hold per page, not per report
        wait_until(lambda: _approx(backend, "music#1", 0.2))
        ducking.set_page_recording(False)
        wait_until(lambda: _approx(backend, "music#1", 0.8))
    finally:
        ducking.close()


def test_closing_restores_other_apps(tmp_path: Path) -> None:
    backend = FakeSessions(MUSIC)
    ducking = _ducking(tmp_path, backend)
    ducking.hold()
    wait_until(lambda: _approx(backend, "music#1", 0.2))
    ducking.close()
    assert _approx(backend, "music#1", 0.8)
    assert not _journal(tmp_path).exists()
    ducking.hold()  # after close, holds do nothing
    assert _approx(backend, "music#1", 0.8)


def test_start_restores_what_a_previous_desktop_left_ducked(tmp_path: Path) -> None:
    # The music app restarted (new instance, same app), the video is still
    # ducked mid-ramp, and the user already moved the game's volume.
    backend = FakeSessions(
        AppSession("music#2", "music", 0.2),
        AppSession("video#1", "video", 0.5),
        AppSession("game#1", "game", 0.9),
    )
    sessions = [
        {"instance": "music#1", "identifier": "music", "original": 0.8, "goal": 0.2},
        {"instance": "video#1", "identifier": "video", "original": 1.0, "goal": 0.25},
        {"instance": "game#1", "identifier": "game", "original": 0.6, "goal": 0.15},
    ]
    _journal(tmp_path).write_text(
        json.dumps({"version": 1, "sessions": sessions}), encoding="utf-8"
    )
    ducking = _ducking(tmp_path, backend)
    try:
        ducking.start()
        wait_until(lambda: not _journal(tmp_path).exists())
        assert _approx(backend, "music#2", 0.8)
        assert _approx(backend, "video#1", 1.0)
        assert _approx(backend, "game#1", 0.9)
    finally:
        ducking.close()


def test_unsupported_platform_reports_it_and_ignores_holds(tmp_path: Path) -> None:
    ducking = _ducking(tmp_path, None)
    assert ducking.status() == {"supported": False, "enabled": True, "level": 0.25}
    ducking.hold()()
    ducking.close()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, AudioDuckingSettings()),
        ({"enabled": False, "level": 0.4}, AudioDuckingSettings(enabled=False, level=0.4)),
        ({"enabled": "no", "level": 0.9}, AudioDuckingSettings()),
    ],
)
def test_stored_settings_fall_back_per_field(raw: object, expected: AudioDuckingSettings) -> None:
    assert parse_audio_ducking_settings(raw) == expected


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"level": 0.05}, "level"),
        ({"level": True}, "level"),
        ({"enabled": 1}, "enabled"),
        ({"volume": 0.3}, "volume"),
    ],
)
def test_invalid_changes_are_rejected_with_their_field(changes: object, field: str) -> None:
    with pytest.raises(AudioDuckingConfigError) as error:
        apply_audio_ducking_changes({"keep": 1}, changes)
    assert error.value.field == field
    assert error.value.error_code == "audio_ducking_config_invalid"


def test_update_persists_and_keeps_unknown_keys(tmp_path: Path) -> None:
    ducking = _ducking(tmp_path, FakeSessions(), keep=1)
    try:
        status = ducking.update({"level": 0.333})
    finally:
        ducking.close()
    assert status == {"supported": True, "enabled": True, "level": 0.33}
    stored = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert stored["audio_ducking"] == {"keep": 1, "level": 0.33}
