"""Quick Chat's public popup bridge and the native lifetime around it."""

from __future__ import annotations

import base64
import sys
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from desktop import _windows
from desktop.bridge import BridgeError
from desktop.page_events import PageEventDispatcher
from desktop.page_permissions import PagePermissions
from desktop.quick_chat import capture, preview
from desktop.quick_chat.popup import QuickChat, QuickChatBridge
from desktop.quick_chat.settings import QuickChatTarget

_ORIGIN = "https://server.example"


class _Event:
    def __init__(self) -> None:
        self.handlers: list[Callable[..., None]] = []

    def __iadd__(self, handler: Callable[..., None]) -> _Event:
        self.handlers.append(handler)
        return self

    def __isub__(self, handler: Callable[..., None]) -> _Event:
        self.handlers.remove(handler)
        return self

    def __call__(self) -> None:
        for handler in self.handlers.copy():
            handler()


class _Strip:
    def __init__(self, form: Any, on_remove: Callable[[str], None]) -> None:
        form.remove = on_remove
        self.images: dict[str, bytes] = {}

    def add(self, key: str, data: bytes) -> None:
        self.images[key] = data

    def remove(self, key: str) -> None:
        self.images.pop(key)


@pytest.fixture
def desktop(monkeypatch: pytest.MonkeyPatch) -> Any:
    events = SimpleNamespace(UserPreferenceChanged=_Event())
    monkeypatch.setitem(sys.modules, "Microsoft.Win32", SimpleNamespace(SystemEvents=events))
    monkeypatch.setattr(preview, "PreviewStrip", _Strip)
    target = QuickChatTarget(_ORIGIN, "alex", "ephemeral", "")
    state = SimpleNamespace(target=target, allow=False, requests=[], opened=[], windows=[])
    page = PageEventDispatcher()

    def deliver(script: str) -> bool:
        state.opened.append(script)
        return bool(state.handled)

    host = SimpleNamespace(run_js=deliver)
    page.attach_window(host)

    def create_window(_title: str, **kwargs: Any) -> Any:
        form: SimpleNamespace = SimpleNamespace(
            FormClosed=_Event(),
            Deactivate=_Event(),
            InvokeRequired=False,
            webview=SimpleNamespace(Focus=lambda: None),
            Show=lambda: setattr(form, "Visible", True),
            Hide=lambda: setattr(form, "Visible", False),
            Activate=lambda: None,
            on_system_theme_changed=lambda: None,
        )
        events.UserPreferenceChanged += form.on_system_theme_changed
        form.Close = form.FormClosed
        window = SimpleNamespace(native=form, api=kwargs["js_api"], run_js=lambda _: True)
        state.windows.append(window)
        return window

    def confirm(_title: str, message: str) -> bool:
        state.requests.append(message)
        return bool(state.allow)

    permissions = PagePermissions(
        page_url=lambda: _ORIGIN,
        own_server=lambda _: False,
        confirm=confirm,
    )
    permissions.page_loaded()
    controller = QuickChat(
        webview=SimpleNamespace(create_window=create_window),
        settings_path=None,
        permissions=permissions,
        page_events=page,
        focus_main=lambda: None,
        computer=lambda origin: ("office", "pc_one"),
    )
    monkeypatch.setattr(controller.settings, "target", lambda: state.target)

    def show(data: bytes | None) -> None:
        image = (
            capture.Capture(data, {"title": data.decode(), "receipt": "private"}) if data else None
        )
        controller._show(target, 0, image)

    state.show = show
    state.controller = controller
    state.permissions = permissions
    try:
        yield state
    finally:
        controller.close_window()
        page.close()
        assert not events.UserPreferenceChanged.handlers


