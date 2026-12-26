"""The single Quick Chat window, owned by the running Windows Desktop.

The WinForms thread owns the popup, including its in-memory screenshots.
The capture worker and the two native triggers never own GUI objects.
"""

from __future__ import annotations

import base64
import importlib
import logging
import secrets
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, Future
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from desktop import _windows
from desktop.bridge import BridgeError, _reject_with_error_codes
from desktop.page_events import PageEventDispatcher
from desktop.window import is_session_link_part

if TYPE_CHECKING:
    from pathlib import Path

    from desktop.page_permissions import PagePermissions
    from desktop.system_actions import DesktopSystemActions
    from desktop.window import WebviewModule

    from .capture import Capture
    from .preview import PreviewStrip
    from .settings import QuickChatTarget

logger = logging.getLogger("vbot.desktop.quick_chat")
_MAX_IMAGES = 8
_MAX_BYTES = 64 * 1024 * 1024
_MINIMUM = (340, 380)


class QuickChat:
    """One popup for all external applications, scoped to one settings target."""

    def __init__(
        self,
        *,
        webview: WebviewModule,
        settings_path: Path | None,
        permissions: PagePermissions,
        system_actions: DesktopSystemActions,
        page_events: PageEventDispatcher,
        focus_main: Callable[[], None],
        computer: Callable[[str], tuple[str, str | None]],
    ) -> None:
        from .settings import QuickChatSettings

        self._webview = webview
        self._permissions = permissions
        self._system_actions = system_actions
        self._page_events = page_events
        self._focus_main = focus_main
        self._computer = computer
        self._host: Any = None
        self._popup: QuickChatBridge | None = None
        self._capturing = threading.Lock()
        self._closing = False
        self.settings = QuickChatSettings(
            settings_path=settings_path,
            on_request=self._request,
            on_change=self._changed,
        )

    def start(self, window: Any) -> None:
        self._host = window
        self.settings.start()

    def close_window(self) -> None:
        """Run on the GUI thread after the main window has accepted a close."""
        self._closing = True
        if self._popup:
            self._popup._close()

    def _changed(self) -> None:
        # Called from inside the settings change. Never wait for the UI while
        # switching servers or applying a preference.
        form = getattr(self._host, "native", None)
        if form is not None and self._popup and not self._closing:
            system = importlib.import_module("System")
            form.BeginInvoke(system.Action(self._close_stale))

    def _close_stale(self) -> None:
        if self._popup and self._popup._active_origin() is None:
            self._popup._close()

    def _request(self, hwnd: int, target: QuickChatTarget) -> None:
        if self._closing or not self._capturing.acquire(blocking=False):
            return
        # X cancels a rendering for this popup. Retirement of the previous
        # target's popup must not cancel the first capture for its replacement.
        original = self._popup

        def deliver(image: Capture | None) -> None:
            if self._popup is original or (
                self._popup is None and original is not None and original._target is not target
            ):
                self._show(target, hwnd, image)

        def capture() -> None:
            from .capture import CaptureError, capture_window

            try:
                if self._closing or target is not self.settings.target():
                    return
                try:
                    image = capture_window(hwnd, *self._computer(target.origin))
                except CaptureError:
                    image = None
                if not self._closing:
                    _windows.on_window_thread(self._host, lambda: deliver(image))
            except Exception:
                if not self._closing:
                    logger.exception("Quick Chat could not open")
            finally:
                self._capturing.release()

        try:
            threading.Thread(target=capture, name="vbot-quick-chat", daemon=True).start()
        except RuntimeError:
            self._capturing.release()
            logger.warning("Quick Chat capture could not start", exc_info=True)

    def _show(self, target: QuickChatTarget, hwnd: int, image: Capture | None) -> None:
        self._close_stale()
        if self._closing or target is not self.settings.target():
            return
        if not self._popup:
            popup = QuickChatBridge(
                target,
                lambda: None if self._closing else self.settings.target(),
                self._permissions,
                self._system_actions,
                self._page_events,
                self._focus_main,
                self._closed,
            )
            popup._create(self._webview, hwnd)
            if popup._closed:
                return
            self._popup = popup
            # A server switch during creation could not schedule retirement:
            # the new popup was not visible to _changed yet.
            if self._closing or target is not self.settings.target():
                popup._close()
                return
        self._popup._show(image)

    def _closed(self) -> None:
        self._popup = None


