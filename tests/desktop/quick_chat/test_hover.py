"""Quick Chat's optional title-bar trigger, without controlling the real mouse."""

import threading
from ctypes import wintypes as w
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from desktop.quick_chat import hover


def test_title_strip_spans_the_visible_frame_and_scales_the_gap() -> None:
    # 125% on the monitor left of the primary display.
    frame = w.RECT(-1500, -40, -60, 900)
    left = hover._placement(1, w.POINT(-1500, -40), frame, -240, 120)
    right = hover._placement(1, w.POINT(-61, -1), frame, -240, 120)
    assert left == right and left is not None
    assert left.left + left.width == -240 - 40
    assert hover._placement(1, w.POINT(-61, 0), frame, -240, 120) is None

    # With no usable DWM button group, still leave space for all three controls.
    fallback = hover._placement(1, w.POINT(-1200, -20), frame, None, 96)
    assert fallback and fallback.left + fallback.width == frame.right - 3 * 46 - 32
    assert hover._placement(1, w.POINT(1, 1), w.RECT(0, 0, 180, 400), None, 96) is None


def test_hover_does_not_replace_an_app_control_under_the_pointer() -> None:
    button = hover._Button(1, 200, 4, 30, 24)
    over = w.POINT(215, 8)
    beside = w.POINT(100, 8)
    dwell = hover._Dwell()
    dwell.update(button, beside, 0)
    assert dwell.visible is None
    dwell.update(button, over, 1)
    assert dwell.visible is None
    dwell.update(button, beside, 2)
    assert dwell.visible == button
    dwell.update(button, over, 3)
    assert dwell.visible == button
    dwell.update(None, beside, 4)
    assert dwell.visible is None


def test_click_requires_the_same_foreground_target_and_hides_before_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clicks: list[int] = []
    closed = threading.Event()
    first = hover._Button(1, 200, 4, 30, 24)
    second = hover._Button(2, 200, 4, 30, 24)

    class Overlay:
        visible: hover._Button | None = None
        target = first

        def messages(self) -> hover._Button | None:
            # Simulate another app taking focus just as we process the first click.
            if self.visible:
                self.target = second
            return self.visible

        def candidate(self, point: w.POINT) -> hover._Button:
            point.x, point.y = (210, 8) if self.visible else (100, 8)
            return self.target

        def dragging(self) -> bool:
            return False

        def show(self, button: hover._Button | None, point: w.POINT) -> None:
            self.visible = button

        def wait(self) -> None:
            pass

        def close(self) -> None:
            closed.set()

    overlay = Overlay()
    monkeypatch.setattr(hover, "_Overlay", lambda: overlay)
    monkeypatch.setattr(hover, "time", SimpleNamespace(monotonic=count().__next__))
    monkeypatch.setattr(hover, "sys", SimpleNamespace(platform="win32"))

    def request(hwnd: int) -> None:
        assert overlay.visible is None
        clicks.append(hwnd)
        trigger.close()

    trigger = hover.HoverButton(request)
    try:
        with patch.object(threading.Thread, "start", side_effect=RuntimeError):
            trigger.set_enabled(True)
        trigger.set_enabled(True)
        assert closed.wait(1)
        assert clicks == [second.target]
    finally:
        trigger.close()
