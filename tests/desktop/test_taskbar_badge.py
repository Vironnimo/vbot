"""The Desktop taskbar badge as the page reaches it through the bridge."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from desktop import taskbar_badge
from desktop.bridge import BridgeError, DesktopBridge
from desktop.speech.microphone import MicrophoneService
from desktop.taskbar_badge import BADGE_ERROR_INVALID, TaskbarBadge
from desktop.wakeword.controller import VoiceController


def _bridge(badge: TaskbarBadge) -> DesktopBridge:
    return DesktopBridge(
        voice=cast(VoiceController, object()),
        microphone=cast(MicrophoneService, object()),
        taskbar_badge=badge,
    )


def test_the_badge_shows_the_count_until_it_is_removed() -> None:
    shown: list[tuple[str, str]] = []
    badge = TaskbarBadge()
    badge.attach(lambda label, description: shown.append((label, description)))
    bridge = _bridge(badge)

    # JavaScript numbers may arrive as floats.
    assert bridge.setTaskbarBadge(1.0) == {"count": 1}
    assert bridge.setTaskbarBadge(1) == {"count": 1}  # unchanged: the taskbar is left alone
    assert bridge.setTaskbarBadge(9) == {"count": 9}
    assert bridge.setTaskbarBadge(10) == {"count": 10}
    assert bridge.setTaskbarBadge(0) == {"count": 0}
    bridge.setTaskbarBadge(3)
    badge.clear()  # the page that sent the count is gone

    assert [label for label, _ in shown] == ["1", "9", "9+", "", "3", ""]
    # No badge has no description for assistive technology either.
    assert [bool(description) for _, description in shown] == [True, True, True, False, True, False]


def test_failed_native_updates_can_be_retried_with_the_same_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[int | None] = []

    def overlay(_handle: int, icon: int | None, _description: str | None) -> None:
        attempts.append(icon)
        if len(attempts) in (1, 3):
            raise OSError("shell unavailable")

    native = SimpleNamespace(
        IsDisposed=False,
        IsHandleCreated=True,
        Handle=SimpleNamespace(ToInt64=lambda: 1),
        DeviceDpi=96,
        BeginInvoke=lambda callback: callback(),
    )
    monkeypatch.setattr(taskbar_badge.sys, "platform", "win32")
    monkeypatch.setitem(taskbar_badge.sys.modules, "System", SimpleNamespace(Action=lambda f: f))
    monkeypatch.setattr(taskbar_badge, "_overlay_setter", lambda: overlay)
    monkeypatch.setattr(taskbar_badge, "_badge_icon", lambda *_: 7)
    monkeypatch.setattr(
        taskbar_badge, "win32_library", lambda _: SimpleNamespace(DestroyIcon=lambda _: None)
    )
    apply = taskbar_badge.bind_window_badge(SimpleNamespace(native=native))
    assert apply is not None
    badge = TaskbarBadge()
    badge.attach(apply)
    bridge = _bridge(badge)

    for count in (2, 0):
        with pytest.raises(BridgeError, match="badge_unavailable"):
            bridge.setTaskbarBadge(count)
        assert bridge.setTaskbarBadge(count) == {"count": count}
        assert bridge.setTaskbarBadge(count) == {"count": count}
    assert attempts == [7, 7, None, None]


@pytest.mark.parametrize("value", [-1, 1.5, "3", True, None, [3]])
def test_a_value_that_is_no_count_is_refused(value: Any) -> None:
    shown: list[tuple[str, str]] = []
    badge = TaskbarBadge()
    badge.attach(lambda label, description: shown.append((label, description)))

    with pytest.raises(BridgeError) as refused:
        _bridge(badge).setTaskbarBadge(value)

    assert str(refused.value) == BADGE_ERROR_INVALID
    assert shown == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_other_platforms_have_no_badge(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    monkeypatch.setattr(taskbar_badge.sys, "platform", platform)

    assert taskbar_badge.bind_window_badge(object()) is None
    badge = TaskbarBadge()
    native = taskbar_badge.bind_window_badge(object())
    if native is not None:
        badge.attach(native)
    assert _bridge(badge).setTaskbarBadge(3) == {"count": 3}
    assert badge.supported is False