@_reject_with_error_codes
class QuickChatBridge:
    """The popup's complete JS API. A page cannot request a new capture."""

    def __init__(
        self,
        target: QuickChatTarget,
        current: Callable[[], QuickChatTarget | None],
        permissions: PagePermissions,
        system_actions: DesktopSystemActions,
        main_events: PageEventDispatcher,
        focus_main: Callable[[], None],
        closed: Callable[[], None],
    ) -> None:
        self._target = target
        self._current = current
        self._permissions = permissions
        self._system_actions = system_actions
        self._main_events = main_events
        self._focus_main = focus_main
        self._handoff: Future[bool] | None = None
        self._on_closed = closed
        self._events = PageEventDispatcher()
        self._window: Any = None
        self._strip: PreviewStrip
        self._images: dict[str, Capture] = {}
        self._pinned = False
        self._ready = False
        self._version = 0
        self._error = ""
        self._closed = False
        self._inactive = False
        self._consent = threading.Lock()
        self._approved: set[str] = set()
        self._approval_current: Callable[[], bool] | None = None

    def _active_origin(self) -> str | None:
        if not self._closed and self._current() is self._target:
            return self._target.origin
        return None

    def _create(self, webview: WebviewModule, hwnd: int) -> None:
        from .preview import PreviewStrip

        self._window = webview.create_window(
            "Quick Chat · vBot",
            url=f"{self._target.origin}/?quick_chat=1&desktop_session={secrets.token_hex(12)}",
            js_api=self,
            width=460,
            height=600,
            min_size=_MINIMUM,
            text_select=True,
            background_color="#15130F",
        )
        self._events.attach_window(self._window)
        form = self._window.native
        try:
            form.Activated += self._activate
            form.Deactivate += self._deactivate
            form.FormClosed += self._dispose
            self._strip = PreviewStrip(form, lambda key: self._remove([key]))
            form.MinimizeBox = False
            form.MaximizeBox = False
            if hwnd:
                self._place(form, hwnd)
        except Exception:
            form.Close()
            raise

    @staticmethod
    def _place(form: Any, hwnd: int) -> None:
        """Start near the right edge of the source monitor, inside its work area."""
        forms = importlib.import_module("System.Windows.Forms")
        system = importlib.import_module("System")
        area = forms.Screen.FromHandle(system.IntPtr(hwnd)).WorkingArea
        # Move to the destination first so WinForms applies that screen's DPI.
        form.Location = type(form.Location)(area.Left, area.Top)
        form.Width = min(form.Width, area.Width)
        form.Height = min(form.Height, area.Height)
        form.Left = max(area.Left, area.Right - form.Width - 24)
        form.Top = area.Top + max(0, (area.Height - form.Height) // 2)

    def _dispose(self, *_: Any) -> None:
        self._closed = True
        self._retire_handoff()
        self._images.clear()
        self._approved.clear()
        self._approval_current = None
        self._events.close(wait=False)
        self._on_closed()
        # pythonnet supplies the base Form as sender, not pywebview's subclass.
        form = self._window.native
        form.Activated -= self._activate
        form.Deactivate -= self._deactivate
        form.FormClosed -= self._dispose
        # pywebview 6.2.1 hooks a static .NET event on every form. Without
        # detaching, even closed Quick Chat windows survive until Desktop exits.
        events = importlib.import_module("Microsoft.Win32").SystemEvents
        events.UserPreferenceChanged -= form.on_system_theme_changed

    def _close(self) -> None:
        self._window.native.Close()

    def _activate(self, *_: Any) -> None:
        self._inactive = False

    def _deactivate(self, *_: Any) -> None:
        self._inactive = True
        self._hide_if_inactive()

    def _hide_if_inactive(self, *, pin_changed: bool = False) -> None:
        if (
            self._inactive
            and not self._closed
            and not self._pinned
            and not self._consent.locked()
            and self._window.native.Visible
        ):
            self._hide()
        elif pin_changed:
            self._publish()

    def _hide(self) -> None:
        form = self._window.native
        if form.Visible:
            form.Hide()
            self._publish()

    def _show(self, image: Capture | None) -> None:
        self._retire_handoff()
        form = self._window.native
        if image is None:
            self._error = "unavailable"
        elif (
            len(self._images) >= _MAX_IMAGES
            or sum(len(entry.png) for entry in self._images.values()) + len(image.png) > _MAX_BYTES
        ):
            self._error = "limit"
        else:
            key = secrets.token_hex(12)
            self._strip.add(key, image.png)
            self._images[key] = image
            self._error = ""
        form.Show()
        form.Activate()
        form.webview.Focus()
        self._publish()

    def _remove(self, keys: list[str]) -> None:
        for key in keys:
            if key in self._images:
                self._strip.remove(key)
                del self._images[key]
                self._approved.discard(key)
                if self._error == "limit":
                    self._error = ""
        self._publish()

    def _state(self) -> dict[str, Any]:
        return {
            "version": self._version,
            "visible": bool(self._window.native.Visible),
            "agent": self._target.agent,
            "mode": self._target.mode,
            "session": self._target.session,
            "pinned": self._pinned,
            "captures": list(self._images),
            "error": self._error,
        }

    def _publish(self) -> None:
        self._version += 1
        if self._ready:
            self._events.publish_quick_chat(self._state(), self._target.origin)

    def _gui[T](self, action: Callable[[], T]) -> T:
        # Guard both sides of the WinForms thread hop. The selected server
        # and the caller's document can change while the callback waits.
        valid = self._permissions.document_guard()
        results: list[T] = []

        def run() -> None:
            if self._active_origin() and valid():
                results.append(action())

        if self._active_origin():
            _windows.on_window_thread(self._window, run)
        if not results:
            raise BridgeError("quick_chat_closed")
        return results[0]

    def quickChatReady(self) -> dict[str, Any]:  # noqa: N802
        def ready() -> dict[str, Any]:
            self._ready = True
            return self._state()

        return self._gui(ready)

    def quickChatPin(self, pinned: bool) -> bool:  # noqa: N802
        if not isinstance(pinned, bool):
            raise BridgeError("quick_chat_invalid")

        def pin() -> bool:
            self._window.native.TopMost = self._pinned = pinned
            self._hide_if_inactive(pin_changed=True)
            return pinned

        return self._gui(pin)

    @contextmanager
    def _consenting(self) -> Iterator[None]:
        if not self._consent.acquire(blocking=False):
            raise BridgeError("quick_chat_unavailable")
        try:
            yield
        finally:
            self._consent.release()
            # A native dialog can take focus. Apply a deferred hide only if
            # the popup did not regain focus before the user answered.
            if self._inactive and not self._closed:
                _windows.on_window_thread(self._window, self._hide_if_inactive)

    def setClipboardText(self, text: Any) -> dict[str, bool]:  # noqa: N802
        with self._consenting():
            if not self._gui(lambda: self._window.native.Visible):
                raise BridgeError("quick_chat_unavailable")
            self._system_actions.set_clipboard_text(
                text, authorize=self._permissions.write_clipboard
            )
        return {"copied": True}

    def openExternalUrl(self, url: Any) -> dict[str, bool]:  # noqa: N802
        if not self._gui(lambda: self._window.native.Visible):
            raise BridgeError("quick_chat_unavailable")
        self._system_actions.open_external_url(url)
        return {"opened": True}

    def quickChatApprove(self, ids: list[str]) -> None:  # noqa: N802
        """Authorize one submission while visible, before any uploads begin."""
        if (
            not isinstance(ids, list)
            or not 0 < len(ids) <= _MAX_IMAGES
            or not all(isinstance(key, str) for key in ids)
        ):
            raise BridgeError("quick_chat_invalid")
        requested = set(ids)
        current = self._permissions.document_guard()

        def approve() -> bool:
            if not requested.issubset(self._images):
                return False
            self._approved = requested
            self._approval_current = current
            return True

        with self._consenting():
            if not self._gui(
                lambda: requested.issubset(self._images) and self._window.native.Visible
            ):
                raise BridgeError("quick_chat_unavailable")
            self._permissions.send_quick_chat_images(len(requested))
            if not self._gui(approve):
                raise BridgeError("quick_chat_unavailable")

    def _take(self, key: str) -> Capture:
        """A focus change must not interrupt the remaining reads of an approved send."""

        def take() -> Capture | None:
            if (
                isinstance(key, str)
                and key in self._approved
                and self._approval_current
                and self._approval_current()
            ):
                self._approved.remove(key)
                return self._images.get(key)
            return None

        image = self._gui(take)
        if image is None:
            raise BridgeError("quick_chat_unavailable")
        return image

    def quickChatCapture(self, key: str) -> dict[str, Any]:  # noqa: N802
        image = self._take(key)
        return {"base64": base64.b64encode(image.png).decode("ascii"), "quick_chat": image.details}

    def quickChatImage(self, key: str) -> str:  # noqa: N802
        """Older WebUIs consume the same approval for just the PNG."""
        return base64.b64encode(self._take(key).png).decode("ascii")

    def quickChatSent(self, ids: list[str]) -> None:  # noqa: N802
        if (
            not isinstance(ids, list)
            or len(ids) > _MAX_IMAGES
            or not all(isinstance(key, str) for key in ids)
        ):
            raise BridgeError("quick_chat_invalid")
        self._gui(lambda: self._remove(ids))

    def _retire_handoff(self) -> None:
        request, self._handoff = self._handoff, None
        if request is not None:
            request.cancel()

    def quickChatOpen(self, agent: str, session: str) -> bool:  # noqa: N802
        if not is_session_link_part(agent) or not is_session_link_part(session):
            raise BridgeError("quick_chat_invalid")

        def begin() -> Future[bool] | None:
            # Register on the GUI thread so a close or another invocation can
            # cancel a queued request as soon as it supersedes this one.
            if not self._window.native.Visible:
                return None
            self._handoff = self._main_events.request_open_session(
                agent, session, self._target.origin
            )
            return self._handoff

        request = self._gui(begin)
        if request is None:
            return False

        def current() -> bool:
            return self._handoff is request and self._permissions.document_is_current()

        while current():
            try:
                handled = request.result(timeout=3)
            except CancelledError:
                return False
            except TimeoutError:
                # Only a queued handoff can time out. Once dispatched, the page
                # can still accept it. Wait while this invocation is current.
                if request.cancel():
                    return False
                continue
            if not handled or not current():
                return False
            self._focus_main()
            self._gui(lambda: self._hide() if self._handoff is request else None)
            return True
        request.cancel()
        return False
