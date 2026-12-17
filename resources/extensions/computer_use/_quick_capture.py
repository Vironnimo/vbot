"""Describe one PrintWindow image and verify its source on the same Windows desktop.

The page can relay the opaque receipt with its upload. Only the native target can
open it and match it to an available window. It conveys no permission to act.
"""

from __future__ import annotations

import base64
import hashlib
import json
import platform
import struct
import time
from collections.abc import Callable
from dataclasses import astuple
from datetime import datetime
from pathlib import PureWindowsPath

import psutil  # type: ignore[import-untyped]

from core.utils import dpapi

from . import _win32, _win_apps
from ._imaging import Area
from .target import TargetError, WindowInfo

_PURPOSE = b"vBot.QuickChat.window.v1:"
_RECEIPT = struct.Struct("<Qd32s")  # HWND, capture timestamp, window fingerprint
_MAX_AGE = 30 * 60


def _fingerprint(
    hwnd: int, title: str, area: Area, bounds: Area, pid: int, monitors: list[_win32.Monitor]
) -> bytes | None:
    current_pid, thread = _win32.window_process(hwnd)
    if not pid or pid != current_pid or not thread or _win32.print_window_area(hwnd) != area:
        return None
    if not monitors or _win32.window_title(hwnd) != title or _win32.window_bounds(hwnd) != bounds:
        return None
    identity = (
        platform.node(),
        pid,
        psutil.Process(pid).create_time(),
        thread,
        _win32.window_class(hwnd),
        title,
        area,
        bounds,
        sorted(astuple(monitor) for monitor in monitors),
    )
    return hashlib.sha256(json.dumps(identity).encode("ascii")).digest()


def _label(value: str, limit: int) -> str:
    return value[:limit].encode("utf-8", "ignore").decode("utf-8")


def describe(hwnd: int, area: Area, png: bytes, captured_at: str, title: str) -> dict[str, str]:
    """Keep the original title and best available context even without a usable mapping."""
    data = {"app": "", "title": _label(title, 1024), "process": ""}
    try:
        # Use the running executable's information without starting Start-menu discovery.
        resolver = _win_apps.AppResolver(_win_apps.StartIndex(), {}, 0)
        app, facts = resolver.window(hwnd)
        data["app"] = _label(app.name, 256)
        if facts.path:
            data["process"] = _label(PureWindowsPath(facts.path).name, 256)
        _win32.enter_thread()
        pid, _ = _win32.window_process(hwnd)
        bounds = _win32.window_bounds(hwnd)
        if not bounds:
            return data
        fingerprint = _fingerprint(hwnd, title, area, bounds, pid, _win32.monitors())
        if fingerprint is None:
            return data
        timestamp = datetime.fromisoformat(captured_at).timestamp()
        receipt = dpapi.protect(
            _RECEIPT.pack(hwnd, timestamp, fingerprint),
            _PURPOSE + hashlib.sha256(png).digest(),
        )
        data["receipt"] = base64.urlsafe_b64encode(receipt).decode("ascii")
    except OSError, ValueError, TargetError, psutil.Error, dpapi.DpapiError:
        # A window can disappear or deny process access after it returned the pixels.
        return data
    return data


def verify(
    receipt: str, digest: str, lookup: Callable[[int], WindowInfo | None]
) -> tuple[WindowInfo, Area, list[_win32.Monitor]] | None:
    """Bind the exact uploaded bytes and original rectangle to a still available window."""
    if not 0 < len(receipt) <= 4096 or len(digest) != 64:
        return None
    try:
        sealed = base64.b64decode(receipt, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(sealed).decode("ascii") != receipt:
            return None
        raw = dpapi.unprotect(sealed, _PURPOSE + bytes.fromhex(digest))
        hwnd, timestamp, fingerprint = _RECEIPT.unpack(raw)
        if not 0 <= time.time() - timestamp <= _MAX_AGE:
            return None
        _win32.enter_thread()
        window = lookup(hwnd)
        if (
            window is None
            or window.elevated
            or window.shell
            or not _win32.input_desktop_available()
            or not _win32.is_enabled(hwnd)
        ):
            return None
        area = _win32.print_window_area(hwnd)
        bounds = (window.left, window.top, window.right, window.bottom)
        monitors = _win32.monitors()
        if area is None or fingerprint != _fingerprint(
            hwnd, window.title, area, bounds, window.process_id, monitors
        ):
            return None
        return window, area, monitors
    except ValueError, OSError, struct.error, TargetError, psutil.Error, dpapi.DpapiError:
        return None
