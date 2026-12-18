"""Optional Quick Chat button over the foreground app's title bar on Windows.

The button owns a small, non-activating window. Sampling the cursor on that
window's thread avoids a system-wide mouse hook or code in other processes.
Only a click requests a capture. Hovering uses window geometry alone.
"""

from __future__ import annotations

import ctypes as ct
import logging
import struct
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from ctypes import wintypes as w
from dataclasses import dataclass

from desktop._windows import win32_last_error, win32_library
from desktop.quick_chat.capture import foreground_window

logger = logging.getLogger("vbot.desktop.quick_chat")


@dataclass(frozen=True)
class _Button:
    target: int
    left: int
    top: int
    width: int
    height: int

    def contains(self, point: w.POINT) -> bool:
        return (
            self.left <= point.x < self.left + self.width
            and self.top <= point.y < self.top + self.height
        )


def _placement(
    target: int,
    point: w.POINT,
    frame: w.RECT,
    buttons_left: int | None,
    dpi: int,
) -> _Button | None:
    """Use physical screen coordinates, including negative monitor origins."""
    scale = dpi / 96
    if not (
        frame.left <= point.x < frame.right
        and frame.top <= point.y < frame.top + round(32 * scale) <= frame.bottom
    ):
        return None
    # Custom frames sometimes report an empty button group. Reserve three
    # standard caption controls there, plus space for e.g. Brave's tab menu.
    anchor = buttons_left if buttons_left is not None else frame.right - round(3 * 46 * scale)
    left = anchor - round((32 + 30) * scale)
    if left < frame.left + round(32 * scale):
        return None
    return _Button(target, left, frame.top + round(4 * scale), round(30 * scale), round(24 * scale))


class _Dwell:
    """Require a stable target before showing. Never appear under a pending click."""

    def __init__(self) -> None:
        self._candidate: _Button | None = None
        self._due = 0.0
        self.visible: _Button | None = None

    def update(self, candidate: _Button | None, point: w.POINT, now: float) -> None:
        if candidate != self._candidate:
            self.visible = None
            self._candidate = candidate
            self._due = now + 0.15
        if candidate and now >= self._due and not candidate.contains(point):
            self.visible = candidate


class HoverButton:
    """Expose the optional trigger while enabled. Clicks run on the hover thread."""

    def __init__(self, on_click: Callable[[int], None]) -> None:
        self._on_click = on_click
        self._lock = threading.Lock()
        self._closed = False
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def set_enabled(self, enabled: bool) -> None:
        if sys.platform != "win32":
            return
        with self._lock:
            if self._closed or enabled == (self._stop is not None):
                return
            if self._stop is not None:
                self._stop.set()
                self._stop = None
                return
            stop = threading.Event()
            if self._thread is None:
                thread = threading.Thread(
                    target=self._watch, name="vbot-quick-chat-hover", daemon=True
                )
                try:
                    thread.start()
                except RuntimeError:
                    logger.warning("Quick Chat hover button could not start", exc_info=True)
                    return
                self._thread = thread
            # The watcher first acquires this lock. Publish only a started thread.
            self._stop = stop

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._stop is not None:
                self._stop.set()
                self._stop = None
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=1)

    def _watch(self) -> None:
        # A rapid disable/enable can enqueue a fresh watch before cleanup.
        # Always finish destroying the old HWND before creating another.
        while True:
            with self._lock:
                stop = self._stop
                if stop is None:
                    self._thread = None
                    return
            try:
                with closing(_Overlay()) as overlay:
                    self._poll(overlay, stop)
            except OSError:
                logger.warning("Quick Chat hover button was unavailable", exc_info=True)
            except Exception:
                logger.exception("Quick Chat hover button stopped unexpectedly")
            finally:
                with self._lock:
                    if self._stop is stop:
                        self._stop = None

    def _poll(self, overlay: _Overlay, stop: threading.Event) -> None:
        dwell = _Dwell()
        while not stop.is_set():
            clicked = overlay.messages()
            point = w.POINT()
            candidate = overlay.candidate(point)
            if clicked and clicked == candidate and clicked.contains(point):
                overlay.show(None, point)
                dwell = _Dwell()
                if not stop.is_set():
                    self._on_click(clicked.target)
                continue
            if candidate != dwell.visible and overlay.dragging():
                candidate = None
            dwell.update(candidate, point, time.monotonic())
            overlay.show(dwell.visible, point)
            overlay.wait()


