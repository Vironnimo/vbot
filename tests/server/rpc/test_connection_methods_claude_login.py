"""The Claude Code sign-in console is available only through the local native RPC."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.access import Principal, bound_principal
from server.rpc import _claude_code_login as console
from server.rpc.methods import dispatch_rpc


@pytest.mark.asyncio
async def test_native_claude_login_launches_only_the_server_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = str(Path.cwd() / "with spaces" / "claude.exe")
    resolve = AsyncMock(return_value=executable)
    process = Mock()
    process.poll.return_value = None
    popen = Mock(return_value=process)
    monkeypatch.setattr(console, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(console, "subprocess", SimpleNamespace(Popen=popen, CREATE_NEW_CONSOLE=16))
    monkeypatch.setattr(console, "windows_process_session_id", lambda _pid: 3)
    visible = True
    monkeypatch.setattr(console, "windows_has_visible_window_station", lambda: visible)
    state = SimpleNamespace(runtime=SimpleNamespace(claude_code_login_executable=resolve))

    async def request(**params: Any) -> dict[str, Any]:
        return await dispatch_rpc(state, {"method": console.METHOD, "params": params})

    for principal in (None, Principal("open"), Principal("device")):
        with bound_principal(principal):
            assert (await request(desktop_session_id=3))["error"]["code"] == (
                "claude_code_login_unavailable"
            )
    with bound_principal(Principal("host"), agent_cli=True):
        assert (await request(desktop_session_id=3))["error"]["code"] == (
            "claude_code_login_unavailable"
        )
    with bound_principal(Principal("host")):
        forged_command = await request(desktop_session_id=3, executable="other.exe")
        assert forged_command["error"]["code"] == "invalid_request"
        assert (await request(desktop_session_id=4))["error"]["code"] == (
            "claude_code_login_unavailable"
        )
        visible = False
        assert (await request(desktop_session_id=3))["error"]["code"] == (
            "claude_code_login_unavailable"
        )
        resolve.assert_not_called()
        popen.assert_not_called()
        visible = True
        assert await request(desktop_session_id=3) == {"ok": True, "result": {"started": True}}
        assert await request(desktop_session_id=3) == {"ok": True, "result": {"started": True}}
    popen.assert_called_once_with(
        [executable, "auth", "login"], executable=executable, creationflags=16
    )
