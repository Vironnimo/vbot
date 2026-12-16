"""Quick Chat's one-shot, in-memory capture of an external foreground window.

Print only the window the user invoked Quick Chat on. A desktop crop (including
ImageGrab's BitBlt path) can contain an unrelated window covering the target.
"""

from __future__ import annotations

import ctypes
import io
import os
import struct
import sys
import threading
from concurrent.futures import Future
from functools import cache
from typing import TYPE_CHECKING

from desktop._windows import win32_library

if TYPE_CHECKING:
    from PIL import Image

_SHELL_CLASSES = frozenset(
    {
        "#32769",  # desktop
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "NotifyIconOverflowWindow",
        "MultitaskingViewFrame",
    }
)
_PW_RENDERFULLCONTENT = 2
_PAINT_TIMEOUT = 1.0
# A stalled PrintWindow keeps its bitmap until the target eventually responds.
# Bound native allocations even if the shortcut is pressed repeatedly.
_PAINT_SLOTS = threading.BoundedSemaphore(2)
_MAX_PIXELS = 32_000_000  # Chat's image decoder limit


class CaptureError(Exception):
    """The intended window was unavailable or did not return a usable image."""


@cache
def _user32() -> ctypes.CDLL:
    user = win32_library("user32")
    user.GetForegroundWindow.restype = ctypes.c_void_p
    return user


def _source(hwnd: int) -> tuple[int, int] | None:
    """Return the foreground window's owner while it is a valid target."""
    user = _user32()
    if not hwnd or hwnd != user.GetForegroundWindow():
        return None
    window = ctypes.c_void_p(hwnd)
    pid = ctypes.c_uint32()
    tid = user.GetWindowThreadProcessId(window, ctypes.byref(pid))
    if not tid or not pid.value or pid.value == os.getpid():
        return None
    if not user.IsWindowVisible(window) or user.IsIconic(window):
        return None
    name = ctypes.create_unicode_buffer(256)
    if not user.GetClassNameW(window, name, len(name)) or name.value in _SHELL_CLASSES:
        return None
    # Non-layered windows need not report an affinity. Never request a rendering
    # from a window that explicitly opts out of capture.
    affinity = ctypes.c_uint32()
    if user.GetWindowDisplayAffinity(window, ctypes.byref(affinity)) and affinity.value:
        return None
    return pid.value, tid


def foreground_window() -> int:
    """Return the current external HWND, or zero when there is no eligible app."""
    if sys.platform != "win32":
        return 0
    hwnd = int(_user32().GetForegroundWindow() or 0)
    return hwnd if _source(hwnd) else 0


def capture_window(hwnd: int) -> bytes:
    """Return a lossless PNG of this HWND only. Call off the GUI thread."""
    if sys.platform != "win32" or not hwnd:
        raise CaptureError
    source = _source(hwnd)
    if not source or not _PAINT_SLOTS.acquire(blocking=False):
        raise CaptureError
    result: Future[Image.Image] = Future()

    def paint() -> None:
        try:
            result.set_result(_render(hwnd, source))
        except Exception as exc:
            result.set_exception(exc)
        finally:
            _PAINT_SLOTS.release()

    # PrintWindow synchronously asks another process to draw and has no timeout.
    # A late result belongs to this invocation alone and is simply discarded.
    try:
        threading.Thread(target=paint, name="vbot-quick-chat-paint", daemon=True).start()
    except RuntimeError as exc:
        _PAINT_SLOTS.release()
        raise CaptureError from exc
    try:
        with result.result(timeout=_PAINT_TIMEOUT) as image:
            if not image.getbbox():  # unsupported surfaces can report success with all black
                raise CaptureError
            data = io.BytesIO()
            image.save(data, format="PNG", compress_level=4)
            return data.getvalue()
    except (OSError, ValueError, MemoryError) as exc:
        raise CaptureError from exc


@cache
def _gdi32() -> ctypes.CDLL:
    gdi = win32_library("gdi32")
    gdi.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi.CreateDIBSection.restype = ctypes.c_void_p
    gdi.SelectObject.restype = ctypes.c_void_p
    return gdi


def _render(hwnd: int, source: tuple[int, int]) -> Image.Image:
    from ctypes import wintypes

    from PIL import Image

    user, gdi = _user32(), _gdi32()
    window = ctypes.c_void_p(hwnd)
    rect = wintypes.RECT()
    if not user.GetWindowRect(window, ctypes.byref(rect)):
        raise CaptureError
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0 or width * height > _MAX_PIXELS:
        raise CaptureError
    # BITMAPINFOHEADER: negative height selects top-down, uncompressed BGRX rows.
    header = struct.pack("<IiiHH24x", 40, width, -height, 1, 32)
    pixels = ctypes.c_void_p()
    memory = ctypes.c_void_p(gdi.CreateCompatibleDC(None))
    if not memory:
        raise CaptureError
    bitmap = None
    try:
        bitmap = ctypes.c_void_p(
            gdi.CreateDIBSection(memory, header, 0, ctypes.byref(pixels), None, 0)
        )
        if not bitmap or not pixels.value or not gdi.SelectObject(memory, bitmap):
            raise CaptureError
        size = width * height * 4
        ctypes.memset(pixels, 0, size)
        if _source(hwnd) != source or not user.PrintWindow(window, memory, _PW_RENDERFULLCONTENT):
            raise CaptureError
        if not gdi.GdiFlush() or _source(hwnd) != source:
            raise CaptureError
        data = ctypes.memoryview_at(pixels.value, size, readonly=True)
        return Image.frombytes("RGB", (width, height), data, "raw", "BGRX")
    finally:
        # Deleting our DC first deselects the bitmap before it is freed.
        gdi.DeleteDC(memory)
        if bitmap:
            gdi.DeleteObject(bitmap)