def test_pin_hide_reopen_handoff_and_close_share_one_conversation(desktop: Any) -> None:
    desktop.show(b"first")
    window = desktop.windows[0]
    form = window.native
    api: QuickChatBridge = window.api
    first = api.quickChatReady()
    assert first["visible"] and not first["pinned"]
    assert api.quickChatPin(True) and form.TopMost
    form.Deactivate()
    assert form.Visible
    api.quickChatPin(False)
    form.Deactivate()
    assert not form.Visible
    desktop.show(None)
    assert api.quickChatReady()["error"] and form.Visible
    desktop.show(b"second")
    form.remove(first["captures"][0])
    assert len(api.quickChatReady()["captures"]) == 1
    assert len(desktop.windows) == 1 and not desktop.requests
    desktop.handled = False
    assert not api.quickChatOpen("alex", "ses_one") and form.Visible
    desktop.handled = True
    assert api.quickChatOpen("alex", "ses_one") and not form.Visible
    assert _ORIGIN in desktop.opened[0] and "ses_one" in desktop.opened[0]
    form.Close()
    with pytest.raises(BridgeError, match="quick_chat_closed"):
        api.quickChatReady()
    desktop.show(b"new")
    assert len(desktop.windows) == 2
    assert len(desktop.windows[1].api.quickChatReady()["captures"]) == 1


def test_only_approved_snapshot_can_leave_desktop_even_across_hide_and_navigation(
    desktop: Any,
) -> None:
    desktop.show(b"one")
    desktop.show(b"two")
    window = desktop.windows[0]
    api: QuickChatBridge = window.api
    state = api.quickChatReady()
    one, two = state["captures"]
    assert "private" not in str(state) and "title" not in state
    assert not desktop.requests
    with pytest.raises(BridgeError, match="quick_chat_unavailable"):
        api.quickChatCapture(one)
    with pytest.raises(BridgeError, match="declined"):
        api.quickChatApprove([one, two])
    assert _ORIGIN in desktop.requests[0]
    desktop.allow = True
    api.quickChatApprove([one, two])
    first = api.quickChatCapture(one)
    assert base64.b64decode(first["base64"]) == b"one"
    assert first["quick_chat"] == {"title": "one", "receipt": "private"}
    with pytest.raises(BridgeError, match="quick_chat_unavailable"):
        api.quickChatImage(one)
    window.native.Deactivate()
    assert base64.b64decode(api.quickChatImage(two)) == b"two"
    with pytest.raises(BridgeError, match="quick_chat_unavailable"):
        api.quickChatCapture(two)
    with pytest.raises(BridgeError, match="quick_chat_unavailable"):
        api.quickChatApprove([two])
    desktop.show(b"three")
    api.quickChatSent([one, two])
    (three,) = api.quickChatReady()["captures"]
    with pytest.raises(BridgeError, match="quick_chat_unavailable"):
        api.quickChatImage(three)
    current = True
    with desktop.permissions.document(_ORIGIN, lambda: current):
        api.quickChatApprove([three])
    current = False
    with pytest.raises(BridgeError, match="quick_chat_unavailable"):
        api.quickChatCapture(three)
    api.quickChatApprove([three])
    desktop.target = QuickChatTarget(_ORIGIN, "alex", "ephemeral", "")
    with pytest.raises(BridgeError, match="quick_chat_closed"):
        api.quickChatCapture(three)


def test_server_change_during_window_creation_discards_the_capture(
    desktop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = threading.Event()

    def switch_server(form: Any, on_remove: Callable[[str], None]) -> _Strip:
        form.Visible = False
        form.FormClosed += closed.set
        desktop.target = QuickChatTarget("https://next.example", "alex", "ephemeral", "")
        return _Strip(form, on_remove)

    monkeypatch.setattr(preview, "PreviewStrip", switch_server)
    desktop.show(b"for the previous server")
    assert closed.is_set()
    assert not desktop.windows[0].native.Visible


def test_close_discards_in_flight_window_capture(
    desktop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop.show(b"before")
    rendering = threading.Event()
    release = threading.Event()
    delivered = threading.Event()

    def delayed(_hwnd: int, computer: str, computer_id: str | None) -> capture.Capture:
        rendering.set()
        assert (computer, computer_id) == ("office", "pc_one")
        assert release.wait(1)
        return capture.Capture(b"late", {})

    def run(_window: Any, action: Callable[[], None]) -> None:
        action()
        delivered.set()

    monkeypatch.setattr(capture, "capture_window", delayed)
    monkeypatch.setattr(_windows, "on_window_thread", run)
    desktop.controller._request(1, desktop.target)
    assert rendering.wait(1)
    desktop.windows[0].native.Close()
    release.set()
    assert delivered.wait(1)
    assert len(desktop.windows) == 1
