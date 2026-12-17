"""Foreground-only Quick Chat capture without touching the actual desktop."""

from __future__ import annotations

import io
import os
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from desktop.quick_chat import capture
from resources.extensions.computer_use import _quick_capture

_CAPTURED_AT = "2026-12-17T14:01:02.345678Z"
_AREA = (-4, 10, 0, 13)


@pytest.fixture
def window(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    target = SimpleNamespace(hwnd=34, pid=os.getpid() + 1, name="Editor", affinity=0)

    def write(output: Any, value: int) -> int:
        output._obj.value = value
        return 1

    def name(hwnd: Any, buffer: Any, size: int) -> int:
        buffer.value = target.name
        return len(buffer.value)

    native = SimpleNamespace(
        GetForegroundWindow=lambda: target.hwnd,
        GetWindowThreadProcessId=lambda hwnd, pid: write(pid, target.pid),
        GetClassNameW=name,
        IsWindowVisible=lambda hwnd: True,
        IsIconic=lambda hwnd: False,
        GetWindowDisplayAffinity=lambda hwnd, affinity: write(affinity, target.affinity),
    )
    monkeypatch.setattr(capture, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(capture, "_user32", lambda: native)
    monkeypatch.setattr(
        _quick_capture,
        "describe",
        lambda hwnd, area, png, captured_at, title: {
            "app": "Editor",
            "title": title,
            "process": "editor.exe",
            "receipt": "sealed",
        },
    )
    return target


@pytest.mark.parametrize(
    "changed",
    [{"hwnd": 0}, {"pid": os.getpid()}, {"name": "WorkerW"}, {"affinity": 0x11}],
)
def test_ineligible_windows_never_reach_the_renderer(
    window: SimpleNamespace, changed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(capture, "_render", lambda *_: pytest.fail("ineligible capture"))
    original = capture.foreground_window()
    assert original == window.hwnd
    vars(window).update(changed)
    assert capture.foreground_window() == 0
    with pytest.raises(capture.CaptureError):
        capture.capture_window(original, "home", None)


def test_a_capture_stays_on_its_selected_window_and_rejects_an_empty_render(
    window: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    rendered: list[int] = []

    def paint(hwnd: int, owner: tuple[int, int]) -> capture._RenderedWindow:
        rendered.append(hwnd)
        image = Image.new("RGB", (4, 3), "black" if len(rendered) == 2 else "red")
        return image, _AREA, "Report", _CAPTURED_AT

    monkeypatch.setattr(capture, "_render", paint)
    original = capture.foreground_window()
    shot = capture.capture_window(original, "work", "server")
    assert shot.details == {
        "computer": "work",
        "computer_id": "server",
        "app": "Editor",
        "title": "Report",
        "process": "editor.exe",
        "captured_at": _CAPTURED_AT,
        "receipt": "sealed",
    }
    with Image.open(io.BytesIO(shot.png)) as png:
        assert png.format == "PNG"
        assert png.getpixel((1, 1)) == (255, 0, 0)
    with pytest.raises(capture.CaptureError):
        capture.capture_window(original, "work", "server")

    def replaced(*args: Any) -> dict[str, str]:
        window.pid += 1
        return {"title": "Different process"}

    monkeypatch.setattr(_quick_capture, "describe", replaced)
    with pytest.raises(capture.CaptureError):
        capture.capture_window(original, "work", "server")
    window.hwnd += 1
    with pytest.raises(capture.CaptureError):
        capture.capture_window(original, "work", "server")
    assert rendered == [original, original, original]


def test_a_stalled_window_cannot_block_a_different_capture(
    window: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = window.hwnd
    release = threading.Event()
    finished = threading.Event()

    def paint(hwnd: int, owner: tuple[int, int]) -> capture._RenderedWindow:
        if hwnd == first:
            release.wait()
            finished.set()
        image = Image.new("RGB", (4, 3), "red" if hwnd == first else "blue")
        return image, _AREA, f"Report {hwnd}", _CAPTURED_AT

    monkeypatch.setattr(capture, "_render", paint)
    try:
        with monkeypatch.context() as timeout, pytest.raises(capture.CaptureError):
            timeout.setattr(capture, "_PAINT_TIMEOUT", 0)
            capture.capture_window(first, "work", "pc_one")
        window.hwnd += 1
        shot = capture.capture_window(window.hwnd, "visitor", None)
        assert shot.details["title"] == f"Report {window.hwnd}"
        assert shot.details["computer"] == "visitor"
        assert "computer_id" not in shot.details and "receipt" not in shot.details
        with Image.open(io.BytesIO(shot.png)) as png:
            assert png.getpixel((1, 1)) == (0, 0, 255)
    finally:
        release.set()
        assert finished.wait(1)
