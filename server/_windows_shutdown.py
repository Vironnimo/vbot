"""Receive Windows session-end messages for the server, including console-free starts."""

from __future__ import annotations

import sys
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import ExitStack
from threading import Thread
from typing import Any

from core.utils.logging import get_logger

assert sys.platform == "win32"

import pywintypes  # type: ignore[import-untyped]  # noqa: E402
import win32api  # type: ignore[import-untyped]  # noqa: E402
import win32con  # type: ignore[import-untyped]  # noqa: E402
import win32event  # type: ignore[import-untyped]  # noqa: E402
import win32gui  # type: ignore[import-untyped]  # noqa: E402
import win32process  # type: ignore[import-untyped]  # noqa: E402

_LOGGER = get_logger("server")
_WINDOW_CLASS = "vBot.Server.Shutdown"
# Windows can impose a shorter deadline. Never hold up shutdown indefinitely.
_CLEANUP_WAIT_MS = 30_000


class WindowsShutdownListener:
    def __init__(self, hwnd: int, finished: Any, thread: Thread) -> None:
        self._hwnd = hwnd
        self._finished = finished
        self._thread = thread

    def close(self) -> None:
        """Release the end-session response once process-owned cleanup is complete."""
        if self._finished is not None:
            win32event.SetEvent(self._finished)
            self._thread.join()
            self._finished.Close()
            self._finished = None


def start_windows_shutdown(on_shutdown: Callable[[], None]) -> WindowsShutdownListener:
    """Begin listening, or raise OSError if Windows cannot provide the notification."""
    try:
        finished = win32event.CreateEvent(None, True, False, None)
        ready: Future[int] = Future()
        thread = Thread(
            target=_listen,
            args=(on_shutdown, finished, ready),
            name="windows-shutdown",
            daemon=True,
        )
        thread.start()
        try:
            hwnd = ready.result()
        except BaseException:
            win32event.SetEvent(finished)
            thread.join()
            finished.Close()
            raise
    except Exception as exc:
        # pywin32 reports Win32 failures as pywintypes.error, outside the OSError hierarchy.
        raise OSError(str(exc)) from exc
    return WindowsShutdownListener(hwnd, finished, thread)


def _listen(on_shutdown: Callable[[], None], finished: Any, ready: Future[int]) -> None:
    requested = False

    def end_session(_hwnd: int, _message: int, confirmed: int, _flags: int) -> int:
        nonlocal requested
        if confirmed and not requested:
            requested = True
            on_shutdown()
            win32event.WaitForSingleObject(finished, _CLEANUP_WAIT_MS)
        return 0

    try:
        with ExitStack() as cleanup:
            window_class = win32gui.WNDCLASS()
            instance = window_class.hInstance = win32api.GetModuleHandle(None)
            window_class.lpszClassName = _WINDOW_CLASS
            window_class.lpfnWndProc = {
                win32con.WM_QUERYENDSESSION: lambda *_args: 1,
                win32con.WM_ENDSESSION: end_session,
                # Only the owning thread removes the listener during its cleanup.
                win32con.WM_CLOSE: lambda *_args: 0,
            }
            atom = win32gui.RegisterClass(window_class)
            cleanup.callback(win32gui.UnregisterClass, _WINDOW_CLASS, instance)
            # A hidden top-level window receives session-end broadcasts.
            hwnd = win32gui.CreateWindow(atom, "vBot Server", 0, 0, 0, 0, 0, 0, 0, instance, None)
            cleanup.callback(win32gui.DestroyWindow, hwnd)
            try:
                level, flags = win32process.GetProcessShutdownParameters()
                if level < 0x300:
                    # The application-first range precedes MCP peers at Windows' default 0x280.
                    win32process.SetProcessShutdownParameters(0x300, flags)
                    cleanup.callback(win32process.SetProcessShutdownParameters, level, flags)
            except pywintypes.error as exc:
                _LOGGER.warning(
                    "Could not request an earlier Windows shutdown order (error=%s)", exc
                )
            ready.set_result(hwnd)
            while (
                win32event.MsgWaitForMultipleObjects(
                    (finished,), False, win32event.INFINITE, win32event.QS_ALLINPUT
                )
                != win32event.WAIT_OBJECT_0
            ):
                if win32gui.PumpWaitingMessages():
                    break
    except Exception as exc:
        if ready.done():
            _LOGGER.exception("Windows shutdown listener failed")
        else:
            ready.set_exception(exc)