class _MonitorInfo(ct.Structure):
    _fields_ = [
        ("size", w.DWORD),
        ("bounds", w.RECT),
        ("work", w.RECT),
        ("flags", w.DWORD),
    ]


def _bind(library: ct.CDLL, name: str, result: type, *args: type) -> None:
    method = getattr(library, name)
    method.argtypes = args
    method.restype = result


class _Overlay:
    """Win32 calls and window resources owned by one hover thread."""

    def __init__(self) -> None:
        user = self._user = win32_library("user32")
        gdi = self._gdi = win32_library("gdi32")
        self._dwm = win32_library("dwmapi")
        controls = win32_library("comctl32")
        hwnd, handle, ptr, uint = w.HWND, w.HANDLE, w.LPVOID, w.UINT
        message = hwnd, uint, w.WPARAM, w.LPARAM
        _bind(controls, "SetWindowSubclass", w.BOOL, hwnd, ptr, ct.c_size_t, ct.c_size_t)
        _bind(controls, "DefSubclassProc", ct.c_ssize_t, *message)
        _bind(self._dwm, "DwmGetWindowAttribute", w.LONG, hwnd, uint, ptr, w.DWORD)
        _bind(user, "GetCursorPos", w.BOOL, ptr)
        _bind(user, "WindowFromPoint", hwnd, w.POINT)
        _bind(user, "GetAncestor", hwnd, hwnd, uint)
        _bind(user, "GetWindowRect", w.BOOL, hwnd, ptr)
        _bind(user, "GetWindowLongW", w.LONG, hwnd, w.INT)
        _bind(user, "GetDpiForWindow", uint, hwnd)
        _bind(user, "IsZoomed", w.BOOL, hwnd)
        _bind(user, "MonitorFromWindow", handle, hwnd, w.DWORD)
        _bind(user, "GetMonitorInfoW", w.BOOL, handle, ptr)
        _bind(user, "GetAsyncKeyState", w.SHORT, w.INT)
        _bind(user, "PeekMessageW", w.BOOL, ptr, hwnd, uint, uint, uint)
        _bind(user, "DispatchMessageW", ct.c_ssize_t, ptr)
        _bind(user, "MsgWaitForMultipleObjectsEx", w.DWORD, uint, ptr, uint, uint, uint)
        _bind(user, "ShowWindow", w.BOOL, hwnd, w.INT)
        _bind(user, "DestroyWindow", w.BOOL, hwnd)
        _bind(user, "LoadCursorW", handle, handle, ptr)
        _bind(user, "SetCursor", handle, handle)
        _bind(
            user,
            "CreateWindowExW",
            hwnd,
            w.DWORD,
            w.LPCWSTR,
            w.LPCWSTR,
            w.DWORD,
            w.INT,
            w.INT,
            w.INT,
            w.INT,
            hwnd,
            handle,
            handle,
            ptr,
        )
        _bind(
            user,
            "UpdateLayeredWindow",
            w.BOOL,
            hwnd,
            handle,
            ptr,
            ptr,
            handle,
            ptr,
            w.DWORD,
            ptr,
            w.DWORD,
        )
        _bind(gdi, "CreateCompatibleDC", handle, handle)
        _bind(gdi, "CreateDIBSection", handle, handle, ptr, uint, ptr, handle, w.DWORD)
        _bind(gdi, "SelectObject", handle, handle, handle)
        _bind(gdi, "DeleteObject", w.BOOL, handle)
        _bind(gdi, "DeleteDC", w.BOOL, handle)

        self._visible: _Button | None = None
        self._pressed: _Button | None = None
        self._hot = False
        hand = user.LoadCursorW(None, 32649)  # IDC_HAND

        def procedure(window: int, msg: int, wp: int, lp: int, *_: int) -> int:
            if msg == 0x0021:  # WM_MOUSEACTIVATE
                # Windows' optional activate-on-hover skips WS_EX_NOACTIVATE.
                return 3  # MA_NOACTIVATE
            if msg == 0x0020:  # WM_SETCURSOR
                user.SetCursor(hand)
                return 1
            return int(controls.DefSubclassProc(window, msg, wp, lp))

        # WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_TOPMOST.
        # SS_NOTIFY lets the STATIC receive pointer messages over its opaque pixels.
        self._window = user.CreateWindowExW(
            0x08080088,
            "STATIC",
            "vBot Quick Chat",
            0x80000100,
            0,
            0,
            0,
            0,
            None,
            None,
            None,
            None,
        )
        if not self._window:
            raise OSError(win32_last_error(), "Could not create the Quick Chat button")
        if sys.platform == "win32":
            # Keep the callback alive until the window has been destroyed.
            callback = ct.WINFUNCTYPE(ct.c_ssize_t, *message, ct.c_size_t, ct.c_size_t)
            self._procedure = callback(procedure)
            if not controls.SetWindowSubclass(self._window, self._procedure, 1, 0):
                self.close()
                raise OSError("Could not prevent activation of the Quick Chat button")

    def close(self) -> None:
        self._user.DestroyWindow(self._window)

    def candidate(self, point: w.POINT) -> _Button | None:
        user = self._user
        target = foreground_window()
        if not target or not user.GetCursorPos(ct.byref(point)):
            return None
        rect = w.RECT()
        if not user.GetWindowRect(target, ct.byref(rect)):
            return None
        dpi = user.GetDpiForWindow(target)
        # Skip most polls before asking DWM for the visible frame.
        if not dpi or not rect.top <= point.y < rect.top + dpi:
            return None
        if not self._over_target(point, target):
            return None
        frame = w.RECT()
        if self._dwm.DwmGetWindowAttribute(target, 9, ct.byref(frame), ct.sizeof(frame)):
            frame = rect  # DWMWA_EXTENDED_FRAME_BOUNDS unavailable
        # Borderless fullscreen can retain the maximized state. Exempt a
        # maximized app with a caption, even with an auto-hidden taskbar.
        if not user.IsZoomed(target) or not user.GetWindowLongW(target, -16) & 0x00C00000:
            monitor = _MonitorInfo(ct.sizeof(_MonitorInfo))
            if not user.GetMonitorInfoW(user.MonitorFromWindow(target, 0), ct.byref(monitor)):
                return None
            screen = monitor.bounds
            if (
                frame.left <= screen.left
                and frame.right >= screen.right
                and frame.top <= screen.top
                and frame.bottom >= screen.bottom
            ):
                return None  # borderless full screen
        group = w.RECT()
        anchor = None
        if (
            not self._dwm.DwmGetWindowAttribute(target, 5, ct.byref(group), ct.sizeof(group))
            and 0 < group.left < group.right <= rect.right - rect.left
            and group.bottom > group.top
        ):
            anchor = rect.left + group.left  # DWMWA_CAPTION_BUTTON_BOUNDS is window-relative
        button = _placement(target, point, frame, anchor, dpi)
        if button and button != self._visible:
            center = w.POINT(button.left + button.width // 2, button.top + button.height // 2)
            if not self._over_target(center, target):
                return None  # Another topmost window covers this part of the title bar.
        return button

    def _over_target(self, point: w.POINT, target: int) -> bool:
        under = self._user.WindowFromPoint(point)
        return bool(under == self._window or self._user.GetAncestor(under, 2) == target)  # GA_ROOT

    def dragging(self) -> bool:
        return any(self._user.GetAsyncKeyState(key) & 0x8000 for key in (1, 2, 4))

    def wait(self) -> None:
        # New mouse input wakes the visible window immediately. Also poll for
        # changes to the foreground window, position and pointer outside it.
        self._user.MsgWaitForMultipleObjectsEx(0, None, 35 if self._visible else 55, 0x04FF, 4)

    def messages(self) -> _Button | None:
        message = w.MSG()
        # Keep the system window procedure. Only intercept clicks on our own
        # window, and require a matching press and release on the same button.
        while self._user.PeekMessageW(ct.byref(message), None, 0, 0, 1):
            if message.hWnd == self._window:
                if message.message == 0x0201:  # WM_LBUTTONDOWN
                    self._pressed = self._visible
                    continue
                if message.message == 0x0202:  # WM_LBUTTONUP
                    clicked, self._pressed = self._pressed, None
                    return clicked
            self._user.DispatchMessageW(ct.byref(message))
        return None

    def show(self, button: _Button | None, point: w.POINT) -> None:
        hot = button is not None and button.contains(point)
        if not hot:
            self._pressed = None
        if self._visible == button and self._hot == hot:
            return
        if not button:
            self._user.ShowWindow(self._window, 0)  # SW_HIDE
        else:
            self._paint(button, hot)
            if not self._visible:
                self._user.ShowWindow(self._window, 8)  # SW_SHOWNA
        self._visible = button
        self._hot = hot

    def _paint(self, button: _Button, hot: bool) -> None:
        width, height = button.width, button.height
        pixels = _artwork(width, height, hot)
        # Top-down, 32-bit BITMAPINFOHEADER. UpdateLayeredWindow copies the
        # premultiplied pixels so the bitmap can be freed immediately.
        header = struct.pack("<IiiHHI20x", 40, width, -height, 1, 32, 0)
        gdi = self._gdi
        dc = gdi.CreateCompatibleDC(None)
        if not dc:
            raise OSError(win32_last_error(), "Could not create the Quick Chat device context")
        bitmap = None
        try:
            bits = ct.c_void_p()
            bitmap = gdi.CreateDIBSection(dc, header, 0, ct.byref(bits), None, 0)
            if not bitmap or not bits.value or not gdi.SelectObject(dc, bitmap):
                raise OSError(win32_last_error(), "Could not create the Quick Chat bitmap")
            ct.memmove(bits, pixels, len(pixels))
            dest, size = w.POINT(button.left, button.top), w.SIZE(width, height)
            blend = w.DWORD(0x01FF0000)  # AC_SRC_OVER, 255, AC_SRC_ALPHA
            if not self._user.UpdateLayeredWindow(
                self._window,
                None,
                ct.byref(dest),
                ct.byref(size),
                dc,
                ct.byref(w.POINT()),
                0,
                ct.byref(blend),
                2,
            ):
                raise OSError(win32_last_error(), "Could not draw the Quick Chat button")
        finally:
            gdi.DeleteDC(dc)
            if bitmap:
                gdi.DeleteObject(bitmap)


def _artwork(width: int, height: int, hot: bool) -> bytes:
    """The two-tone vBot mark inside a small chat bubble."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (120, 96))
    draw = ImageDraw.Draw(image)
    dark, amber = "#15130F", "#FBAE49" if hot else "#E8870A"
    fill, accent = (amber, dark) if hot else (dark, amber)
    draw.rounded_rectangle((1, 1, 118, 81), 23, fill=fill, outline=accent, width=4)
    draw.polygon(((21, 69), (19, 95), (51, 74)), fill=accent)
    draw.polygon(((25, 68), (24, 87), (52, 68)), fill=fill)
    draw.polygon(((33, 18), (44, 18), (52, 64), (41, 64)), fill="#644523" if hot else "#E4D9C9")
    draw.polygon(((52, 64), (76, 25), (87, 25), (63, 64)), fill=accent)
    draw.rectangle((68, 58, 87, 64), fill=accent)
    return (
        image.resize((width, height), Image.Resampling.LANCZOS)
        .convert("RGBa")
        .tobytes("raw", "BGRa")
    )
