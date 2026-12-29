"""RPC envelope parsing and method invocation."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from inspect import isawaitable
from typing import Any

from core.performance import measure
from core.utils.errors import VBotError
from server.rpc.errors import (
    RPC_ERROR_DOMAIN,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_METHOD_NOT_FOUND,
    RPC_ERROR_SETTINGS_CONFLICT,
    RpcError,
)

JsonObject = dict[str, Any]
RpcMethodHandler = Callable[[Any, JsonObject], JsonObject | Awaitable[JsonObject]]

_LOGGER = logging.getLogger("vbot.server.rpc.dispatcher")

# Refusals that are an expected, handled outcome and that their owner already
# logs: a Settings write based on values changed meanwhile, which the writer
# resolves by reading again.
_OWNER_LOGGED_ERROR_CODES = frozenset({RPC_ERROR_SETTINGS_CONFLICT})


async def dispatch_rpc(
    state: Any,
    request: Any,
    handlers: Mapping[str, RpcMethodHandler],
) -> JsonObject:
    """Dispatch one JSON-RPC-like vBot server request."""

    method_name = _request_method_for_log(request, handlers)
    try:
        method, params = parse_rpc_request(request)
        result = await dispatch_method(state, method, params, handlers)
    except RpcError as exc:
        if exc.routine:
            _LOGGER.debug(
                "RPC request answered with an error (method=%s code=%s)", method_name, exc.code
            )
        elif exc.code not in _OWNER_LOGGED_ERROR_CODES:
            # A domain_error can mean a busy index, a failed Session read or
            # another refusal. Its message and data can contain user input.
            cause = exc.__cause__
            detail = ""
            if exc.code == RPC_ERROR_DOMAIN and isinstance(cause, VBotError):
                detail = f" error_type={type(cause).__name__}"
            _LOGGER.warning(
                "RPC request rejected (method=%s code=%s%s)",
                method_name,
                exc.code,
                detail,
            )
        return {"ok": False, "error": exc.to_dict()}
    except Exception:
        _LOGGER.exception("Unexpected RPC request failure (method=%s)", method_name)
        raise
    return {"ok": True, "result": result}


def _request_method_for_log(request: Any, handlers: Mapping[str, RpcMethodHandler]) -> str:
    if isinstance(request, dict):
        method = request.get("method")
        if isinstance(method, str) and method:
            return method if method in handlers else "<unknown>"
    return "<invalid>"


async def dispatch_method(
    state: Any,
    method: str,
    params: JsonObject,
    handlers: Mapping[str, RpcMethodHandler],
) -> JsonObject:
    """Invoke one registered RPC method, measured as ``rpc.<method>``."""

    handler = handlers.get(method)
    if handler is None:
        raise RpcError(RPC_ERROR_METHOD_NOT_FOUND, f"unknown RPC method: {method}")

    from core.utils.ssh_authority import ssh_work_allowed, ssh_work_scope
    from server.rpc._session_execution import is_ssh_operator

    # Only registered names are measured, so request input cannot grow the metric set.
    with (
        ssh_work_scope(ssh_work_allowed() and is_ssh_operator()),
        measure(f"rpc.{method}", track="rpc", name=method),
    ):
        result = handler(state, params)
        if isawaitable(result):
            result = await result
    return result


def parse_rpc_request(request: Any) -> tuple[str, JsonObject]:
    """Parse and validate the RPC request envelope."""

    if not isinstance(request, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "RPC request must be a JSON object")
    method = request.get("method")
    if not isinstance(method, str) or not method:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "RPC method must be a non-empty string")
    params = request.get("params", {})
    if not isinstance(params, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "RPC params must be an object")
    return method, params
