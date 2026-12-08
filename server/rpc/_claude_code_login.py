"""Start Claude Code's fixed native login flow from the installation's Desktop."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

from core.providers.errors import ProviderAuthError
from core.utils.process_flags import windows_has_visible_window_station, windows_process_session_id
from core.utils.workers import BoundedWorkerPool
from server.access import current_principal
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import _reject_unsupported

METHOD = "provider.claude_code_login"
_UNAVAILABLE = "claude_code_login_unavailable"
_FAILED = "claude_code_login_failed"
_LAUNCH_WORKER = BoundedWorkerPool(name="claude-code-login", max_workers=1)


async def start_claude_code_login(state: Any, params: dict[str, Any]) -> dict[str, bool]:
    principal = current_principal()
    if principal is None or principal.kind != "host" or principal.agent_cli:
        raise RpcError(_UNAVAILABLE, "Sign-in requires this server's local Desktop.")
    _reject_unsupported(params, {"desktop_session_id"}, METHOD)
    session = params.get("desktop_session_id")
    if type(session) is not int or not 0 < session <= 0xFFFFFFFF:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Invalid Desktop session")
    if (
        session != windows_process_session_id(os.getpid())
        or not windows_has_visible_window_station()
    ):
        raise RpcError(_UNAVAILABLE, "The server cannot open an interactive Windows console.")

    try:
        path = await state.runtime.claude_code_login_executable()
        await _LAUNCH_WORKER.run(_launch, state, path)
    except (OSError, ProviderAuthError, ValueError) as exc:
        raise RpcError(_FAILED, "Claude Code's sign-in console could not be opened.") from exc
    return {"started": True}


def _launch(state: Any, executable: str) -> None:
    if sys.platform != "win32":
        raise OSError("Claude Code's interactive console requires Windows")
    previous = getattr(state, "_claude_code_login_process", None)
    if previous is not None and previous.poll() is None:
        return
    # Inherit the server's environment and OS account. The new console owns all
    # interaction and output, including any login URL or codes Claude displays.
    state._claude_code_login_process = subprocess.Popen(
        [executable, "auth", "login"],
        executable=executable,
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )
