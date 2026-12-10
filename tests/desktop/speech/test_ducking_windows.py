"""The Core Audio backend's session selection and write acknowledgements."""

from __future__ import annotations

import ctypes
import os
from collections.abc import Iterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import psutil  # type: ignore[import-untyped]
import pytest

from desktop.speech import _ducking_windows as windows


@dataclass(frozen=True)
class _Process:
    pid: int
    executable: str
    parent_process: _Process | None = None

    def name(self) -> str:
        return self.executable

    def parent(self) -> _Process | None:
        return self.parent_process


@dataclass
class _Session:
    instance: str
    pid: int
    volume: float = 0.75
    write_result: int = 0


@pytest.fixture
def mixer(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[windows.CoreAudioSessions, list[_Session], dict[int, _Process]]:
    monkeypatch.setattr(windows, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    backend = windows.CoreAudioSessions()
    sessions: list[_Session] = []
    processes: dict[int, _Process] = {}

    def process(pid: int) -> _Process:
        if pid not in processes:
            raise psutil.NoSuchProcess(pid)
        return processes[pid]

    def enumerate_sessions() -> Iterator[tuple[Any, Any]]:
        for session in sessions:
            yield from backend._other_process_session(session)

    def call(session: _Session, slot: int, prototype: Any, *args: Any) -> int:
        if prototype is backend._state:
            args[0]._obj.value = 1  # AudioSessionStateActive
        elif prototype is backend._process:
            args[0]._obj.value = session.pid
        elif prototype is backend._get_volume:
            args[0]._obj.value = session.volume
        elif prototype is backend._set_volume:
            if session.write_result >= 0:
                session.volume = args[0].value
            return session.write_result
        else:
            assert slot == windows._RELEASE
        return 0

    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(backend, "_each_session", enumerate_sessions)
    monkeypatch.setattr(backend, "_interface", lambda session, _iid: session)
    monkeypatch.setattr(backend, "_call", call)
    monkeypatch.setattr(backend, "_text", lambda session, _slot: session.instance)
    return backend, sessions, processes


def test_own_and_installed_desktop_audio_is_excluded(
    mixer: tuple[windows.CoreAudioSessions, list[_Session], dict[int, _Process]],
) -> None:
    backend, sessions, processes = mixer
    own = _Process(os.getpid(), "python.exe")
    own_browser = _Process(-1, "msedgewebview2.exe", own)
    installed = _Process(11, "vBot.Desktop.exe")
    other = _Process(13, "python.exe")
    sources = [
        (own, "own-cue"),
        (_Process(10, "msedgewebview2.exe", own_browser), "own-webview"),
        (installed, "installed-cue"),
        (_Process(12, "msedgewebview2.exe", installed), "installed-webview"),
        (other, "unrelated-python"),
        (_Process(14, "msedgewebview2.exe", other), "unrelated-webview"),
        (_Process(15, "player.exe", own), "unrelated-child"),
    ]
    processes.update((source.pid, source) for source, _instance in sources)
    sessions.extend(_Session(instance, source.pid) for source, instance in sources)

    eligible = {"unrelated-python", "unrelated-webview", "unrelated-child"}
    assert {session.instance for session in backend.sessions()} == eligible
    assert backend.set_volumes({session.instance: 0.25 for session in sessions}) == eligible
    assert {session.instance for session in sessions if session.volume == 0.25} == eligible


def test_writes_confirm_only_present_sessions_with_successful_hresult(
    mixer: tuple[windows.CoreAudioSessions, list[_Session], dict[int, _Process]],
) -> None:
    backend, sessions, processes = mixer
    processes[16] = _Process(16, "player.exe")
    sessions.extend([_Session("success", 16), _Session("failure", 16, write_result=-1)])

    assert backend.set_volumes({"success": 0.25, "failure": 0.25, "missing": 0.25}) == {"success"}
    assert {session.instance: session.volume for session in sessions} == {
        "success": 0.25,
        "failure": 0.75,
    }
