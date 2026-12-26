"""Quick Chat's public popup bridge and the native lifetime around it."""

from __future__ import annotations

import base64
import json
import re
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import Mock, patch

import pytest

from desktop import _webview_bridge, _windows
from desktop.bridge import BridgeError, DesktopBridge
from desktop.page_events import PageEventDispatcher
from desktop.page_permissions import PagePermissions
from desktop.quick_chat import capture, preview
from desktop.quick_chat.popup import QuickChat, QuickChatBridge
from desktop.quick_chat.settings import QuickChatTarget
from desktop.system_actions import DesktopSystemActions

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

    def __call__(self, *args: Any) -> None:
        for handler in self.handlers.copy():
            handler(*args)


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
    state.main_url = _ORIGIN
    state.on_confirm = lambda: None
    state.own = False
    state.focus = threading.Event()
    state.copied = []
    state.links = []
    page = PageEventDispatcher()
    state.page = page

    def deliver(script: str) -> bool:
        state.opened.append(script)
        return bool(state.handled)

    host = SimpleNamespace(run_js=deliver)
    page.attach_window(host)

    def create_window(_title: str, **kwargs: Any) -> Any:
        form: SimpleNamespace = SimpleNamespace(
            FormClosed=_Event(),
            Activated=_Event(),
            Deactivate=_Event(),
            InvokeRequired=False,
            webview=SimpleNamespace(Focus=lambda: None),
            Show=lambda: setattr(form, "Visible", True),
            Hide=lambda: setattr(form, "Visible", False),
            Activate=lambda: form.Activated(),
            on_system_theme_changed=lambda: None,
        )
        events.UserPreferenceChanged += form.on_system_theme_changed
        form.Close = form.FormClosed
        window = SimpleNamespace(native=form, api=kwargs["js_api"], run_js=lambda _: True)
        state.windows.append(window)
        return window

    def confirm(_title: str, message: str) -> bool:
        state.requests.append(message)
        state.on_confirm()
        return bool(state.allow)

    def open_url(url: str) -> bool:
        state.links.append(url)
        return True

    permissions = PagePermissions(
        page_url=lambda: state.main_url,
        own_server=lambda _: state.own,
        confirm=confirm,
    )
    permissions.page_loaded()
    controller = QuickChat(
        webview=SimpleNamespace(create_window=create_window),
        settings_path=None,
        permissions=permissions,
        system_actions=DesktopSystemActions(
            clipboard_writer=state.copied.append,
            external_url_opener=open_url,
        ),
        page_events=page,
        focus_main=state.focus.set,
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
    assert not form.Visible
    desktop.show(None)
    assert api.quickChatReady()["error"] and form.Visible
    desktop.show(b"second")
    form.remove(first["captures"][0])
    assert len(api.quickChatReady()["captures"]) == 1
    assert len(desktop.windows) == 1 and not desktop.requests
    desktop.handled = False
    assert not api.quickChatOpen("alex", "ses_one") and form.Visible
    assert not desktop.focus.is_set()
    desktop.handled = True
    assert api.quickChatOpen("alex", "ses_one") and not form.Visible
    assert desktop.focus.is_set()
    assert _ORIGIN in desktop.opened[0] and "ses_one" in desktop.opened[0]
    form.Close()
    with pytest.raises(BridgeError, match="quick_chat_closed"):
        api.quickChatReady()
    desktop.show(b"new")
    assert len(desktop.windows) == 2
    assert len(desktop.windows[1].api.quickChatReady()["captures"]) == 1


@pytest.mark.parametrize("state", ["queued", "dispatched", "navigated"])
def test_handoff_timeout_cancels_only_a_waiting_request(desktop: Any, state: str) -> None:
    desktop.show(None)
    window = desktop.windows[0]
    request = Future[bool]()
    if state != "queued":
        assert request.set_running_or_notify_cancel()
    desktop.page.request_open_session = lambda *_: request
    current = True
    waits = 0

    def answer(timeout: float) -> bool:
        nonlocal current, waits
        waits += 1
        if waits == 1:
            current = state != "navigated"
            raise TimeoutError
        # Only the dispatched request from a still current document waits again.
        assert state == "dispatched" and waits == 2
        request.set_result(True)
        return True

    with (
        desktop.permissions.document(_ORIGIN, lambda: current),
        patch.object(request, "result", answer),
    ):
        assert window.api.quickChatOpen("alex", "ses_one") is (state == "dispatched")
    assert request.cancelled() is (state == "queued")
    assert desktop.focus.is_set() is (state == "dispatched")
    assert window.native.Visible is (state != "dispatched")


@pytest.mark.parametrize("dispatched", [False, True])
def test_handoff_cannot_follow_a_reopened_popup(desktop: Any, dispatched: bool) -> None:
    desktop.show(None)
    window = desktop.windows[0]
    request = Future[bool]()
    if dispatched:
        assert request.set_running_or_notify_cancel()
    desktop.page.request_open_session = lambda *_: request
    result = request.result

    def answer(timeout: float) -> bool:
        if dispatched:
            window.native.Deactivate()
            desktop.show(b"second")
            request.set_result(True)
        else:
            window.native.Close()
            assert request.cancelled()
            desktop.show(b"second")
        return result(timeout=0)

    with patch.object(request, "result", answer):
        assert not window.api.quickChatOpen("alex", "ses_one")
    assert not desktop.focus.is_set()
    assert desktop.windows[-1].native.Visible
    assert desktop.windows[-1].api.quickChatReady()["captures"]


@pytest.mark.parametrize("focus", ["away", "restored", "pinned"])
def test_capture_consent_defers_hiding_until_the_dialog_returns(desktop: Any, focus: str) -> None:
    desktop.show(b"one")
    window = desktop.windows[0]
    api: QuickChatBridge = window.api
    form = window.native
    (key,) = api.quickChatReady()["captures"]
    if focus == "pinned":
        api.quickChatPin(True)

    def deactivate() -> None:
        form.Deactivate()
        assert form.Visible
        if focus == "restored":
            form.Activate()

    desktop.on_confirm = deactivate
    desktop.allow = True
    api.quickChatApprove([key])
    assert form.Visible is (focus != "away")
    assert base64.b64decode(api.quickChatImage(key)) == b"one"


def test_capture_limits_reject_only_the_new_image(desktop: Any) -> None:
    class HalfLimit(bytes):
        @override
        def __len__(self) -> int:
            return 32 * 1024 * 1024

    desktop.show(HalfLimit(b"one"))
    api: QuickChatBridge = desktop.windows[0].api
    desktop.show(HalfLimit(b"two"))
    first, second = api.quickChatReady()["captures"]
    desktop.show(b"too much")
    assert api.quickChatReady()["error"] == "limit"
    assert api.quickChatReady()["captures"] == [first, second]
    api.quickChatSent([first])
    for _ in range(7):
        desktop.show(b"tiny")
    state = api.quickChatReady()
    assert len(state["captures"]) == 8 and not state["error"]
    desktop.show(b"ninth")
    assert api.quickChatReady()["error"] == "limit"
    assert api.quickChatReady()["captures"] == state["captures"]


def test_popup_actions_keep_native_consent_and_url_restrictions(desktop: Any) -> None:
    desktop.show(None)
    api: QuickChatBridge = desktop.windows[0].api
    with pytest.raises(BridgeError, match="declined"):
        api.setClipboardText("blocked")
    assert desktop.copied == []
    desktop.allow = True
    assert api.setClipboardText("approved") == {"copied": True}
    assert desktop.copied == ["approved"]
    with pytest.raises(ValueError):
        api.openExternalUrl("file:///example.txt")
    assert api.openExternalUrl(_ORIGIN) == {"opened": True}
    assert desktop.links == [_ORIGIN]


def test_popup_transport_limits_calls_to_its_own_document_and_origin(
    desktop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop.show(b"one")
    popup = desktop.windows[0]
    popup._js_api = popup.api
    (key,) = popup.api.quickChatReady()["captures"]
    scripts: list[str] = []
    popup.run_js = scripts.append
    popup.uid = "second"
    popup.url = _ORIGIN + "/?quick_chat=1"
    popup.get_current_url = lambda: popup.url
    popup.gui = SimpleNamespace(get_current_url=lambda uid: popup.url)
    popup.events = SimpleNamespace(before_load=_Event(), closed=_Event())
    main = SimpleNamespace(events=SimpleNamespace(before_load=_Event()), run_js=Mock())
    main_api = DesktopBridge(voice=Mock(), microphone=Mock(), permissions=desktop.permissions)
    desktop.main_url = None  # The main window still shows the connection screen.
    desktop.own = True

    class Browser:
        pywebview_window = popup
        on_navigation_start = Mock()
        on_script_notify = Mock()

    sdk = SimpleNamespace(initialize=lambda: SimpleNamespace(renderer="edgechromium"))
    monkeypatch.setitem(sys.modules, "webview", sdk)
    monkeypatch.setitem(sys.modules, "webview.util", SimpleNamespace(js_bridge_call=Mock()))
    monkeypatch.setitem(
        sys.modules, "webview.platforms.edgechromium", SimpleNamespace(EdgeChrome=Browser)
    )
    # Synchronous dispatch makes the absence of a response observable without a sleep.
    monkeypatch.setattr(
        _webview_bridge,
        "threading",
        SimpleNamespace(
            Lock=threading.Lock, Thread=lambda target, **_: SimpleNamespace(start=target)
        ),
    )
    with _webview_bridge.bind_webview_transport(main, main_api, desktop.permissions, lambda: None):
        sdk.initialize()
        browser = Browser()
        foreign = "https://other.example"
        navigation = SimpleNamespace(Uri=foreign, Cancel=False)
        browser.on_navigation_start(None, navigation)
        assert navigation.Cancel
        navigation = SimpleNamespace(Uri=popup.url, Cancel=False)
        browser.on_navigation_start(None, navigation)
        assert not navigation.Cancel
        popup.run_js("window.pywebview._createApi([])")

        def load() -> str:
            token = re.search(r'const key = "([0-9a-f]{64})"', scripts.pop())
            assert token is not None
            return token[1]

        credential = load()

        def send(method: str, *args: Any, source: str = _ORIGIN) -> None:
            message = json.dumps([method, json.dumps([credential, *args]), "1"])
            browser.on_script_notify(
                None, SimpleNamespace(Source=source, get_WebMessageAsJson=lambda: message)
            )

        send("quickChatApprove", [key], source=foreign)
        send("getClipboardText")
        send("getDesktopCapabilities")
        send("_hide")
        assert not scripts
        send("quickChatApprove", [key])
        assert credential in scripts[-1] and _ORIGIN in scripts[-1] and not desktop.requests
        assert base64.b64decode(popup.api.quickChatImage(key)) == b"one"
        desktop.own = False
        desktop.allow = True
        desktop.on_confirm = lambda: setattr(popup, "url", foreign)
        send("setClipboardText", "changed during consent")
        assert not desktop.copied and _ORIGIN in desktop.requests[-1]
        popup.url = _ORIGIN
        browser.on_navigation_start(None, navigation)
        scripts.clear()
        send("openExternalUrl", _ORIGIN)
        assert not scripts and not desktop.links
        popup.run_js("window.pywebview._createApi([])")
        credential = load()
        popup.events.closed()
        send("openExternalUrl", _ORIGIN)
        assert not scripts and not desktop.links


def test_native_previews_dispose_images_and_detach_handlers_on_removal_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forms = Mock()
    forms.Button.side_effect = lambda: Mock(Click=_Event(), Tag=None)
    row = forms.FlowLayoutPanel.return_value
    row.DpiChangedAfterParent = _Event()
    row.Parent.ClientSize = SimpleNamespace(Width=460, Height=600)
    row.LogicalToDeviceUnits.side_effect = lambda value: value
    form = Mock(ClientSizeChanged=_Event(), Disposed=_Event())
    first, second = Mock(), Mock()
    monkeypatch.setitem(sys.modules, "System.Windows.Forms", forms)
    monkeypatch.setitem(sys.modules, "System.Drawing", Mock())
    monkeypatch.setattr(preview, "_preview_bitmap", Mock(side_effect=[first, second]))
    strip = preview.PreviewStrip(form, lambda key: strip.remove(key))
    strip.add("one", b"one")
    strip.add("two", b"two")
    large = form.Controls.Add.call_args_list[0].args[0]
    thumbnail, remove, last, last_remove = [
        call.args[0] for call in row.Controls.Add.call_args_list
    ]
    thumbnail.Click(thumbnail, None)
    assert large.Visible and large.BackgroundImage is first
    remove.Click(remove, None)
    assert not large.Visible and large.BackgroundImage is None
    first.Dispose.assert_called_once()
    second.Dispose.assert_not_called()
    for control in (thumbnail, remove):
        assert not control.Click.handlers
        control.Dispose.assert_called_once()
    form.Disposed(form, None)
    first.Dispose.assert_called_once()
    second.Dispose.assert_called_once()
    forms.ToolTip.return_value.Dispose.assert_called_once()
    assert not (last.Click.handlers or last_remove.Click.handlers or large.Click.handlers)
    assert not (
        form.Disposed.handlers
        or form.ClientSizeChanged.handlers
        or row.DpiChangedAfterParent.handlers
    )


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


@pytest.mark.parametrize("cause", ["server_change", "preview_failure", "closed"])
def test_interrupted_window_creation_discards_the_capture(
    desktop: Any, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    closed = threading.Event()

    def interrupt(form: Any, on_remove: Callable[[str], None]) -> _Strip:
        form.Visible = False
        form.FormClosed += closed.set
        if cause == "preview_failure":
            raise RuntimeError("preview unavailable")
        if cause == "closed":
            form.Close()
        else:
            desktop.target = QuickChatTarget("https://next.example", "alex", "ephemeral", "")
        return _Strip(form, on_remove)

    monkeypatch.setattr(preview, "PreviewStrip", interrupt)
    if cause == "preview_failure":
        with pytest.raises(RuntimeError, match="preview unavailable"):
            desktop.show(b"discarded")
    else:
        desktop.show(b"discarded")
    assert closed.is_set()
    assert not desktop.windows[0].native.Visible
    with pytest.raises(BridgeError, match="quick_chat_closed"):
        desktop.windows[0].api.quickChatReady()


@pytest.mark.parametrize("new_target", [False, True])
def test_close_discards_only_the_current_targets_in_flight_capture(
    desktop: Any, monkeypatch: pytest.MonkeyPatch, new_target: bool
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
    monkeypatch.setattr(QuickChatBridge, "_place", lambda *_: None)
    if new_target:
        desktop.target = QuickChatTarget(_ORIGIN, "sam", "new", "")
    with patch.object(threading.Thread, "start", side_effect=RuntimeError):
        desktop.controller._request(1, desktop.target)
    desktop.controller._request(1, desktop.target)
    assert rendering.wait(1)
    desktop.windows[0].native.Close()
    release.set()
    assert delivered.wait(1)
    if new_target:
        assert len(desktop.windows) == 2
        current = desktop.windows[1].api.quickChatReady()
        assert current["agent"] == "sam" and len(current["captures"]) == 1
    else:
        assert len(desktop.windows) == 1
