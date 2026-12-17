"""Audio ducking: other apps play quieter while a recording holds it, and get their volume back."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, override

import pytest

from desktop.speech import ducking as audio_ducking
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


@pytest.fixture(autouse=True)
def isolated_mixer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_ducking, "default_ducking_directory", lambda: tmp_path)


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

    def replace_music(self, session: AppSession | None) -> None:
        with self._lock:
            self._sessions.pop(MUSIC.instance, None)
            if session is not None:
                self._sessions[session.instance] = session

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.closed = True

    def sessions(self) -> list[AppSession]:
        with self._lock:
            return list(self._sessions.values())

    def set_volumes(self, volumes: Mapping[str, float]) -> set[str]:
        for instance, volume in volumes.items():
            if instance in self._sessions:
                self.move(instance, volume)
        return set(volumes).intersection(self._sessions)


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
    backend = FakeSessions(MUSIC, VIDEO, AppSession("anonymous", "", 0.7))
    ducking = _ducking(tmp_path, backend)
    try:
        first = ducking.hold()
        wait_until(lambda: _approx(backend, "video#1", 0.25))
        assert _approx(backend, "music#1", 0.2)  # 25 % of its own volume
        assert _approx(backend, "anonymous", 0.7)  # no stable restart identity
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
        ducking.set_page_recording(False, current=lambda: False)  # stale document
        ducking.set_page_recording(False)
        ducking.set_page_recording(True, current=lambda: False)  # late approval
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


def test_start_restores_what_a_previous_desktop_left_ducked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desktop.speech._ducking_ownership import DuckingOwnership

    class ContendedOnce(DuckingOwnership):
        busy = True

        @override
        def try_acquire(self) -> bool:
            # Another Desktop still holds the mixer on our first recovery attempt.
            if self.busy:
                self.busy = False
                return False
            return super().try_acquire()

    monkeypatch.setattr(audio_ducking, "DuckingOwnership", ContendedOnce)
    monkeypatch.setattr(audio_ducking, "_RECOVERY_POLL", 0.01)
    # The music app restarted (new instance, same app), the video is still
    # ducked mid-ramp, and the user already moved the game's volume.
    backend = FakeSessions(
        AppSession("music#2", "music", 0.2),
        AppSession("video#1", "video", 0.5),
        AppSession("game#1", "game", 0.9),
        AppSession("changed", "changed", 0.45),
    )
    sessions = [
        {"instance": "music#1", "identifier": "music", "original": 0.8, "goal": 0.2},
        {"instance": "video#1", "identifier": "video", "original": 1.0, "goal": 0.25},
        {"instance": "game#1", "identifier": "game", "original": 0.6, "goal": 0.15},
        {
            "instance": "changed",
            "identifier": "changed",
            "original": 0.8,
            "goal": 0.2,
            "applied": 0.2,
        },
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
        assert _approx(backend, "changed", 0.45)
    finally:
        ducking.close()


def test_default_desktop_and_another_profile_share_one_mixer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desktop.speech._ducking_ownership import DuckingOwnership

    other_joined = threading.Event()
    other_still_recording = threading.Event()
    handed_over = threading.Event()
    writes: list[float] = []

    class ObservedOwnership(DuckingOwnership):
        @override
        def try_acquire(self) -> bool:
            acquired = super().try_acquire()
            if not acquired:
                other_joined.set()
            elif other_joined.is_set():
                handed_over.set()
            return acquired

        @override
        def has_interest(self) -> bool:
            interested = super().has_interest()
            if interested:
                other_still_recording.set()
            return interested

    monkeypatch.setattr(audio_ducking, "DuckingOwnership", ObservedOwnership)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    first_step = threading.Event()
    resume = threading.Event()

    class PausedMixer(FakeSessions):
        @override
        def set_volumes(self, volumes: Mapping[str, float]) -> set[str]:
            writes.append(volumes[MUSIC.instance])
            result = super().set_volumes(volumes)
            if not first_step.is_set():
                first_step.set()
                assert resume.wait(2)
            return result

    backend = PausedMixer(MUSIC)
    installed = AudioDucking(
        settings_path=None, backend=backend, duck_seconds=0.06, restore_seconds=0
    )
    dev = _ducking(tmp_path, backend, level=0.5)
    try:
        first = installed.hold()
        assert first_step.wait(1)
        assert _journal(tmp_path).is_file()
        second = dev.hold()
        assert other_joined.wait(1)
        first()
        resume.set()
        assert other_still_recording.wait(1)
        wait_until(lambda: _approx(backend, "music#1", 0.2))
        installed.close()
        assert handed_over.wait(1)
        second()
        wait_until(lambda: _approx(backend, "music#1", 0.8))
        wait_until(lambda: not _journal(tmp_path).exists())
        assert writes == pytest.approx([0.5, 0.2, 0.8])
    finally:
        resume.set()
        dev.close()
        installed.close()


@pytest.mark.parametrize("failure", ["service", "worker"])
def test_audio_service_can_recover_on_the_next_recording(
    tmp_path: Path, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = threading.Event()

    class UnavailableOnce(FakeSessions):
        @override
        def open(self) -> None:
            if failure == "service" and not failed.is_set():
                failed.set()
                raise OSError("service stopped")
            super().open()

    def fail_start(thread: threading.Thread) -> None:
        failed.set()
        raise RuntimeError("thread could not start")

    backend = UnavailableOnce(MUSIC)
    ducking = _ducking(tmp_path, backend)
    try:
        with monkeypatch.context() as patch:
            if failure == "worker":
                patch.setattr(threading.Thread, "start", fail_start)
            first = ducking.hold()
        assert failed.wait(1)
        first()
        second = ducking.hold()
        wait_until(lambda: _approx(backend, "music#1", 0.2))
        second()
        wait_until(lambda: _approx(backend, "music#1", 0.8))
    finally:
        ducking.close()


@pytest.mark.parametrize("missing", [True, False], ids=["device-disconnected", "write-rejected"])
def test_unresolved_restore_survives_further_recordings_and_restarts(
    tmp_path: Path, missing: bool
) -> None:
    class UnavailableMixer(FakeSessions):
        unavailable = False

        @override
        def sessions(self) -> list[AppSession]:
            sessions = super().sessions()
            if missing and self.unavailable:
                return [session for session in sessions if session.identifier != "music"]
            return sessions

        @override
        def set_volumes(self, volumes: Mapping[str, float]) -> set[str]:
            if self.unavailable:
                volumes = {key: v for key, v in volumes.items() if key != "music#1"}
            return super().set_volumes(volumes)

    backend = UnavailableMixer(MUSIC, VIDEO)
    ducking = _ducking(tmp_path, backend)
    try:
        release = ducking.hold()
        wait_until(lambda: _approx(backend, "video#1", 0.25))
        backend.unavailable = True
        release()
        wait_until(lambda: _approx(backend, "video#1", 1.0))
        second = ducking.hold()
        wait_until(lambda: _approx(backend, "video#1", 0.25))
        second()
    finally:
        ducking.close()
    assert _approx(backend, "music#1", 0.2)
    assert _journal(tmp_path).is_file()
    restarted = FakeSessions(AppSession("music#2", "music", 0.2), VIDEO)
    next_desktop = _ducking(tmp_path, restarted)
    try:
        next_desktop.start()
        wait_until(lambda: not _journal(tmp_path).exists())
        assert _approx(restarted, "music#2", 0.8)
    finally:
        next_desktop.close()


def test_mixer_recovers_when_the_app_returns_without_a_desktop_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audio_ducking, "_RECOVERY_POLL", 0.01)
    backend = FakeSessions(MUSIC, VIDEO)
    ducking = _ducking(tmp_path, backend)
    try:
        release = ducking.hold()
        wait_until(lambda: _approx(backend, "video#1", 0.25))
        backend.replace_music(None)
        release()
        wait_until(lambda: _approx(backend, "video#1", 1.0))
        backend.replace_music(AppSession("music#2", "music", 0.2))
        wait_until(lambda: _approx(backend, "music#2", 0.8))
        wait_until(lambda: not _journal(tmp_path).exists())
    finally:
        ducking.close()


def test_no_volume_changes_without_a_recovery_record(tmp_path: Path) -> None:
    _journal(tmp_path).mkdir()
    backend = FakeSessions(MUSIC)
    ducking = _ducking(tmp_path, backend)
    try:
        ducking.hold()
        wait_until(lambda: backend.closed)
        assert _approx(backend, "music#1", 0.8)
    finally:
        ducking.close()


def test_full_disk_during_restore_skips_unrecoverable_intermediate_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desktop.speech import _ducking_volume

    checkpointed = threading.Event()
    save = _ducking_volume._save

    def save_once(path: Path, entries: Any) -> None:
        if checkpointed.is_set() and entries:
            raise OSError("disk full")
        save(path, entries)
        if entries and not next(iter(entries.values())).ramp:
            checkpointed.set()

    monkeypatch.setattr(_ducking_volume, "_save", save_once)
    writes: list[float] = []

    class Mixer(FakeSessions):
        @override
        def set_volumes(self, volumes: Mapping[str, float]) -> set[str]:
            writes.append(volumes[MUSIC.instance])
            return super().set_volumes(volumes)

    backend = Mixer(MUSIC)
    ducking = AudioDucking(
        settings_path=tmp_path / "settings.json", backend=backend, duck_seconds=0
    )
    try:
        release = ducking.hold()
        assert checkpointed.wait(1)
        release()
        wait_until(lambda: not _journal(tmp_path).exists())
        assert writes == pytest.approx([0.2, 0.8])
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
        ({"enabled": False, "level": 10**400}, AudioDuckingSettings(enabled=False)),
    ],
)
def test_stored_settings_fall_back_per_field(raw: object, expected: AudioDuckingSettings) -> None:
    assert parse_audio_ducking_settings(raw) == expected


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"level": 0.05}, "level"),
        ({"level": 10**400}, "level"),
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
