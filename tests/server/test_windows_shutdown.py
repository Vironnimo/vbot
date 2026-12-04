"""Windows desktop notifications for one server process."""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

if sys.platform == "win32":
    import pywintypes  # type: ignore[import-untyped]
    import win32con  # type: ignore[import-untyped]
    import win32gui  # type: ignore[import-untyped]
    import win32process  # type: ignore[import-untyped]

    from server._windows_shutdown import start_windows_shutdown

    @pytest.mark.parametrize("order_available", [True, False])
    def test_window_allows_shutdown_and_waits_for_cleanup_only_when_confirmed(
        order_available: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        read_order = win32process.GetProcessShutdownParameters
        original = read_order()
        expected_level = max(0x300, original[0]) if order_available else original[0]
        if not order_available:

            def unavailable() -> None:
                raise pywintypes.error(5, "GetProcessShutdownParameters", "Access is denied")

            monkeypatch.setattr(win32process, "GetProcessShutdownParameters", unavailable)
        notified = Event()
        with ThreadPoolExecutor(max_workers=1) as sender:
            listener = start_windows_shutdown(notified.set)
            hwnd = listener._hwnd

            def send(message: int, confirmed: int = 0) -> int:
                # Only the window we created receives these messages.
                _, result = win32gui.SendMessageTimeout(
                    hwnd, message, confirmed, 0, win32con.SMTO_BLOCK, 5_000
                )
                return int(result)

            try:
                assert read_order() == (expected_level, original[1])
                assert send(win32con.WM_QUERYENDSESSION) == 1
                assert send(win32con.WM_ENDSESSION, 0) == 0
                assert not notified.is_set()
                confirmed = sender.submit(send, win32con.WM_ENDSESSION, 1)
                assert notified.wait(timeout=2)
                assert not confirmed.done()
            finally:
                listener.close()

            assert confirmed.result(timeout=2) == 0
        assert not win32gui.IsWindow(hwnd)
        assert read_order() == original

else:
    pytest.skip("requires a Win32 window", allow_module_level=True)
