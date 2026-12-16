"""Quick Chat's native triggers must not outlive their selected server or Desktop."""

from __future__ import annotations

import queue
from collections.abc import Callable
from pathlib import Path

import pytest

from desktop import hotkey
from desktop.quick_chat import capture, hover
from desktop.quick_chat.settings import QuickChatSettings, QuickChatSettingsError, QuickChatTarget
from desktop.settings import read_section, update_section
from tests.desktop.hotkey_test_support import FakeHotkeyApi

_LOCAL = "http://localhost:22332"
_REMOTE = "https://remote.example"


def test_shortcut_and_hover_follow_one_live_server_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shortcuts: list[FakeHotkeyApi] = []
    buttons: list[Callable[[int], None]] = []
    launches: queue.Queue[tuple[int, QuickChatTarget]] = queue.Queue()
    dismissed: list[bool] = []

    def create_api() -> FakeHotkeyApi:
        api = FakeHotkeyApi()
        shortcuts.append(api)
        return api

    class Button:
        def __init__(self, click: Callable[[int], None]) -> None:
            self.click = click

        def set_enabled(self, enabled: bool) -> None:
            assert enabled
            buttons.append(self.click)

        def close(self) -> None:
            buttons.remove(self.click)

    monkeypatch.setattr(hover, "HoverButton", Button)
    monkeypatch.setattr(capture, "foreground_window", lambda: 23)
    settings = QuickChatSettings(
        settings_path=tmp_path / "settings.json",
        on_request=lambda window, target: launches.put((window, target)),
        on_change=lambda: dismissed.append(True),
        supported=True,
        hotkey_api_factory=create_api,
    )
    settings.set_server_url(_LOCAL)
    settings.update({"enabled": True, "agent": "alex", "hover": True}, expected_origin=_LOCAL)
    assert not shortcuts and not buttons and settings.target() is None
    settings.start()
    try:
        original = settings.target()
        assert original == QuickChatTarget(_LOCAL, "alex", "ephemeral", "")
        shortcuts[0].messages.put((hotkey.WM_HOTKEY, hotkey.HOTKEY_ID))
        assert launches.get(timeout=1) == (23, original)
        old_click = buttons[0]
        old_click(42)
        assert launches.get_nowait() == (42, original)
        settings.set_server_url(_REMOTE + "/")
        assert not buttons and shortcuts[0].unregistered.is_set()
        assert settings.target() is None and settings.status()["agent"] == ""
        settings.update(
            {"agent": "sam", "mode": "fixed", "session": "home", "hover": True},
            expected_origin=_REMOTE,
        )
        buttons[0](18)
        assert launches.get_nowait() == (18, QuickChatTarget(_REMOTE, "sam", "fixed", "home"))
        active = settings.target()
        settings.rename_agent("sam", "sky", expected_origin=_REMOTE, authorize=lambda _: None)
        assert settings.target() is active
        buttons[0](22)
        assert launches.get_nowait() == (22, QuickChatTarget(_REMOTE, "sky", "fixed", "home"))
        settings.update({"mode": "new"}, expected_origin=_REMOTE)
        assert settings.target() == QuickChatTarget(_REMOTE, "sky", "new", "")
        settings.set_server_url(_LOCAL)
        assert settings.target() == original and settings.target() is not original
        assert len(dismissed) == 3
        old_click(77)
        assert launches.empty()
    finally:
        settings.stop()
    settings.start()
    assert not buttons and shortcuts[-1].unregistered.is_set() and settings.target() is None


def test_invalid_or_stale_edits_never_apply_partial_settings(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    update_section("quick_chat", lambda _: {_LOCAL: {"future": "unchanged"}}, path)
    settings = QuickChatSettings(
        settings_path=path,
        on_request=lambda *_: None,
        on_change=lambda: None,
        supported=True,
    )
    settings.set_server_url(_LOCAL)
    edits: list[dict[str, object]] = [
        {"hover": True},
        {"mode": "fixed", "agent": "sam"},
        {"mode": []},
    ]
    for edit in edits:
        with pytest.raises(QuickChatSettingsError, match="quick_chat_config_invalid"):
            settings.update(edit, expected_origin=_LOCAL)
    with pytest.raises(QuickChatSettingsError, match="quick_chat_server_changed"):
        settings.update({"agent": "other"}, expected_origin=_REMOTE)
    refused = settings.update({"agent": "alex", "key": "Tab"}, expected_origin=_LOCAL)
    assert refused["error_code"] == hotkey.HOTKEY_ERROR_INVALID and refused["agent"] == ""
    assert read_section("quick_chat", path) == {_LOCAL: {"future": "unchanged"}}
    settings.update({"agent": "sam"}, expected_origin=_LOCAL)
    assert read_section("quick_chat", path)[_LOCAL]["future"] == "unchanged"
